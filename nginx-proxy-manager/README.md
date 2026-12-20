# Nginx Proxy Manager

[Nginx Proxy Manager](https://nginxproxymanager.com/) (NPM) is the reverse
proxy for every service in the lab. It terminates TLS with a wildcard Let's
Encrypt certificate issued by DNS-01, and Pi-hole points `*.<domain>` at this
host, so no router ports are opened.

| Port | Purpose |
|---|---|
| 80, 443 | Proxied HTTP/HTTPS traffic |
| 81 | Admin web UI and REST API (keep it LAN-only) |

Runtime data (`data/`, `letsencrypt/`) is git-ignored: it holds the NPM
database, certificates and private keys.

```bash
just init-env    # create .env from .env.example
just up          # also down, restart, logs
```

## Proxy hosts as code

`scripts/sync_hosts.py` creates and updates proxy hosts from `proxy-hosts.yaml`
through NPM's REST API, so the list of hosts can live in a file instead of
only in the UI. It is a [uv](https://docs.astral.sh/uv/) script: its
dependencies are declared inside the file.

| File | Purpose |
|---|---|
| `scripts/sync_hosts.py` | Applies `proxy-hosts.yaml` to NPM, or imports NPM's hosts into it |
| `tests/` | pytest tests for the script (`just test`) |
| `proxy-hosts.example.yaml` | Template; copy to `proxy-hosts.yaml` (git-ignored, holds your domains and LAN IPs) |
| `.env` | `NPM_URL`, `NPM_IDENTITY`, `NPM_SECRET` (see below) |

### NPM login for the script

NPM has no API keys. `NPM_IDENTITY` and `NPM_SECRET` are the email and
password of an ordinary NPM user, the same ones you type on the login page.
You can use your admin account, but a dedicated user keeps the admin password
out of `.env` and limits what the script can do:

1. In the NPM UI (`http://<host>:81`), go to **Users → Add User**. Give it a
   name and an email (it doesn't need to be a real inbox, e.g.
   `sync@homelab.lan`). Leave **Administrator** unchecked.
2. Open the user's **⋮ menu → Permissions** and set:

   | Setting | Value | Why |
   |---|---|---|
   | Item Visibility | **All Items** | With "Created Items Only" the script can't see hosts made in the UI, tries to create them again, and NPM rejects the duplicate domains |
   | Proxy Hosts | Manage | Create, update, enable/disable and (with `--prune`) delete |
   | Certificates | View | Look up the wildcard certificate by name or domain |
   | Access Lists | View | Only needed if the YAML uses `access_list:` |
   | Everything else | Hidden | |

3. Open the **⋮ menu → Change Password** and set a password.
4. Don't turn on two-factor authentication for this user: the script can't
   complete the 2FA step.
5. Add the login to `.env` (`init-env` won't touch an existing `.env`, so add
   these lines by hand):

   ```bash
   NPM_URL=http://localhost:81
   NPM_IDENTITY=sync@homelab.lan
   NPM_SECRET=<the password>
   ```

The script was tested with an admin user. If a dry run can't find your
certificate or existing hosts with the dedicated user, check the permissions
above first.

### Running it

```bash
cp proxy-hosts.example.yaml proxy-hosts.yaml   # then edit it
just sync-hosts --check                        # report differences between the file and NPM
just sync-hosts --dry-run                      # show what would change
just sync-hosts                                # show the plan, ask, then apply
just sync-hosts --yes                          # apply without asking
just sync-hosts --import --dry-run             # print NPM hosts missing from the file
just sync-hosts --import                       # show them, ask, then add them to the file
just sync-hosts --import-all                   # also update hosts already in the file
just sync-hosts --prune                        # also delete hosts not in the file
```

- The plan is shown as a table, and nothing is created, changed or deleted in
  NPM until you answer `y` (the default is no). Without a terminal, e.g. from
  cron, the script stops with an error unless you pass `--yes`, which also
  skips the question for `--prune` deletions.
- Hosts are matched to NPM by their exact set of domains. A new set is
  created; an existing one is updated when a field in the file differs. A
  host that only partly overlaps an NPM host is an error, so fix it in the
  file or the UI.
- Only the fields the file sets are compared and changed, so settings made
  in the UI (locations, custom nginx config) survive.
- `certificate:` takes a certificate's name in NPM, one of its domains (e.g.
  `"*.example.com"`), its id, or `none`.
- NPM hosts that aren't in the file are left alone unless you pass
  `--prune`.
- `--check` compares the file with NPM and writes to neither. Unlike
  `--dry-run`, it also reports hosts that are only in NPM, and its exit code
  tells scripts the result: `0` they match, `3` they differ, `1` an error
  (login failed, invalid file, a host that only partly overlaps...). Fields
  the file doesn't set are not compared. It can't be combined with
  `--import`, `--import-all`, `--prune` or `--yes`.
- `--import` appends those hosts to the file (creating it if needed) and
  changes nothing in NPM. It shows the new entries and asks before writing
  (`--yes` skips the question). Existing entries and comments stay as they are, and
  settings that differ from `defaults` are written out, so the next sync
  doesn't change the imported hosts. A host that only partly overlaps an entry
  is skipped with a warning. `hosts` must be the last key in the file. It
  can't be combined with `--prune`.
- `--import-all` does the same and also updates the hosts already in the file
  with NPM's values, including settings made in the UI that the file didn't
  mention. It shows a diff and asks before writing (`--yes` skips the
  question, `--dry-run` only shows the diff). `defaults`, comments and hosts
  that are only in the file are kept; a value that differs from `defaults` is
  set on the host itself. The file is git-ignored, so git can't undo it.

The request fields follow NPM 2.17's API schema (`GET /api/schema` on port
81). NPM rejects unknown fields, and this stack runs the `latest` image, so
if the script starts failing after an upgrade, compare it with that schema.

### Tests

```bash
just test                 # all tests
just test -k import_all   # extra arguments go to pytest
```

The tests run the script against a fake NPM kept in memory and temporary
files, so they never touch the real NPM, `.env` or `proxy-hosts.yaml`. pytest
and the script's own dependencies are installed by `uv` on the fly.
