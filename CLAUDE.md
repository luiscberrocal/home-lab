# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

Configuration for a single-host Docker home lab. Each top-level folder is one
independent Docker Compose stack ("component"): `nginx-proxy-manager`,
`pihole`, `portainer`, `homarr` (dashboard), `homebox` (home inventory), `mealie` (recipes, with PostgreSQL), `ollama` (local AI models), `rustdesk` (RustDesk server),
`vault` (Vaultwarden) and
`media-server` (*arr apps + Jellyfin behind a Gluetun VPN). There is no
application build or linter. The test suites are `nginx-proxy-manager/tests`
(pytest, for `sync_hosts.py`) and `homebox/tests` (pytest, for both homebox
scripts).
`docs/homelab-design.html` is a standalone page describing the planned network
(VLANs, Tailscale, NAS, build order), not the current state.

## Commands

Tooling: `just`, Docker Compose, `uv`, `bump-my-version`; the vault scripts
also need `restic` 0.16+.

```bash
just                                  # list root recipes
just npm-up                           # also npm-down, npm-logs (Nginx Proxy Manager)
just pihole-up                        # also pihole-down, pihole-logs
just pihole-test [ip]                 # dig: example.com resolves, doubleclick.net -> 0.0.0.0
just homarr-up                        # also homarr-down, homarr-logs
just homebox-up                       # also homebox-down, homebox-logs
just mealie-up                        # also mealie-down, mealie-logs
just ollama-up                        # also ollama-down, ollama-logs
just vault backup [--init --check --no-prune]
just vault restore [--list --snapshot ID --target DIR --in-place --yes]
just versions                         # VERSION of every component
just bump <component> <major|minor|patch>
just bump-dry <component> <part>

# media-server has its own justfile (not a module): run it from that folder
cd media-server
just init-env init-folders            # then edit .env before starting
just up                               # also down, restart, vpn-logs
just vpn-ip                           # must show the VPN's IP, not the ISP's

# nginx-proxy-manager, pihole, portainer, homarr, homebox, mealie and ollama: same, from their folder
just up                               # also down, restart, logs
just init-env                         # not portainer; homarr's, homebox's and mealie's also generate their secret
just test [ip]                        # pihole only; also password, gravity
just test [pytest args]               # nginx-proxy-manager and homebox: tests of their scripts
just sync-hosts [--check --dry-run --import --import-all --prune --yes]  # nginx-proxy-manager only: proxy hosts from proxy-hosts.yaml
just import-photos [DIR|ZIP|PHOTO...] [-l LOCATION --provider gemini|ollama --dry-run --no-ai --yes]  # homebox only: one item per photo; asks what's missing
just dump-db                          # mealie only: pg_dump to backups/
just pull [MODEL]                     # ollama only: download a model (default: the import's vision model); also models, rm

docker compose --project-directory <component> config -q   # validate a compose file after editing
uv run -q --script vault/backup.py --help                   # smoke-test a vault script without root
uv run -q --script nginx-proxy-manager/scripts/sync_hosts.py --help
uv run -q --script homebox/scripts/import_photos.py --help
```

- `config -q` needs the component's `.env` where a variable is required:
  pihole fails without `PIHOLE_HOST_IP`, homarr without
  `SECRET_ENCRYPTION_KEY`, homebox without `HBOX_AUTH_API_KEY_PEPPER` and mealie
  without `POSTGRES_PASSWORD`; the others only warn.
- A `COMPOSE_FILE` exported in the shell overrides each folder's
  `docker-compose.yml` (error: `compose file "local.yml" set by COMPOSE_FILE
  ... no such file`). Prefix compose and `just` commands with
  `env -u COMPOSE_FILE` when that happens. The nginx-proxy-manager, pihole,
  portainer, homarr, homebox, mealie and ollama justfiles `export COMPOSE_FILE := "docker-compose.yml"`,
  so their own recipes are immune; the root recipes and media-server are not.
- Run the vault recipes **without** `sudo`; they call `sudo env "PATH=$PATH"`
  themselves so root finds `uv` and `restic`. `sudo just ...` fails.

## Layout conventions

- Each component folder holds `docker-compose.yml`, an optional
  `.env.example` (copied to a git-ignored `.env`), its own `VERSION` and
  `.bumpversion.toml`, and bind-mounted runtime data inside the folder
  (`data/`, `letsencrypt/`, `etc-pihole/`, `vw-data/`, `portainer_data/`,
  `arr/`; homarr mounts `data/` at `/appdata`, homebox at `/data`, mealie
  `data/` at `/app/data` and `pgdata/` for its PostgreSQL). That data is git-ignored in
  its own `.gitignore` section; a new stack needs one too, because these
  folders hold databases and private keys.
- The root `justfile` drives NPM, Pi-hole, Homarr, Homebox, Mealie, Ollama
  and Tailscale with
  `docker compose --project-directory <dir>`, loads `vault/justfile` as a
  module (`mod vault`, recipes run inside `vault/`), and lists components in
  `components := ...`. Add a new component to that list so `versions` sees it.
- Every compose stack also has its own `justfile`, run from its folder.
  Except vault's, they are standalone, not root `mod`s: a module does not
  load its own folder's `.env`, and media-server's `ARR_ROOT` and pihole's
  `test` default (`PIHOLE_HOST_IP`) need it. The nginx-proxy-manager,
  pihole, portainer, homarr, homebox, mealie and ollama ones set `fallback := true`, so root recipes
  (`versions`, `bump`, `pihole-test`...) still resolve from inside them.

## Versioning and releases

Components are versioned independently. `just bump` runs bump-my-version with
the component's config, which updates `VERSION`, commits
`Bump <component>: X → Y` and tags `<component>-vX.Y.Z`. The history follows
git-flow: work lands on `develop` (the PR base). A release branch
`release/<component>-<version>` is cut from `develop`, the bump commit is made
on it, and it is merged into both `master` and `develop`.

## Ports and networking

Everything shares one host, so check for clashes before publishing a port:

| Stack | Host ports |
|---|---|
| nginx-proxy-manager | 80, 443, 81 (admin, LAN-only) |
| pihole | `${PIHOLE_HOST_IP}:53` tcp/udp, 8081 (web UI) |
| portainer | 9443 |
| homarr | 7575 (web UI) |
| homebox | 3100 (web UI) |
| mealie | 9925 (web UI; its PostgreSQL publishes no port) |
| ollama | `${OLLAMA_BIND}:11434` (API, no auth: LAN only, no NPM host) |
| rustdesk (host network) | 21115-21119 tcp, 21116/udp |
| vault | 1776 |
| media-server (on gluetun) | 9696, 7878, 8989, 6767, 8686, 8080, 6881 tcp/udp |
| media-server (jellyfin) | 8096, 8920, 7359/udp, 1900/udp |

- Pi-hole binds DNS to the LAN IP only because `systemd-resolved` holds
  `127.0.0.53:53`. Never set `FTLCONF_webserver_api_password` in compose:
  Pi-hole locks any setting that comes from an env var, which breaks password
  changes. The password lives in `etc-pihole/pihole.toml`.
- NPM terminates TLS with a wildcard Let's Encrypt cert issued by DNS-01, and
  local DNS (Pi-hole `misc.dnsmasq_lines`) points `*.<domain>` at the host, so
  no router ports are opened.

## media-server specifics

- Prowlarr, Radarr, Sonarr, Lidarr, Bazarr and qBittorrent use
  `network_mode: "service:gluetun"` with `depends_on: gluetun:
  service_healthy`. Their ports are published **on the gluetun service**, and
  they reach each other at `localhost:<port>`, not by container name. A new
  VPN'd service follows the same pattern. Jellyfin stays off the VPN so it can
  stream on the LAN.
- `VPN_TYPE` (`wireguard` or `openvpn`) picks which credentials Gluetun
  reads; after switching, `just restart` the whole stack, not only gluetun.
  The compose file falls back to `openvpn` when `VPN_TYPE` is unset, while
  `.env.example` and the README use `wireguard`. Compose passes only the
  variables listed under gluetun's `environment:` (there is no `env_file`), and
  the `WIREGUARD_*` lines there are commented out, so a WireGuard key in `.env`
  never reaches the container until they are uncommented.
- Images here are pinned to exact stable tags, never `latest` (LinuxServer:
  full `<version>-ls<build>` tag; Gluetun: newest non-pre-release `vX.Y.Z`).
  When bumping a tag, also update the "Image versions" table and the pinned
  date in `media-server/README.md`. Homarr is also pinned to an exact
  `vX.Y.Z` (it migrates its database in place on upgrade, with no rollback),
  and so is Homebox (`X.Y.Z`, no `v` in the image tag), Mealie (`vX.Y.Z`)
  with its `postgres:17.Z` (a major Postgres bump needs dump/restore), and Ollama
  (`X.Y.Z`, never an `-rc` or `-rocm` tag; models in `data/` survive upgrades).
  The other stacks currently use `latest`/`lts`.

## vault backup/restore scripts

- `vault/backup.py` and `vault/restore.py` are self-contained PEP 723 `uv`
  scripts (click + rich declared inline), run as root, reading
  `vault/backup.env` (git-ignored; template `backup.env.example`).
- They share no module. `log` and `load_env_file` are identical copies in both
  files; change them together. `require_restic_settings` and `restic` share
  names but differ on purpose: only backup checks the restic version (0.16+,
  needed for `--group-by`) and that the password file is readable, and only
  backup's `restic()` takes a `cwd`. Don't "sync" those.
- Backup copies `db.sqlite3` with SQLite's online backup API plus
  `PRAGMA integrity_check` (safe while Vaultwarden runs), stages it with
  attachments, sends, `config.json` and `rsa_key*` in a random temp dir, then
  runs restic. The `--group-by host,tags` on `backup` and `forget` is
  load-bearing: with the default `host,paths`, the random staging path makes
  every snapshot its own group and retention never deletes anything.
- Restore filters only by `--tag vaultwarden`, deliberately with no host
  filter, so a new server can restore the old server's snapshots.
  `--in-place` stops the container, renames the live data to
  `vw-data.pre-restore-<time>` and rolls back on failure.
- Cron scheduling is documented in `vault/docs/backup-schedule.md`.

## NPM proxy host sync

- `nginx-proxy-manager/scripts/sync_hosts.py` (PEP 723 `uv` script) applies the
  git-ignored `proxy-hosts.yaml` (template `proxy-hosts.example.yaml`) through
  NPM's REST API, logging in with `NPM_URL`/`NPM_IDENTITY`/`NPM_SECRET` from
  the folder's `.env`. The user must not have 2FA.
- Hosts match NPM by their exact set of domains; a partial overlap is an error.
  Only fields the YAML sets are compared and `PUT`, so UI-only settings
  survive, and unlisted NPM hosts are deleted only with `--prune`.
- Any write to NPM or to the YAML needs a `y` at the prompt (default no); without a TTY the
  script errors unless `--yes` is passed.
- `--check` is read-only and also reports hosts only NPM has (it plans with
  `prune=True`). Exit codes: 0 match, 3 differ, 1 error.
- `--import` appends unlisted NPM hosts to the YAML as text (PyYAML would drop
  the comments) and never writes to NPM. Before writing, it checks that
  syncing the new entries would change nothing.
- `--import-all` also updates existing entries. It splices the text at
  `yaml.compose` marks to keep comments, never edits `defaults`, re-parses the
  result to validate it, then shows a diff and asks before writing.
- Tests live in `nginx-proxy-manager/tests` and run with `just test` from that
  folder. `conftest.py` replaces `httpx.Client` with an in-memory `FakeNpm` for
  every test, so they never reach the real NPM; add a test with each new flag.
- Field names come from NPM 2.17's OpenAPI schema (`GET /api/schema` on port
  81). The create/update bodies reject unknown keys (`additionalProperties:
  false`), so check that schema after an NPM upgrade.

## Homebox photo import

- `homebox/scripts/import_photos.py` (PEP 723 `uv` script, runs as the user:
  it goes through the API, unlike `optimize_photos.py`) reads `HOMEBOX_*`,
  `GEMINI_*` and `OLLAMA_*` settings from the environment or `homebox/.env`. The recipe is
  `[no-cd]`, so photo paths are relative to the caller's folder.
- Homebox 0.27 calls items and locations "entities" (`/api/v1/entities`,
  location = `parentId`) and labels "tags". API keys go in
  `Authorization: Bearer hb_...`.
- Idempotency: each created item gets a custom text field `Photo SHA-256` with
  the hash of the *original* file (so resize settings don't matter). Lookup is
  `GET /entities?q=<hash>&includeArchived=true` (undocumented flag; without it
  archived items are invisible), then an exact compare of the field. An item
  with the hash but no photo gets the photo uploaded instead of a duplicate.
- `POST /entities` silently drops `fields` and `notes`, so the hash is written
  by a `PUT` right after the create; if that PUT fails the item is deleted.
- Sources: folders (no subfolders), photo files and `.zip` files (every
  folder inside, `__MACOSX`/hidden entries skipped, read in memory, nothing
  extracted). The hash is of the photo's bytes, so the same photo from a zip
  and from a folder is one item. Flow: `plan()` hashes and looks up every
  photo first, `show_plan()` prints the "Import plan" panel, then "Start
  import?" (skipped with `--yes`/`--dry-run`), then the per-photo review.
  Without PHOTOS or `-l` it asks for them (needs a terminal). All output uses
  the `THEME` styles and the `say()`/`panel()` helpers; keep new output on them.
- Gemini model names change: Google retires models (`gemini-flash-latest` and
  `gemini-2.5-flash` give 404 for new keys as of 2026-12), so a 404 error lists
  the key's current Flash models. Default `gemini-3.5-flash`; calls time out
  after 2 minutes; 429/500/503/504 and timeouts are retried 3 times.
- `--provider` (or `HOMEBOX_IMPORT_PROVIDER`; default `gemini`) picks the
  recognizer: `Recognizer` (Gemini) or `OllamaRecognizer`. Both have
  `brand` and `identify(jpeg, location, tags) -> Proposal` and share
  `recognition_prompt()`; `--model` falls back to `GEMINI_MODEL` or
  `OLLAMA_MODEL` by provider. Ollama is plain `httpx` on `POST /api/chat`
  (`format` = the `Proposal` JSON schema, base64 image, no streaming), with
  a 10-minute timeout and no timeout retry (CPU-only hosts are slow); bad
  JSON is asked again once. `check()` (`GET /api/tags`) runs after `plan()`,
  before the plan is shown, and only if a photo is new, so a stopped server or an unpulled model fails before anything is created.
  Default `qwen3-vl:8b-instruct` (an instruct, not a thinking, variant).
- Gemini goes through the `google-genai` SDK with a pydantic response schema;
  tags it proposes are filtered to Homebox's existing tags. Photos sent and
  uploaded are re-encoded JPEGs with no EXIF (no GPS).
- Tests: `homebox/tests`, run with `just test` from `homebox/`. `conftest.py`
  swaps `httpx.Client` for an in-memory `FakeHomebox` (which, like the real
  0.27, drops `fields` on create and hides archived items from search),
  points `ENV_FILE` at a missing file so the real `.env` is never read, and
  `test_recognizer.py` fakes `genai.Client`. Requests to host `ollama.test`
  go to `FakeOllama` instead (`ollama` fixture, used by `test_ollama.py`).
  `test_zip_and_wizard.py` covers
  zips, the plan and the wizard. `optimize_photos.py` tests build
  their own `homebox.db` and files in a temp dir. Add a test with each new flag.
