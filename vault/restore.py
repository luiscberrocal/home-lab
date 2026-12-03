#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "click>=8.1",
#     "rich>=13.7",
# ]
# ///
"""Restore Vaultwarden data from the restic repository written by backup.py.

Settings are read from backup.env next to this script (see
backup.env.example). On Linux run it as root (e.g. `sudo uv run --script
restore.py`) so file ownership is restored too.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import click
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

SCRIPT_DIR = Path(__file__).resolve().parent
ENV_FILE = SCRIPT_DIR / "backup.env"
# Only snapshots made by backup.py. No host filter, so a backup taken on the
# old server can be restored on a new one.
FILTER = ("--tag", "vaultwarden")

console = Console(highlight=False, soft_wrap=True)
err_console = Console(stderr=True, highlight=False, soft_wrap=True)


class RestoreError(Exception):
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
        raise RestoreError("RESTIC_REPOSITORY is not set (see backup.env.example)")
    if not os.environ.get("RESTIC_PASSWORD_FILE") and not os.environ.get("RESTIC_PASSWORD"):
        raise RestoreError("Set RESTIC_PASSWORD_FILE (preferred) or RESTIC_PASSWORD")
    if not shutil.which("restic"):
        raise RestoreError("restic is not installed")


def restic(*args: str) -> None:
    result = subprocess.run(["restic", *args])
    if result.returncode != 0:
        raise RestoreError(f"restic {args[0]} failed (exit {result.returncode})")


def human_size(size: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GiB"


def show_snapshots() -> None:
    result = subprocess.run(["restic", "snapshots", "--json", *FILTER], capture_output=True, text=True)
    if result.returncode != 0:
        sys.stderr.write(result.stderr)
        raise RestoreError(f"restic snapshots failed (exit {result.returncode})")
    snapshots = json.loads(result.stdout or "[]")
    if not snapshots:
        console.print("[yellow]No Vaultwarden snapshots in the repository yet.[/]")
        return

    table = Table(title=f"Vaultwarden snapshots in {escape(os.environ['RESTIC_REPOSITORY'])}")
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Time", no_wrap=True)
    table.add_column("Host")
    table.add_column("Files", justify="right")
    table.add_column("Size", justify="right")
    for snap in snapshots:
        when = datetime.fromisoformat(snap["time"]).astimezone()
        # Older restic versions (before 0.17) don't record a summary.
        summary = snap.get("summary") or {}
        files = summary.get("total_files_processed")
        size = summary.get("total_bytes_processed")
        table.add_row(
            snap["short_id"],
            when.strftime("%Y-%m-%d %H:%M:%S"),
            snap.get("hostname", ""),
            "" if files is None else str(files),
            "" if size is None else human_size(size),
        )
    console.print(table)
    console.print(f"[dim]{len(snapshots)} snapshot(s); restore one with --snapshot ID[/]")


def restore_into(directory: Path, snapshot: str) -> None:
    """Restore a snapshot into an empty directory and check the database."""
    log(f"Restoring snapshot '{snapshot}' from {os.environ['RESTIC_REPOSITORY']} into {directory}")
    restic("restore", snapshot, *FILTER, "--target", str(directory))
    database = directory / "db.sqlite3"
    if not database.is_file():
        raise RestoreError("The snapshot has no db.sqlite3; is it a Vaultwarden backup?")
    conn = sqlite3.connect(database)
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()
    if result != "ok":
        raise RestoreError(f"Integrity check failed on the restored database: {result}")
    for suffix in ("-wal", "-shm"):
        Path(f"{database}{suffix}").unlink(missing_ok=True)
    log("Restored database passed integrity check", "green")


def print_commands(title: str, *parts: str) -> None:
    """Print alternating explanations and commands; commands are never wrapped."""
    console.print()
    console.rule(title, align="left")
    for i, part in enumerate(parts):
        if i % 2:
            console.print(f"  [bold]{escape(part)}[/]", soft_wrap=True)
        else:
            console.print(("\n" if i else "") + escape(part))
    console.print()


def container_running(name: str) -> bool:
    if not shutil.which("docker"):
        return False
    result = subprocess.run(
        ["docker", "ps", "--format", "{{.Names}}"], capture_output=True, text=True
    )
    return result.returncode == 0 and name in result.stdout.split()


def raise_on_sigterm(signum: int, frame: object) -> None:
    # Turn SIGTERM into SystemExit so the cleanup and rollback still run.
    sys.exit(128 + signum)


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.option("--list", "list_only", is_flag=True, help="Show the available snapshots and exit.")
@click.option("--snapshot", default="latest", show_default=True, help="Snapshot ID to restore.")
@click.option(
    "--target",
    type=click.Path(file_okay=False, path_type=Path),
    help="Restore into this directory, leaving the live data alone (default: ./vw-restore).",
)
@click.option(
    "--in-place",
    is_flag=True,
    help="Replace the live vw-data/: stop the container, keep the old data as "
    "vw-data.pre-restore-<time>, restore and start the container again.",
)
@click.option("--yes", "assume_yes", is_flag=True, help="Don't ask for confirmation before --in-place.")
def main(list_only: bool, snapshot: str, target: Path | None, in_place: bool, assume_yes: bool) -> None:
    """Restore Vaultwarden data from the restic repository."""
    if in_place and target is not None:
        raise click.UsageError("--target and --in-place cannot be used together")
    os.umask(0o077)
    signal.signal(signal.SIGTERM, raise_on_sigterm)
    try:
        load_env_file(ENV_FILE)
        require_restic_settings()
        if list_only:
            show_snapshots()
        elif in_place:
            restore_in_place(snapshot, assume_yes)
        else:
            restore_to_target(snapshot, target or SCRIPT_DIR / "vw-restore")
    except (
        RestoreError, sqlite3.Error, subprocess.CalledProcessError, OSError, json.JSONDecodeError
    ) as exc:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        err_console.print(f"[dim]\\[{stamp}][/dim] [bold red]ERROR:[/] {escape(str(exc))}")
        sys.exit(1)


def data_dir() -> Path:
    return Path(os.environ.get("DATA_DIR") or SCRIPT_DIR / "vw-data")


def restore_to_target(snapshot: str, target: Path) -> None:
    if target.exists() and any(target.iterdir()):
        raise RestoreError(f"{target} is not empty; remove it or pass another --target")
    target.mkdir(parents=True, exist_ok=True)
    target = target.resolve()
    restore_into(target, snapshot)
    log(f"Done. The live data in {data_dir()} was not changed.", "bold green")
    print_commands(
        "Check the restore",
        "Start a throwaway Vaultwarden on it and log in at http://localhost:1777"
        " (Vaultwarden may adjust the database files):",
        f'docker run --rm -p 1777:80 -v "{target}:/data" vaultwarden/server:latest',
        "To use it for real:",
        f"{sys.argv[0]} --in-place --snapshot {snapshot}",
    )


def restore_in_place(snapshot: str, assume_yes: bool) -> None:
    live = data_dir()
    container = os.environ.get("CONTAINER") or "vaultwarden"
    backup_old = live.with_name(f"{live.name}.pre-restore-{datetime.now():%Y%m%d-%H%M%S}")

    if not assume_yes:
        if not sys.stdin.isatty():
            raise RestoreError("--in-place needs confirmation; pass --yes when running non-interactively")
        console.print(
            Panel(
                f"This replaces [bold]{escape(str(live))}[/] with snapshot [cyan]{escape(snapshot)}[/].\n"
                f"Vaultwarden ([bold]{escape(container)}[/]) will be stopped, and the current data moved to\n"
                f"  {escape(str(backup_old))}",
                title="In-place restore",
                border_style="yellow",
                expand=False,
            )
        )
        if click.prompt("Type 'restore' to continue", default="", show_default=False) != "restore":
            raise RestoreError("Cancelled")

    # Restore next to vw-data (same filesystem) so the final swap is a quick rename.
    staging = Path(tempfile.mkdtemp(prefix=".vw-restore.", dir=live.parent))
    was_running = False
    old_moved = False
    new_in_place = False
    try:
        restore_into(staging, snapshot)

        if container_running(container):
            log(f"Stopping {container}")
            subprocess.run(["docker", "stop", container], check=True, capture_output=True)
            was_running = True

        if live.exists():
            live.rename(backup_old)
            old_moved = True
            log(f"Current data moved to {backup_old}")
        staging.rename(live)
        new_in_place = True
        log(f"Restored data is now in {live}", "bold green")
    finally:
        if old_moved and not new_in_place:
            log("Restore failed; putting the original data back", "yellow")
            try:
                shutil.rmtree(live, ignore_errors=True)
                backup_old.rename(live)
            except OSError:
                log(f"WARNING: original data is still at {backup_old}", "bold red")
        shutil.rmtree(staging, ignore_errors=True)
        if was_running:
            log(f"Starting {container}")
            if subprocess.run(["docker", "start", container], capture_output=True).returncode != 0:
                log(f"WARNING: could not start {container}", "bold red")

    if not was_running:
        log(f"{container} was not running; start it with: docker compose up -d", "yellow")
    if old_moved:
        print_commands(
            "Next steps",
            "Once you have checked the restored vault, delete the old copy:",
            f'rm -rf "{backup_old}"',
            "To undo the restore instead:",
            f'docker stop {container} && rm -rf "{live}" && mv "{backup_old}" "{live}" && docker start {container}',
        )

if __name__ == "__main__":
    main()
