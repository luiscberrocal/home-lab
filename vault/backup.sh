#!/usr/bin/env bash
# Back up Vaultwarden (vw-data/) to an encrypted restic repository.
#
# Usage: ./backup.sh [--init] [--check] [--no-prune]
#   --init      create the restic repository first (run once)
#   --check     run `restic check` after the backup
#   --no-prune  skip applying the retention policy
#
# Settings are read from backup.env next to this script (see
# backup.env.example). Run as a user that can read and write vw-data/
# (on Linux that is usually root, e.g. `sudo ./backup.sh`).
set -euo pipefail
umask 077

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
env_file="$script_dir/backup.env"
usage="Usage: $0 [--init] [--check] [--no-prune]"

do_init=false
do_check=false
do_prune=true
for arg in "$@"; do
  case $arg in
    --init) do_init=true ;;
    --check) do_check=true ;;
    --no-prune) do_prune=false ;;
    -h|--help) echo "$usage"; exit 0 ;;
    *) echo "$usage" >&2; exit 2 ;;
  esac
done

log() { printf '[%s] %s\n' "$(date '+%F %T')" "$*"; }
die() { log "ERROR: $*" >&2; exit 1; }

# --- Settings -----------------------------------------------------------------
if [[ -r $env_file ]]; then
  set -a
  # shellcheck source=/dev/null
  source "$env_file"
  set +a
fi

DATA_DIR="${DATA_DIR:-$script_dir/vw-data}"
CONTAINER="${CONTAINER:-vaultwarden}"
KEEP_DAILY="${KEEP_DAILY:-7}"
KEEP_WEEKLY="${KEEP_WEEKLY:-4}"
KEEP_MONTHLY="${KEEP_MONTHLY:-6}"
BACKUP_HOST="${BACKUP_HOST:-$(hostname -s)}"

[[ -n ${RESTIC_REPOSITORY:-} ]] || die "RESTIC_REPOSITORY is not set (see backup.env.example)"
[[ -n ${RESTIC_PASSWORD_FILE:-}${RESTIC_PASSWORD:-} ]] ||
  die "Set RESTIC_PASSWORD_FILE (preferred) or RESTIC_PASSWORD"
if [[ -n ${RESTIC_PASSWORD_FILE:-} && ! -r $RESTIC_PASSWORD_FILE ]]; then
  die "Cannot read RESTIC_PASSWORD_FILE: $RESTIC_PASSWORD_FILE"
fi
command -v restic >/dev/null 2>&1 || die "restic is not installed"
[[ -f $DATA_DIR/db.sqlite3 ]] || die "No database at $DATA_DIR/db.sqlite3"

# --- Staging area (removed on exit) ---------------------------------------------
staging="$(mktemp -d "${TMPDIR:-/tmp}/vw-backup.XXXXXX")"
stopped_container=false
cleanup() {
  if $stopped_container; then
    log "Restarting $CONTAINER"
    docker start "$CONTAINER" >/dev/null || log "WARNING: could not restart $CONTAINER"
  fi
  rm -rf "$staging"
}
trap cleanup EXIT

# --- 1. Consistent copy of the database ------------------------------------------
if command -v sqlite3 >/dev/null 2>&1; then
  log "Copying database with sqlite3 .backup (online, safe while running)"
  sqlite3 "$DATA_DIR/db.sqlite3" ".timeout 10000" ".backup '$staging/db.sqlite3'"
else
  log "sqlite3 not found; stopping $CONTAINER briefly for a cold copy"
  docker stop "$CONTAINER" >/dev/null
  stopped_container=true
  for f in db.sqlite3 db.sqlite3-wal db.sqlite3-shm; do
    [[ -e $DATA_DIR/$f ]] && cp -p "$DATA_DIR/$f" "$staging/"
  done
  docker start "$CONTAINER" >/dev/null
  stopped_container=false
fi

if command -v sqlite3 >/dev/null 2>&1; then
  # Fold any WAL into the copy so the snapshot is a single self-contained file.
  sqlite3 "$staging/db.sqlite3" 'PRAGMA journal_mode=DELETE;' >/dev/null
  result="$(sqlite3 "$staging/db.sqlite3" 'PRAGMA integrity_check;')"
  [[ $result == ok ]] || die "Integrity check failed on the database copy: $result"
  rm -f "$staging/db.sqlite3-wal" "$staging/db.sqlite3-shm"
  log "Database copy passed integrity check"
fi

# --- 2. Other files Vaultwarden needs to restore ----------------------------------
for item in attachments sends config.json rsa_key.pem rsa_key.pub.pem rsa_key.der rsa_key.pub.der; do
  if [[ -e $DATA_DIR/$item ]]; then
    cp -Rp "$DATA_DIR/$item" "$staging/"
  fi
done

# --- 3. restic ----------------------------------------------------------------------
if $do_init; then
  log "Initialising restic repository $RESTIC_REPOSITORY"
  restic init
fi

log "Backing up to $RESTIC_REPOSITORY"
# Back up from inside the staging dir so files sit at the snapshot root.
# The staging dir has a random name, so group snapshots by host and tag (not
# the default host,paths); otherwise every snapshot is its own group, restic
# never finds a parent and the retention policy never removes anything.
(cd "$staging" && restic backup --host "$BACKUP_HOST" --tag vaultwarden --group-by host,tags .)

if $do_prune; then
  log "Applying retention: ${KEEP_DAILY} daily, ${KEEP_WEEKLY} weekly, ${KEEP_MONTHLY} monthly"
  restic forget --host "$BACKUP_HOST" --tag vaultwarden --group-by host,tags \
    --keep-daily "$KEEP_DAILY" --keep-weekly "$KEEP_WEEKLY" --keep-monthly "$KEEP_MONTHLY" \
    --prune
fi

if $do_check; then
  log "Checking repository integrity"
  restic check
fi

log "Backup finished"
