#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "click>=8.1",
#     "pydantic-settings>=2.3",
#     "rich>=13.7",
# ]
# ///
"""Copy a folder to a mounted NAS share, resuming where an earlier copy stopped.

Files already on the NAS with the same size and modified time are skipped, so
after a failure just run it again. Nothing is ever deleted from the source.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path

import click
from pydantic import ValidationError
from pydantic_settings import SettingsError
from rich.console import Console
from rich.filesize import decimal
from rich.markup import escape
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TaskProgressColumn,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)

from settings import Settings

# Files are written under this name, then renamed once complete.
PARTIAL_NAME = ".nas-copy.partial"

console = Console(highlight=False)


class CopyError(Exception):
    """A failure that ends the run with a clear message."""


@dataclass
class Item:
    source: Path
    target: Path
    size: int
    replaces: bool


@dataclass
class Plan:
    items: list[Item] = field(default_factory=list)
    folders: list[Path] = field(default_factory=list)
    done_files: int = 0
    done_bytes: int = 0
    kept: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def pending_bytes(self) -> int:
        return sum(item.size for item in self.items)


def check_destination(destination: Path) -> None:
    """Make sure the NAS is there, so nothing is written to the Mac instead."""
    parts = destination.parts
    if len(parts) >= 3 and parts[1] == "Volumes" and not os.path.ismount(Path(*parts[:3])):
        raise CopyError(f"{Path(*parts[:3])} is not mounted. Reconnect the NAS and run this again.")
    if not destination.is_dir():
        raise CopyError(f"Destination folder not found: {destination}")


def build_plan(source: Path, target_root: Path, settings: Settings, keep_newer: bool) -> Plan:
    """Compare both sides and list the files that still need copying."""
    plan = Plan()

    def excluded(name: str) -> bool:
        return any(fnmatch(name, pattern) for pattern in settings.exclude)

    def unreadable(exc: OSError) -> None:
        plan.problems.append(f"{exc.filename}: {exc.strerror}")

    with console.status("Scanning...") as status:
        for folder, dirs, files in os.walk(source, onerror=unreadable):
            here = Path(folder)
            target_dir = target_root / here.relative_to(source)
            plan.folders.append(target_dir)
            for name in [d for d in dirs if (here / d).is_symlink() and not excluded(d)]:
                plan.problems.append(f"{here / name}: symbolic link, not copied")
            dirs[:] = sorted(d for d in dirs if not excluded(d) and not (here / d).is_symlink())

            for name in sorted(files):
                if excluded(name):
                    continue
                path, target = here / name, target_dir / name
                try:
                    if path.is_symlink() or not path.is_file():
                        plan.problems.append(f"{path}: link or special file, not copied")
                        continue
                    stat = path.stat()
                    try:
                        existing = target.stat()
                    except FileNotFoundError:
                        existing = None
                except OSError as exc:
                    plan.problems.append(f"{path}: {exc}")
                    continue
                if (
                    existing
                    and existing.st_size == stat.st_size
                    and abs(existing.st_mtime - stat.st_mtime) <= settings.mtime_tolerance
                ):
                    plan.done_files += 1
                    plan.done_bytes += stat.st_size
                elif (
                    keep_newer
                    and existing
                    and existing.st_mtime - stat.st_mtime > settings.mtime_tolerance
                ):
                    plan.kept.append(
                        f"{path.relative_to(source)}"
                        f" (NAS {decimal(existing.st_size)}, Mac {decimal(stat.st_size)})"
                    )
                else:
                    plan.items.append(Item(path, target, stat.st_size, existing is not None))
            status.update(f"Scanning... {plan.done_files + len(plan.kept) + len(plan.items):,} files")
    return plan


def copy_file(item: Item, chunk_size: int, progress: Progress, tasks: list) -> None:
    """Copy one file under a temporary name, then move it into place."""
    partial = item.target.parent / PARTIAL_NAME
    copied = 0
    try:
        before = item.source.stat()
        with item.source.open("rb") as reader, partial.open("wb") as writer:
            while chunk := reader.read(chunk_size):
                writer.write(chunk)
                copied += len(chunk)
                for task in tasks:
                    progress.advance(task, len(chunk))
            writer.flush()
            os.fsync(writer.fileno())
        after = item.source.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise OSError("the file changed while it was being copied")
        if partial.stat().st_size != copied:
            raise OSError("the copy on the NAS has the wrong size")
        os.utime(partial, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(partial, item.target)
    except BaseException as exc:
        # Drop the unfinished file, and take it off the bars unless stopping.
        if isinstance(exc, Exception):
            for task in tasks:
                progress.advance(task, -copied)
        try:
            partial.unlink(missing_ok=True)
        except OSError:
            pass  # The NAS may be gone; the next run overwrites it.
        raise


def run_copy(plan: Plan, source: Path, destination: Path, settings: Settings) -> list[str]:
    """Copy everything in the plan and return the files that failed."""
    failures: list[str] = []
    progress = Progress(
        TextColumn("{task.description}", markup=False),
        BarColumn(),
        TaskProgressColumn(),
        DownloadColumn(),
        TransferSpeedColumn(),
        TimeRemainingColumn(),
        console=console,
    )
    with progress:
        total = progress.add_task(
            "Total", total=plan.done_bytes + plan.pending_bytes, completed=plan.done_bytes
        )
        for folder in plan.folders:
            check_destination(destination)
            try:
                folder.mkdir(exist_ok=True)
            except OSError as exc:
                check_destination(destination)
                failures.append(f"{folder}: {exc}")

        for number, item in enumerate(plan.items, 1):
            name = item.source.name
            label = name if len(name) <= 30 else name[:29] + "…"
            current = progress.add_task(label, total=item.size)
            progress.update(total, description=f"Total ({number:,}/{len(plan.items):,})")
            for attempt in range(settings.retries + 1):
                check_destination(destination)
                try:
                    copy_file(item, settings.chunk_mib * 1024**2, progress, [total, current])
                    break
                except OSError as exc:
                    check_destination(destination)
                    relative = item.source.relative_to(source)
                    if attempt == settings.retries:
                        failures.append(f"{relative}: {exc}")
                    else:
                        progress.console.print(f"[yellow]Retrying {escape(str(relative))}: {escape(str(exc))}[/]")
                        time.sleep(settings.retry_delay)
            progress.remove_task(current)
    return failures


def keep_awake() -> None:
    """Stop the Mac from idle sleeping until this process ends."""
    if sys.platform == "darwin" and shutil.which("caffeinate"):
        subprocess.Popen(["caffeinate", "-ims", "-w", str(os.getpid())])


def print_problems(title: str, problems: list[str]) -> None:
    if problems:
        console.print(f"[yellow]{title} ({len(problems)}):[/]")
        for problem in problems:
            console.print(f"  {escape(problem)}")


@click.command(help=__doc__)
@click.argument("source", required=False, type=click.Path(path_type=Path))
@click.argument("destination", required=False, type=click.Path(path_type=Path))
@click.option("-n", "--dry-run", is_flag=True, help="List what would be copied, then stop.")
@click.option("-y", "--yes", is_flag=True, help="Replace differing files on the NAS without asking.")
@click.option(
    "--keep-newer/--no-keep-newer",
    default=None,
    help="Keep a differing NAS file when it is newer. Default: NAS_COPY_KEEP_NEWER, else off.",
)
def main(
    source: Path | None,
    destination: Path | None,
    dry_run: bool,
    yes: bool,
    keep_newer: bool | None,
) -> None:
    try:
        settings = Settings()
    except (SettingsError, ValidationError) as exc:
        raise click.ClickException(f"Invalid settings:\n{exc}") from exc
    source = source or settings.source
    destination = destination or settings.destination
    if keep_newer is None:
        keep_newer = settings.keep_newer
    if not source or not destination:
        raise click.UsageError("Give SOURCE and DESTINATION, or set them in .env.")
    source, destination = source.expanduser().resolve(), destination.expanduser().resolve()

    try:
        if not source.is_dir():
            raise CopyError(f"Source folder not found: {source}")
        check_destination(destination)
        # Same layout as Finder: the folder itself goes inside the destination.
        target_root = destination / source.name
        if target_root.is_relative_to(source) or source.is_relative_to(target_root):
            raise CopyError("Source and destination overlap.")

        console.print(f"From [bold]{escape(str(source))}[/]\nTo   [bold]{escape(str(target_root))}[/]")
        plan = build_plan(source, target_root, settings, keep_newer)
        check_destination(destination)
        replacing = sum(item.replaces for item in plan.items)
        console.print(f"Already on the NAS: {plan.done_files:,} files, {decimal(plan.done_bytes)}")
        console.print(
            f"To copy: {len(plan.items):,} files, {decimal(plan.pending_bytes)}"
            f" ({replacing:,} replace a different version)"
        )

        print_problems("Keeping newer files on the NAS, check any that look too small", plan.kept)

        if dry_run:
            for item in plan.items:
                mark = "replace" if item.replaces else "new"
                name = escape(str(item.source.relative_to(source)))
                console.print(f"  {mark:<8}{name} ({decimal(item.size)})")
            print_problems("Not copied", plan.problems)
            sys.exit(1 if plan.problems else 0)

        free = shutil.disk_usage(destination).free
        if plan.pending_bytes > free:
            console.print(f"[yellow]Warning: the NAS reports only {decimal(free)} free.[/]")
        if replacing and not yes:
            click.confirm(f"Replace {replacing:,} differing files on the NAS?", abort=True)

        keep_awake()
        failures = run_copy(plan, source, destination, settings)
    except CopyError as exc:
        raise click.ClickException(str(exc)) from exc
    except KeyboardInterrupt:
        console.print("\n[yellow]Stopped. Run the same command again to continue.[/]")
        sys.exit(130)

    print_problems("Not copied", plan.problems)
    print_problems("Failed", failures)
    if failures or plan.problems:
        console.print("[red]Finished with problems.[/] Run it again to retry failed files.")
        sys.exit(1)
    if plan.kept:
        console.print(f"[green]Done.[/] Kept {len(plan.kept):,} newer files on the NAS.")
    else:
        console.print("[green]Done. Every file is on the NAS.[/]")


if __name__ == "__main__":
    main()
