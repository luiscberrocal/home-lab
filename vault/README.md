# Vaultwarden backup and restore

Vaultwarden keeps everything in `vw-data/` (git-ignored). `backup.py` saves
it to an encrypted [restic](https://restic.net/) repository and `restore.py`
brings it back. Both read their settings from `backup.env`.

They are [uv](https://docs.astral.sh/uv/) scripts: the dependencies (click
and rich) are declared inside each file, and `uv run --script` installs them
in a cached environment on the first run. Run them with
`just vault backup` / `just vault restore`, or directly, e.g.
`./backup.py --help`.

| File | Purpose |
|---|---|
| `backup.py` | Takes a consistent copy of the data and saves a restic snapshot |
| `restore.py` | Restores a snapshot to a test folder, or over the live data |
| `backup.env.example` | Settings template; copy to `backup.env` (git-ignored) |

## What gets backed up

| From `vw-data/` | Why |
|---|---|
| `db.sqlite3` | All users, vault items and organizations |
| `attachments/`, `sends/` | File attachments and Send files |
| `rsa_key*` | Signs login tokens; without them everyone is logged out after a restore |
| `config.json` | Settings saved from the admin panel |

`icon_cache/` is skipped; Vaultwarden rebuilds it.

The database is copied with SQLite's online backup API (Python's built-in
`sqlite3` module), which is safe while Vaultwarden is running, and the copy
must pass `PRAGMA integrity_check` before it is saved. Nothing has to be
stopped.

restic encrypts everything before it leaves the host, so the storage provider
only sees encrypted data.

## Setup

Run these on the Docker host. `vw-data/` is owned by root on Linux, so the
scripts run as root.

> Run the `just` recipes **without** `sudo`: the `backup` and `restore`
> recipes call `sudo` themselves and keep your `PATH`, so root finds `uv`
> and `restic`. `sudo just ...` fails with `just: command not found`,
> because `sudo` resets `PATH` and `just` lives in your home folder.

### 1. Install the tools

`backup.py` needs **restic 0.16 or newer** (check with `restic version`).
Homebrew is current, but distro packages are often older: Ubuntu / Pop!_OS
22.04 ship 0.12. On those, install the official binary instead:

```bash
# macOS: brew install restic
ver=$(curl -s https://api.github.com/repos/restic/restic/releases/latest | grep -oP '"tag_name": "v\K[^"]+')
curl -L "https://github.com/restic/restic/releases/download/v${ver}/restic_${ver}_linux_amd64.bz2" | bunzip2 > /tmp/restic
sudo install -m 755 /tmp/restic /usr/local/bin/restic && rm /tmp/restic
sudo apt remove restic              # if the old package is installed
curl -LsSf https://astral.sh/uv/install.sh | sh   # uv, if not installed yet
```

Later, `sudo restic self-update` keeps it up to date.

### 2. Create the repository password

```bash
openssl rand -base64 32 | sudo tee /root/.restic-vaultwarden-pass
sudo chmod 600 /root/.restic-vaultwarden-pass
```

> **Keep a copy of this password outside Vaultwarden** (on paper, or in a
> second password manager). Without it the backups cannot be decrypted, and
> if the server dies the copy inside Vaultwarden is gone with it.

### 3. Fill in `backup.env`

```bash
cp backup.env.example backup.env
chmod 600 backup.env
```

Set `RESTIC_REPOSITORY` to where the backups go, and
`RESTIC_PASSWORD_FILE` to the file from step 2:

| Storage | `RESTIC_REPOSITORY` | Also needs |
|---|---|---|
| Local disk / USB | `/mnt/backup/restic-vaultwarden` | — |
| NAS over SFTP | `sftp:user@nas:/backups/restic-vaultwarden` | SSH key login for the user running the backup |
| Backblaze B2 | `b2:my-bucket:vaultwarden` | `B2_ACCOUNT_ID`, `B2_ACCOUNT_KEY` |
| Amazon S3 | `s3:s3.amazonaws.com/my-bucket/vaultwarden` | `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` |
| Google Drive | `rclone:gdrive:backups/vaultwarden` | rclone, see below |

Optional settings: `DATA_DIR`, `CONTAINER`, `KEEP_DAILY` (7),
`KEEP_WEEKLY` (4), `KEEP_MONTHLY` (6) and `BACKUP_HOST`.

#### Google Drive

restic reaches Google Drive through [rclone](https://rclone.org/drive/).

1. Install it: `sudo apt install rclone`.
2. Run `sudo rclone config` (as the same user that runs the backups) and
   create a remote:
   - name **`gdrive`**, storage **`drive`**
   - your own `client_id` / `client_secret` if you can (Google Cloud Console →
     Credentials → OAuth client, type *Desktop*, with the Drive API enabled).
     rclone's shared ID is heavily rate-limited.
   - scope **`drive.file`**, so rclone can only see the files it creates
   - on a headless server answer **`n`** to *auto config*, run the
     `rclone authorize "drive" ...` command it prints on a computer with a
     browser, and paste the token back
3. Check it with `sudo rclone lsd gdrive:`.
4. In `backup.env`, set `RESTIC_REPOSITORY=rclone:gdrive:backups/vaultwarden`
   and `RCLONE_DRIVE_USE_TRASH=false`, so pruned data is deleted instead of
   filling Drive's trash.

The OAuth token lives in `/root/.config/rclone/rclone.conf`. Keep it
`chmod 600`: anyone with that file can use the access it grants to your Drive.

### 4. First backup

```bash
just vault backup --init --check    # creates the repository, backs up, verifies
```

`--init` is only for this first run.

### 5. Schedule it

Add a daily job with `sudo crontab -e`. cron's `PATH` is only
`/usr/bin:/bin`, which misses restic in `/usr/local/bin`, so set `PATH` at
the top of the crontab and give the full path to uv (`which uv` shows it):

```cron
PATH=/usr/local/bin:/usr/bin:/bin
30 3 * * * /home/you/.local/bin/uv run -q --script /path/to/home-lab/vault/backup.py >> /var/log/vw-backup.log 2>&1
```

Check that it runs: `sudo crontab -l` lists the job, `journalctl -t CRON |
grep backup.py` shows cron starting it, and `/var/log/vw-backup.log` holds
its output.

Once a month, add `--check` to verify the repository.

## Backing up

```bash
just vault backup               # back up and apply retention
just vault backup --check       # also verify the repository
just vault backup --no-prune    # back up without deleting old snapshots
```

After each backup, old snapshots are deleted down to 7 daily, 4 weekly and
6 monthly. While there aren't enough snapshots to fill the policy, restic
also keeps the oldest one.

## Restoring

### List snapshots

```bash
just vault restore --list
```

### Test a backup (live data untouched)

```bash
just vault restore                           # latest snapshot → vault/vw-restore/
just vault restore --snapshot 2c8206e9 --target /tmp/vw-check
```

The script restores into an empty folder, checks the database and prints a
command to start a throwaway Vaultwarden on it (from the `vault/` folder):

```bash
docker run --rm -p 1777:80 -v "$PWD/vw-restore:/data" vaultwarden/server:latest
```

Log in at `http://localhost:1777` and check that your items are there.
Then delete `vw-restore/`: it holds a full copy of the vault.

Do this every few months. A backup that has never been restored might not work.

### Replace the live data

```bash
just vault restore --in-place                       # latest snapshot
just vault restore --in-place --snapshot 2c8206e9   # a specific one
```

It asks you to type `restore` (or pass `--yes`), then:

1. restores the snapshot next to `vw-data/` and checks the database;
2. stops the `vaultwarden` container;
3. renames the current data to `vw-data.pre-restore-<time>` (nothing is
   deleted);
4. moves the restored data into `vw-data/` and starts the container again.

If a step fails, the original data is put back and the container is
started again. When it finishes, it prints the commands to delete the old
copy or to undo the restore.

### Restore on a new server

1. Clone this repo and install restic and uv (plus rclone for Google Drive;
   run `rclone config` again to sign in to Google). The first run needs
   internet access so uv can download click and rich (and Python if needed).
2. Recreate `backup.env` and the password file from your offline copy.
3. Run `just vault restore --in-place --yes`. Snapshots are not filtered
   by host, so a backup from the old server is found.
4. Create `.env` with `ADMIN_TOKEN` and start Vaultwarden with
   `docker compose up -d`.

## Security notes

- Restored copies (`vw-restore/`, `vw-data.pre-restore-*`) hold the full
  vault. They are git-ignored, but delete them once you are done.
- `backup.env`, the restic password file and `rclone.conf` give access to
  the backups. Keep them `chmod 600` and owned by root.
- Follow 3-2-1: keep at least one copy off this machine (B2, S3 or Google
  Drive). The scripts back up to one repository (the one in `backup.env`),
  so a second copy needs a second setup.
