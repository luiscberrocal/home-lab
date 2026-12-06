# Scheduling the Vaultwarden restic backups with cron

This guide sets up `backup.py` to run on its own, either **once a day at
03:00** or **every hour**, and explains which one to pick.

**Short answer: run it daily at 03:00.** Hourly backups only make sense if
several people change the vault throughout the day. See
[Which frequency?](#which-frequency) for the reasons.

## Before you start

Do the setup in the [README](../README.md#setup) first and check that a
manual backup works:

```bash
just vault backup --init --check
```

cron runs the job as root, so the same things must work for root:

| What | Check with | Notes |
|---|---|---|
| restic 0.16+ | `restic version` | Installed in `/usr/local/bin/restic` |
| uv | `which uv` | Lives in your home folder, e.g. `/home/you/.local/bin/uv`. cron needs the full path |
| rclone (Google Drive only) | `sudo rclone lsd gdrive:` | The remote must be in **root's** `rclone.conf` |
| `backup.env` | `sudo cat backup.env` | `RESTIC_REPOSITORY` and `RESTIC_PASSWORD_FILE` set |

The first run as root also needs internet access, so uv can download click
and rich into root's cache (`/root/.cache/uv`).

## Option A: daily at 03:00 (recommended)

Open root's crontab:

```bash
sudo crontab -e
```

Add these lines (change the uv path and repo path to yours):

```cron
PATH=/usr/local/bin:/usr/bin:/bin

# Vaultwarden: back up every day at 03:00 and apply retention
0 8 * * * flock -n /run/vw-backup.lock /home/luiscberrocal/.local/bin/uv run -q --script /home/luiscberrocal/PycharmProjects/home-lab/vault/backup.py >> /var/log/vw-backup.log 2>&1

# Vaultwarden: verify the repository on the 1st of each month at 04:00
0 4 1 * * flock -w 3600 /run/vw-backup.lock /home/luiscberrocal/.local/bin/uv run -q --script /home/luiscberrocal/PycharmProjects/home-lab/vault/backup.py --no-prune --check >> /var/log/vw-backup.log 2>&1

```

What each part does:

- `PATH=...`: cron's default `PATH` is only `/usr/bin:/bin`, which misses
  restic in `/usr/local/bin`.
- `0 3 * * *`: minute 0, hour 3, every day. The cron fields are
  `minute hour day-of-month month day-of-week`.
- `flock -n /run/vw-backup.lock`: if the previous run is still going (a slow
  upload, a long prune), the new one is skipped instead of fighting over the
  restic lock. The monthly check uses `-w 3600` to wait up to an hour for the
  daily run instead of skipping.
- `>> /var/log/vw-backup.log 2>&1`: keeps the output and any errors.
- The monthly job takes a fresh snapshot and runs `restic check`. Daily runs
  skip the check because it reads the whole repository, which is slow over
  Google Drive.

## Option B: every hour

```cron
PATH=/usr/local/bin:/usr/bin:/bin

# Vaultwarden: snapshot every hour, without pruning
5 * * * * flock -n /run/vw-backup.lock /home/you/.local/bin/uv run -q --script /path/to/home-lab/vault/backup.py --no-prune >> /var/log/vw-backup.log 2>&1

# Vaultwarden: once a day at 03:00, snapshot and apply retention
0 3 * * * flock -w 1800 /run/vw-backup.lock /home/you/.local/bin/uv run -q --script /path/to/home-lab/vault/backup.py >> /var/log/vw-backup.log 2>&1

# Vaultwarden: verify the repository on the 1st of each month at 04:00
0 4 1 * * flock -w 3600 /run/vw-backup.lock /home/you/.local/bin/uv run -q --script /path/to/home-lab/vault/backup.py --no-prune --check >> /var/log/vw-backup.log 2>&1
```

Notes:

- The hourly job runs at **5 minutes past** the hour with `--no-prune`. A
  prune rewrites repository data and is slow and API-heavy, especially on
  Google Drive (rate limits), so it only runs once a day at 03:00.
- The hourly run at 03:05 overlaps the 03:00 run. `flock -n` skips it, which is
  fine: the 03:00 run just took a snapshot.
- **Hourly snapshots do not stay around.** The retention policy
  (`KEEP_DAILY=7`, `KEEP_WEEKLY=4`, `KEEP_MONTHLY=6`) keeps only the last
  snapshot of each day. At 03:00 every other snapshot from earlier days is
  deleted. What you gain is a recent restore point *for the current day*: at
  most one hour of changes can be lost, instead of up to 24 hours. `backup.py`
  has no `KEEP_HOURLY` setting, so you cannot keep hourly snapshots for longer
  without changing the script.

## Which frequency?

| | Daily at 03:00 | Hourly |
|---|---|---|
| Most changes you can lose | Up to 24 hours | Up to 1 hour |
| Snapshots per day | 1 | 24 (thinned to 1 at the next 03:00) |
| Uploads to Google Drive | 1 per day | 24 per day, each one small |
| Prune runs | 1 per day | 1 per day (with the setup above) |
| Restore points older than today | Same | Same |
| Setup | One cron line | Two cron lines and overlap handling |

**Daily at 03:00 is the better fit for this home lab**, because:

1. **The vault changes rarely.** A household password manager gets a few
   edits a week. A daily snapshot almost always holds everything.
2. **Bitwarden clients keep a copy of the vault.** The browser extension,
   desktop and mobile apps cache the vault. If the server died at 18:00, an
   item added at 10:00 can still be read from a client and re-entered or
   exported.
3. **Hourly adds no long-term history.** With the current retention policy
   the hourly snapshots are deleted the next day, so the history you can go
   back to is the same in both options.
4. **Less load on the backend.** Google Drive through rclone rate-limits API
   calls. One run a day stays well clear of that.
5. **03:00 is quiet.** Nobody is editing the vault, so the snapshot is not
   taken in the middle of a change, and the upload doesn't compete for
   bandwidth with daytime use.

Pick **hourly** instead if several people (family, a small team) edit the
vault every day, or if you store things that are hard to recreate, such as
TOTP secrets or file attachments, and adding them happens often. It costs
little in storage, because restic only uploads the changed data.

## Check that it runs

```bash
sudo crontab -l                       # the jobs are installed
journalctl -t CRON | grep backup.py   # cron started them
sudo tail -n 50 /var/log/vw-backup.log
just vault restore --list             # a new snapshot appears each run
```

A good run ends with `Backup finished`. A failed one prints `ERROR:` and exits
with status 1.

To test the cron command without waiting until 03:00, run it exactly as cron
would, with a minimal environment:

```bash
sudo env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/root \
  /home/you/.local/bin/uv run -q --script /path/to/home-lab/vault/backup.py --no-prune
```

## Keep the log from growing

Create `/etc/logrotate.d/vw-backup`:

```
/var/log/vw-backup.log {
    monthly
    rotate 6
    compress
    missingok
    notifempty
}
```

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `restic is not installed` in the log | `PATH` line missing from the crontab |
| `/home/you/.local/bin/uv: not found` | Wrong uv path; use the output of `which uv` (as your user) |
| `Cannot read RESTIC_PASSWORD_FILE` | The job is not running as root; use `sudo crontab -e`, not `crontab -e` |
| `didn't find section in config file ("gdrive")` | The rclone remote exists for your user but not for root; run `sudo rclone config` |
| `unable to create lock in backend` | A previous run crashed and left a stale lock; run `sudo restic unlock` with `backup.env` loaded |
| Nothing in the log, no new snapshots | The machine was off at 03:00. cron does not catch up on missed jobs; if the server is not always on, use a systemd timer with `Persistent=true` instead |

## Don't forget

- A backup that has never been restored might not work. Every few months,
  restore the latest snapshot to a test folder and log in to it (see
  [Test a backup](../README.md#test-a-backup-live-data-untouched)).
- Keep the restic password somewhere outside Vaultwarden.
