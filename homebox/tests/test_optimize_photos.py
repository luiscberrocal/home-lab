"""optimize_photos.py on a fake Homebox data folder (never homebox/data)."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import sqlite3
import sys
from pathlib import Path

import pytest
from PIL import Image

import optimize_photos
from conftest import Stdin, make_photo

GPS_IFD = optimize_photos.GPS_IFD


def md5(content: bytes) -> str:
    return base64.b64encode(hashlib.md5(content).digest()).decode()


class DataDir:
    """A Homebox data folder: homebox.db with an attachments table, and the files."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.originals = root.parent / "photo-originals"
        root.mkdir()
        self.db = sqlite3.connect(root / "homebox.db")
        self.db.execute("CREATE TABLE attachments (path TEXT, title TEXT, type TEXT, mime_type TEXT)")

    def add(self, rel: str, title: str, photo: Path | None = None, *, type_: str = "photo",
            mime: str = "image/jpeg", attrs: bool = True) -> Path:
        target = self.root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if photo is not None:
            target.write_bytes(photo.read_bytes())
            if attrs:
                attrs_file = target.with_name(target.name + ".attrs")
                attrs_file.write_text(json.dumps({"content_type": mime, "md5": md5(target.read_bytes())}))
        self.db.execute("INSERT INTO attachments VALUES (?, ?, ?, ?)", (rel, title, type_, mime))
        self.db.commit()
        return target


@pytest.fixture
def data(tmp_path: Path) -> DataDir:
    return DataDir(tmp_path / "data")


@pytest.fixture
def big(tmp_path: Path) -> Path:
    """A 3000x2000 noisy JPEG (noise, so shrinking saves a lot) with GPS in its EXIF."""
    path = tmp_path / "src" / "big.jpg"
    path.parent.mkdir()
    image = Image.effect_noise((3000, 2000), 64).convert("RGB")
    exif = image.getexif()
    exif[0x010F] = "PhoneMaker"  # Make
    exif.get_ifd(GPS_IFD)[2] = (8.0, 58.0, 0.0)  # GPSLatitude
    image.save(path, quality=95, exif=exif.tobytes())
    return path


@pytest.fixture
def run(data: DataDir, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture):
    monkeypatch.setattr(optimize_photos.console, "width", 200)

    def _run(*args: str, answer: str | None = None):
        monkeypatch.setattr(sys, "stdin", Stdin(answer or "", tty=answer is not None))
        with pytest.raises(SystemExit) as exit_info:
            optimize_photos.main(["--data", str(data.root), "--originals", str(data.originals), *args])
        captured = capsys.readouterr()
        return exit_info.value.code or 0, captured.out + captured.err

    return _run


def test_shrinks_keeps_original_and_updates_md5(run, data: DataDir, big: Path):
    photo = data.add("g1/documents/abc", "Drill.jpg", big)
    before = photo.read_bytes()

    code, out = run("--yes")

    assert code == 0, out
    assert "1 to shrink" in out
    after = photo.read_bytes()
    assert len(after) < len(before)
    assert max(Image.open(photo).size) == 2048
    assert (data.originals / "g1/documents/abc").read_bytes() == before
    attrs = json.loads(photo.with_name("abc.attrs").read_text())
    assert attrs == {"content_type": "image/jpeg", "md5": md5(after)}


def test_keeps_exif_and_gps_unless_asked(run, data: DataDir, big: Path):
    kept = data.add("a", "Kept.jpg", big)
    run("--yes")
    exif = Image.open(kept).getexif()
    assert exif[0x010F] == "PhoneMaker" and GPS_IFD in exif


def test_strip_gps(run, data: DataDir, big: Path):
    photo = data.add("a", "NoGps.jpg", big)

    run("--yes", "--strip-gps")

    exif = Image.open(photo).getexif()
    assert exif[0x010F] == "PhoneMaker"
    assert GPS_IFD not in exif


def test_second_run_changes_nothing(run, data: DataDir, big: Path):
    photo = data.add("a", "Drill.jpg", big)
    run("--yes")
    once = photo.read_bytes()

    code, out = run("--yes")

    assert code == 0
    assert "0 to shrink" in out and "1 left alone" in out
    assert photo.read_bytes() == once


def test_dry_run_writes_nothing(run, data: DataDir, big: Path):
    photo = data.add("a", "Drill.jpg", big)
    before = photo.read_bytes()

    code, out = run("--dry-run")

    assert code == 0
    assert "1 to shrink" in out
    assert photo.read_bytes() == before
    assert not data.originals.exists()


def test_without_terminal_needs_yes(run, data: DataDir, big: Path):
    photo = data.add("a", "Drill.jpg", big)
    before = photo.read_bytes()

    code, out = run()

    assert code == 1
    assert "pass --yes" in out
    assert photo.read_bytes() == before


def test_answer_no_changes_nothing(run, data: DataDir, big: Path):
    photo = data.add("a", "Drill.jpg", big)
    before = photo.read_bytes()

    code, _ = run(answer="n\n")

    assert code == 1  # click.Abort
    assert photo.read_bytes() == before


def test_leaves_small_non_jpeg_and_unlisted_files_alone(run, data: DataDir, tmp_path: Path, big: Path):
    small = data.add("small", "Small.jpg", make_photo(tmp_path / "s.jpg", size=(800, 600)))
    png = tmp_path / "p.png"
    Image.new("RGB", (3000, 2000)).save(png)
    data.add("png", "Shot.png", png, mime="image/png")  # not image/jpeg in the db: never listed
    data.add("manual", "Manual.pdf", big, type_="attachment")
    before = {p: p.read_bytes() for p in (small, data.root / "png", data.root / "manual")}

    code, out = run("--yes")

    assert code == 0
    assert "0 to shrink" in out and "1 left alone" in out
    assert all(p.read_bytes() == content for p, content in before.items())


def test_photo_that_would_barely_shrink_is_left_alone(big: Path):
    once = optimize_photos.shrink(big.read_bytes(), 2048, 82, False)
    assert once is not None
    # Already re-encoded at this quality: a second pass saves less than MIN_SAVING.
    assert optimize_photos.shrink(once, 2000, 82, False) is None


def test_bad_photo_is_reported_and_others_done(run, data: DataDir, big: Path):
    bad = data.root / "bad"
    data.add("bad", "Broken.jpg")
    bad.write_bytes(b"not a jpeg")
    good = data.add("good", "Drill.jpg", big)
    before = good.read_bytes()

    code, out = run("--yes")

    assert code == 1
    assert "Broken.jpg" in out and "1 failed" in out
    assert good.read_bytes() != before


def test_restore_puts_originals_back(run, data: DataDir, big: Path):
    photo = data.add("a", "Drill.jpg", big)
    original = photo.read_bytes()
    run("--yes")

    code, out = run("--restore", "--yes")

    assert code == 0, out
    assert "1 photo(s) to restore" in out
    assert photo.read_bytes() == original
    assert json.loads(photo.with_name("a.attrs").read_text())["md5"] == md5(original)


def test_restore_dry_run(run, data: DataDir, big: Path):
    photo = data.add("a", "Drill.jpg", big)
    run("--yes")
    shrunk = photo.read_bytes()

    code, out = run("--restore", "--dry-run")

    assert code == 0
    assert "1 photo(s) to restore" in out
    assert photo.read_bytes() == shrunk


def test_existing_original_is_not_overwritten(run, data: DataDir, big: Path):
    photo = data.add("a", "Drill.jpg", big)
    saved = data.originals / "a"
    saved.parent.mkdir(parents=True)
    saved.write_bytes(b"earlier copy")

    run("--yes")

    assert saved.read_bytes() == b"earlier copy"
    assert photo.read_bytes() != big.read_bytes()


def test_photo_without_attrs_file_still_shrinks(run, data: DataDir, big: Path):
    photo = data.add("a", "Drill.jpg", big, attrs=False)

    code, _ = run("--yes")

    assert code == 0
    assert len(photo.read_bytes()) < len(big.read_bytes())
    assert not photo.with_name("a.attrs").exists()


def test_missing_database(tmp_path: Path, capsys):
    with pytest.raises(SystemExit) as exit_info:
        optimize_photos.main(["--data", str(tmp_path), "--yes"])

    assert exit_info.value.code == 1
    assert "homebox.db not found" in capsys.readouterr().err


def test_write_atomic_keeps_mode(tmp_path: Path):
    target = tmp_path / "f"
    target.write_bytes(b"old")
    target.chmod(0o640)

    optimize_photos.write_atomic(target, b"new", like=target)

    assert target.read_bytes() == b"new"
    assert target.stat().st_mode & 0o777 == 0o640
    assert [p.name for p in tmp_path.iterdir()] == ["f"]  # no temp file left


def test_shrink_keeps_icc_and_drops_xmp(tmp_path: Path):
    path = tmp_path / "icc.jpg"
    Image.effect_noise((3000, 2000), 64).convert("RGB").save(
        path, quality=95, icc_profile=b"fake-icc", xmp=b"<x:xmpmeta/>")

    result = Image.open(io.BytesIO(optimize_photos.shrink(path.read_bytes(), 1000, 82, False)))

    assert result.info.get("icc_profile") == b"fake-icc"
    assert not result.info.get("xmp")
