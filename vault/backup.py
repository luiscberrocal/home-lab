#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "click>=8.1",
#     "rich>=13.7",
# ]
# ///
"""Back up Vaultwarden (vw-data/) to an encrypted restic repository.

Settings are read from backup.env next to this script (see
backup.env.example). On Linux run it as root (e.g. `sudo uv run --script
backup.py`) so it can read vw-data/ and keep file ownership.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import click
from rich.console import Console
from rich.markup import escape

SCRIPT_DIR = Path(__file__).resolve().parent
ENV_FILE = SCRIPT_DIR / "backup.env"
TAG = "vaultwarden"
# `restic backup --group-by` first appeared in 0.16.0.
MIN_RESTIC = (0, 16, 0)
# Everything in vw-data/ that a restore needs, apart from the database.
EXTRA_ITEMS = (
    "attachments",
    "sends",
    "config.json",
    "rsa_key.pem",
    "rsa_key.pub.pem",
    "rsa_key.der",
    "rsa_key.pub.der",
)

console = Console(highlight=False, soft_wrap=True)
err_console = Console(stderr=True, highlight=False, soft_wrap=True)


class BackupError(Exception):
    """A failure that ends the run with a clear message."""


def log(message: str, style: str = "") -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    text = escape(message)
    console.print(f"[dim]\\[{stamp}][/dim] " + (f"[{style}]{text}[/{style}]" if style else text))


def load_env_file(path: Path) -> None:
    """Read KEY=VALUE lines into os.environ, as `set -a; source file` did.

    Handles blank lines, comments, an optional `export`, quoted values and
    inline `# comments` after unquoted values, and expands ~ and $VARS as the
    shell would. Values in the file win over the existing environment, so
    restic and rclone see them too.
    """
    if not path.is_file():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key.isidentifier():
            continue
        value = value.strip()
        quote = value[:1]
        if quote in {'"', "'"} and quote in value[1:]:
            value = value[1 : value.index(quote, 1)]
        else:
            quote = ""
            for marker in (" #", "\t#"):
                if marker in value:
                    value = value[: value.index(marker)]
            value = value.strip()
        # Expand like the shell: ~ only when unquoted, $VARS unless single-quoted.
        if not quote:
            value = os.path.expanduser(value)
        if quote != "'":
            value = os.path.expandvars(value)
        os.environ[key] = value


def require_restic_settings() -> None:
    if not os.environ.get("RESTIC_REPOSITORY"):
        raise BackupError("RESTIC_REPOSITORY is not set (see backup.env.example)")
    password_file = os.environ.get("RESTIC_PASSWORD_FILE")
    if not password_file and not os.environ.get("RESTIC_PASSWORD"):
        raise BackupError("Set RESTIC_PASSWORD_FILE (preferred) or RESTIC_PASSWORD")
    if password_file and not os.access(password_file, os.R_OK):
        raise BackupError(f"Cannot read RESTIC_PASSWORD_FILE: {password_file}")
    if not shutil.which("restic"):
        raise BackupError("restic is not installed")
    output = subprocess.run(["restic", "version"], capture_output=True, text=True).stdout
    found = re.match(r"restic (\d+)\.(\d+)\.(\d+)", output)
    if found and tuple(map(int, found.groups())) < MIN_RESTIC:
        need = ".".join(map(str, MIN_RESTIC))
        raise BackupError(
            f"restic {'.'.join(found.groups())} is too old; {need} or newer is needed "
            "(distro packages are often older, see README)"
        )


def restic(*args: str, cwd: Path | None = None) -> None:
    result = subprocess.run(["restic", *args], cwd=cwd)
    if result.returncode != 0:
        raise BackupError(f"restic {args[0]} failed (exit {result.returncode})")


def copy_database(source: Path, dest: Path) -> None:
    """Take a consistent copy of the live SQLite database and check it."""
    # Not opened read-only: a reader of a WAL database needs to use the -shm
    # file, which fails in read-only mode when Vaultwarden is not running.
    src = sqlite3.connect(source, timeout=10)
    try:
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst)
            # Fold any WAL into the copy so the snapshot is one self-contained file.
            dst.execute("PRAGMA journal_mode=DELETE")
            result = dst.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            dst.close()
    finally:
        src.close()
    for suffix in ("-wal", "-shm"):
        Path(f"{dest}{suffix}").unlink(missing_ok=True)
    if result != "ok":
        raise BackupError(f"Integrity check failed on the database copy: {result}")


def copy_item(source: Path, staging: Path) -> None:
    # cp -Rp keeps modes, times and (as root) ownership, which shutil does not.
    subprocess.run(["cp", "-Rp", str(source), str(staging)], check=True)


def raise_on_sigterm(signum: int, frame: object) -> None:
    # Turn SIGTERM into SystemExit so the staging copy is still removed.
    sys.exit(128 + signum)


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.option("--init", "do_init", is_flag=True, help="Create the restic repository first (run once).")
@click.option("--check", "do_check", is_flag=True, help="Run `restic check` after the backup.")
@click.option("--no-prune", is_flag=True, help="Skip applying the retention policy.")
def main(do_init: bool, do_check: bool, no_prune: bool) -> None:
    """Back up Vaultwarden to an encrypted restic repository."""
    os.umask(0o077)
    signal.signal(signal.SIGTERM, raise_on_sigterm)
    try:
        run_backup(do_init, do_check, not no_prune)
    except (BackupError, sqlite3.Error, subprocess.CalledProcessError, OSError) as exc:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        err_console.print(f"[dim]\\[{stamp}][/dim] [bold red]ERROR:[/] {escape(str(exc))}")
        sys.exit(1)


def run_backup(do_init: bool, do_check: bool, do_prune: bool) -> None:
    load_env_file(ENV_FILE)
    data_dir = Path(os.environ.get("DATA_DIR") or SCRIPT_DIR / "vw-data")
    keep = {
        "daily": os.environ.get("KEEP_DAILY") or "7",
        "weekly": os.environ.get("KEEP_WEEKLY") or "4",
        "monthly": os.environ.get("KEEP_MONTHLY") or "6",
    }
    host = os.environ.get("BACKUP_HOST") or socket.gethostname().split(".")[0]
    repository = os.environ.get("RESTIC_REPOSITORY", "")

    require_restic_settings()
    database = data_dir / "db.sqlite3"
    if not database.is_file():
        raise BackupError(f"No database at {database}")

    with tempfile.TemporaryDirectory(prefix="vw-backup.") as tmp:
        staging = Path(tmp)

        log("Copying database with the SQLite backup API (safe while running)")
        copy_database(database, staging / "db.sqlite3")
        log("Database copy passed integrity check", "green")

        copied = [name for name in EXTRA_ITEMS if (data_dir / name).exists()]
        for name in copied:
            copy_item(data_dir / name, staging)
        if copied:
            log(f"Added {', '.join(copied)}")

        if do_init:
            exists = subprocess.run(
                ["restic", "cat", "config"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            ).returncode == 0
            if exists:
                log(f"Repository {repository} already exists, skipping init")
            else:
                log(f"Initialising restic repository {repository}")
                restic("init")

        log(f"Backing up to {repository}")
        # Back up from inside the staging dir so files sit at the snapshot root.
        # The staging dir has a random name, so group snapshots by host and tag
        # (not the default host,paths); otherwise every snapshot is its own
        # group, restic never finds a parent and retention never removes anything.
        restic("backup", "--host", host, "--tag", TAG, "--group-by", "host,tags", ".", cwd=staging)

    if do_prune:
        log(f"Applying retention: {keep['daily']} daily, {keep['weekly']} weekly, {keep['monthly']} monthly")
        restic(
            "forget", "--host", host, "--tag", TAG, "--group-by", "host,tags",
            "--keep-daily", keep["daily"], "--keep-weekly", keep["weekly"],
            "--keep-monthly", keep["monthly"], "--prune",
        )

    if do_check:
        log("Checking repository integrity")
        restic("check")

    log("Backup finished", "bold green")


if __name__ == "__main__":
    main()
