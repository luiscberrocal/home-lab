#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "click>=8.1",
#     "pillow>=11.1",
#     "rich>=13.7",
# ]
# ///
"""Shrink the JPEG photos stored by Homebox, in place.

Homebox names each file after a hash of the uploaded bytes and stores that
path in its database, but never checks the hash again. So each photo keeps its
path and stays a JPEG, the database is only read, and only the MD5 in the
.attrs file next to the photo is updated.

Originals are copied to photo-originals/ first; --restore puts them back.
Homebox's files belong to root, so run it with `just optimize-photos`.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import click
from PIL import Image
from rich.console import Console
from rich.markup import escape

COMPONENT_DIR = Path(__file__).resolve().parent.parent
GPS_IFD = 0x8825
MIN_SAVING = 0.10  # leave a photo alone if it would shrink by less than this

console = Console(highlight=False, soft_wrap=True)


def mb(size: int) -> str:
    return f"{size / 1_000_000:.1f} MB"


def photo_rows(data: Path) -> list[tuple[str, str]]:
    """(path, title) of every JPEG photo in the database, one per file."""
    db = data / "homebox.db"
    if not db.is_file():
        raise click.ClickException(f"{db} not found")
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return conn.execute(
            "SELECT path, min(title) FROM attachments "
            "WHERE type = 'photo' AND mime_type = 'image/jpeg' GROUP BY path ORDER BY min(title)"
        ).fetchall()
    finally:
        conn.close()


def shrink(content: bytes, max_size: int, quality: int, strip_gps: bool) -> bytes | None:
    """The smaller JPEG, or None if the photo should be left alone."""
    with Image.open(io.BytesIO(content)) as image:
        # Phones' Ultra HDR photos are MPO: a JPEG with a gain map appended.
        if image.format not in ("JPEG", "MPO"):
            return None
        # Already small, or done by an earlier run: don't lose quality twice.
        if max(image.size) <= max_size:
            return None
        # Orientation lives in the EXIF, which is kept, so don't rotate pixels.
        exif = image.info.get("exif", b"")
        if strip_gps:
            tags = image.getexif()
            if GPS_IFD in tags:
                del tags[GPS_IFD]
                exif = tags.tobytes()
        icc = image.info.get("icc_profile")
        image.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        # xmp is dropped: on Ultra HDR photos it describes the removed gain map.
        image.save(
            out, "JPEG", quality=quality, optimize=True, progressive=True,
            exif=exif, icc_profile=icc, xmp=b"",
        )
    result = out.getvalue()
    return result if len(result) <= len(content) * (1 - MIN_SAVING) else None


def write_atomic(target: Path, content: bytes, like: Path) -> None:
    """Replace target in one step, with the owner and mode of `like`."""
    info = like.stat()
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=".optimize-")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.chmod(info.st_mode & 0o777)
        if os.geteuid() == 0:
            os.chown(tmp, info.st_uid, info.st_gid)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def replace_photo(photo: Path, content: bytes) -> None:
    """Write the photo and the matching MD5 in its .attrs file."""
    write_atomic(photo, content, like=photo)
    attrs = photo.with_name(photo.name + ".attrs")
    if attrs.is_file():
        values = json.loads(attrs.read_text())
        values["md5"] = base64.b64encode(hashlib.md5(content).digest()).decode()
        write_atomic(attrs, json.dumps(values, separators=(",", ":")).encode() + b"\n", like=attrs)


def confirm(question: str, yes: bool) -> None:
    if yes:
        return
    if not sys.stdin.isatty():
        raise click.ClickException("no terminal to ask for confirmation: pass --yes")
    click.confirm(question, default=False, abort=True)


def require_write(folder: Path) -> None:
    if not os.access(folder, os.W_OK):
        raise click.ClickException(f"cannot write to {folder}: run `just optimize-photos`, which uses sudo")


def restore_originals(data: Path, originals: Path, dry_run: bool, yes: bool) -> None:
    changed = []
    for path, title in photo_rows(data):
        saved, photo = originals / path, data / path
        if saved.is_file() and photo.is_file() and saved.read_bytes() != photo.read_bytes():
            changed.append((saved, photo, title))
    for _, _, title in changed:
        console.print(f"  {escape(title)}")
    console.print(f"{len(changed)} photo(s) to restore")
    if dry_run or not changed:
        return
    confirm("Put these originals back?", yes)
    for saved, photo, _ in changed:
        require_write(photo.parent)
        replace_photo(photo, saved.read_bytes())
    console.print("[green]Originals restored[/green]")


@click.command(help=__doc__)
@click.option("--max-size", default=2048, show_default=True, type=click.IntRange(min=500),
              help="Longest side in pixels; smaller photos are left alone.")
@click.option("--quality", default=82, show_default=True, type=click.IntRange(40, 95), help="JPEG quality.")
@click.option("--strip-gps", is_flag=True, help="Also remove the location from the photos it shrinks.")
@click.option("--dry-run", is_flag=True, help="Show what would change and write nothing.")
@click.option("--restore", is_flag=True, help="Put the saved originals back.")
@click.option("--yes", is_flag=True, help="Don't ask before writing.")
@click.option("--data", default=COMPONENT_DIR / "data", type=click.Path(file_okay=False, path_type=Path),
              help="Homebox data folder.")
@click.option("--originals", default=COMPONENT_DIR / "photo-originals",
              type=click.Path(file_okay=False, path_type=Path), help="Where originals are saved.")
def main(max_size: int, quality: int, strip_gps: bool, dry_run: bool, restore: bool, yes: bool,
         data: Path, originals: Path) -> None:
    if restore:
        restore_originals(data, originals, dry_run, yes)
        return

    planned: list[tuple[str, bytes]] = []
    before = after = skipped = failed = 0
    for path, title in photo_rows(data):
        try:
            content = (data / path).read_bytes()
            result = shrink(content, max_size, quality, strip_gps)
        except Exception as exc:  # one bad photo must not stop the rest
            failed += 1
            console.print(f"[red]  {escape(title)}: {escape(str(exc))}[/red]")
            continue
        if result is None:
            skipped += 1
            continue
        planned.append((path, result))
        before += len(content)
        after += len(result)
        console.print(f"  {escape(title)}: {mb(len(content))} -> {mb(len(result))}")

    console.print(f"{len(planned)} to shrink ({mb(before)} -> {mb(after)}), "
                  f"{skipped} left alone, {failed} failed")
    if planned and not dry_run:
        confirm(f"Shrink these photos? Originals are saved in {originals}.", yes)
        for path, result in planned:
            photo, saved = data / path, originals / path
            if not photo.is_file():  # deleted in Homebox while we waited
                continue
            require_write(photo.parent)
            # The name is a hash of the original, so an existing copy is the same photo.
            if not saved.is_file():
                saved.parent.mkdir(parents=True, exist_ok=True)
                partial = saved.with_name(saved.name + ".partial")
                shutil.copy2(photo, partial)
                os.replace(partial, saved)
            replace_photo(photo, result)
        console.print(f"[green]Done.[/green] Originals are in {escape(str(originals))}")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
