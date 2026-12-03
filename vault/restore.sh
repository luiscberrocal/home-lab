#!/usr/bin/env bash
# Restore Vaultwarden data from the restic repository written by backup.sh.
#
# Usage: ./restore.sh [--list] [--snapshot ID] [--target DIR | --in-place] [--yes]
#   --list         show the available snapshots and exit
#   --snapshot ID  snapshot to restore (default: latest)
#   --target DIR   restore into DIR, leaving the live data alone
#                  (default: ./vw-restore). Use this to test a backup.
#   --in-place     replace the live vw-data/: stops the container, moves the
#                  current data to vw-data.pre-restore-<time>, restores and
#                  starts the container again
#   --yes          don't ask for confirmation before --in-place
#
# Settings are read from backup.env next to this script (see
# backup.env.example). On Linux run it as root (e.g. `sudo ./restore.sh`)
# so file ownership is restored too.
set -euo pipefail
umask 077

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
env_file="$script_dir/backup.env"
usage="Usage: $0 [--list] [--snapshot ID] [--target DIR | --in-place] [--yes]"

snapshot=latest
target=""
in_place=false
assume_yes=false
list_only=false
while [[ $# -gt 0 ]]; do
  case $1 in
    --list) list_only=true ;;
    --snapshot) [[ $# -ge 2 ]] || { echo "$usage" >&2; exit 2; }; snapshot=$2; shift ;;
    --target) [[ $# -ge 2 ]] || { echo "$usage" >&2; exit 2; }; target=$2; shift ;;
    --in-place) in_place=true ;;
    --yes) assume_yes=true ;;
    -h|--help) echo "$usage"; exit 0 ;;
    *) echo "$usage" >&2; exit 2 ;;
  esac
  shift
done
if $in_place && [[ -n $target ]]; then
  echo "--target and --in-place cannot be used together" >&2
  exit 2
fi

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

[[ -n ${RESTIC_REPOSITORY:-} ]] || die "RESTIC_REPOSITORY is not set (see backup.env.example)"
[[ -n ${RESTIC_PASSWORD_FILE:-}${RESTIC_PASSWORD:-} ]] ||
  die "Set RESTIC_PASSWORD_FILE (preferred) or RESTIC_PASSWORD"
command -v restic >/dev/null 2>&1 || die "restic is not installed"

# Only snapshots made by backup.sh. No host filter, so a backup taken on the
# old server can be restored on a new one.
filter=(--tag vaultwarden)

if $list_only; then
  restic snapshots "${filter[@]}"
  exit 0
fi

# Restore a snapshot into an empty directory and check the database.
restore_into() {
  local dir=$1
  log "Restoring snapshot '$snapshot' from $RESTIC_REPOSITORY into $dir"
  restic restore "$snapshot" "${filter[@]}" --target "$dir"
  [[ -f $dir/db.sqlite3 ]] || die "The snapshot has no db.sqlite3; is it a Vaultwarden backup?"
  if command -v sqlite3 >/dev/null 2>&1; then
    local result
    result="$(sqlite3 "$dir/db.sqlite3" 'PRAGMA integrity_check;')"
    [[ $result == ok ]] || die "Integrity check failed on the restored database: $result"
    rm -f "$dir/db.sqlite3-wal" "$dir/db.sqlite3-shm"
    log "Restored database passed integrity check"
  else
    log "sqlite3 not found; skipping the database integrity check"
  fi
}

# --- Restore to a separate directory (default) ----------------------------------
if ! $in_place; then
  target="${target:-$script_dir/vw-restore}"
  if [[ -e $target && -n $(ls -A "$target" 2>/dev/null) ]]; then
    die "$target is not empty; remove it or pass another --target"
  fi
  mkdir -p "$target"
  restore_into "$target"
  target="$(cd "$target" && pwd)"
  log "Done. The live data in $DATA_DIR was not changed."
  cat <<EOF

To check the restore, start a throwaway Vaultwarden on it and log in at
http://localhost:1777 (note: Vaultwarden may adjust the database files):

  docker run --rm -p 1777:80 -v "$target:/data" vaultwarden/server:latest

To use it for real, run: $0 --in-place --snapshot $snapshot
EOF
  exit 0
fi

# --- Replace the live data (--in-place) -------------------------------------------
data_parent="$(dirname "$DATA_DIR")"
backup_old="$DATA_DIR.pre-restore-$(date +%Y%m%d-%H%M%S)"

if ! $assume_yes; then
  [[ -t 0 ]] || die "--in-place needs confirmation; pass --yes when running non-interactively"
  echo "This replaces $DATA_DIR with snapshot '$snapshot'."
  echo "Vaultwarden ($CONTAINER) will be stopped, and the current data moved to"
  echo "  $backup_old"
  read -r -p "Type 'restore' to continue: " answer
  [[ $answer == restore ]] || die "Cancelled"
fi

# Restore next to vw-data (same filesystem) so the final swap is a quick rename.
staging="$(mktemp -d "$data_parent/.vw-restore.XXXXXX")"
was_running=false
old_moved=false
new_in_place=false
cleanup() {
  local status=$?
  if [[ $status -ne 0 ]]; then
    # Put the original data back if the swap did not complete.
    if $old_moved && ! $new_in_place; then
      log "Restore failed; putting the original data back"
      rm -rf "$DATA_DIR"
      mv "$backup_old" "$DATA_DIR" || log "WARNING: original data is still at $backup_old"
    fi
  fi
  rm -rf "$staging"
  if $was_running; then
    log "Starting $CONTAINER"
    docker start "$CONTAINER" >/dev/null || log "WARNING: could not start $CONTAINER"
  fi
}
trap cleanup EXIT

restore_into "$staging"

if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx "$CONTAINER"; then
  log "Stopping $CONTAINER"
  docker stop "$CONTAINER" >/dev/null
  was_running=true
fi

if [[ -e $DATA_DIR ]]; then
  mv "$DATA_DIR" "$backup_old"
  old_moved=true
  log "Current data moved to $backup_old"
fi
mv "$staging" "$DATA_DIR"
new_in_place=true
log "Restored data is now in $DATA_DIR"

if ! $was_running; then
  log "$CONTAINER was not running; start it with: docker compose up -d"
fi
if $old_moved; then
  cat <<EOF

Once you have checked the restored vault, delete the old copy:
  rm -rf "$backup_old"
To undo the restore instead:
  docker stop $CONTAINER && rm -rf "$DATA_DIR" && mv "$backup_old" "$DATA_DIR" && docker start $CONTAINER
EOF
fi
