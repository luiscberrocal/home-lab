"""Zip sources, the start-of-import plan and question, and the wizard."""

from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path

import click
import pytest

import import_photos
from conftest import FakeHomebox, make_photo
from test_import_photos import count

HASH = import_photos.HASH_FIELD


@pytest.fixture
def archive(tmp_path: Path) -> Path:
    """A phone-style export: photos in subfolders, plus junk that must be ignored."""
    src = tmp_path / "src"
    a = make_photo(src / "a.jpg")
    b = make_photo(src / "b.png", color=(1, 2, 3), fmt="PNG")
    path = tmp_path / "export.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.write(a, "2024/Garage/IMG_0001.jpg")
        zf.write(b, "IMG_0002.png")
        zf.write(a, "__MACOSX/2024/._IMG_0001.jpg")
        zf.write(a, "2024/.hidden.jpg")
        zf.writestr("2024/notes.txt", "not a photo")
        zf.writestr("empty-folder/", "")
    return path


def sha_of(path: Path, member: str) -> str:
    with zipfile.ZipFile(path) as zf:
        return hashlib.sha256(zf.read(member)).hexdigest()


# ---------------------------------------------------------------------------
# Zip files
# ---------------------------------------------------------------------------


def test_zip_photos_in_every_folder_without_junk(archive: Path):
    photos = import_photos.collect_photos((archive,))

    assert [p.member for p in photos] == ["2024/Garage/IMG_0001.jpg", "IMG_0002.png"]
    assert [p.label for p in photos] == ["export.zip:2024/Garage/IMG_0001.jpg", "export.zip:IMG_0002.png"]
    assert [p.stem for p in photos] == ["IMG_0001", "IMG_0002"]


def test_imports_from_zip(run, homebox: FakeHomebox, archive: Path):
    result = run(str(archive), "-l", "Garage", "--no-ai", "--yes")

    assert result.code == 0, result.out
    assert count(result.out, "Created") == 2
    item = next(i for i in homebox.items.values() if i["name"] == "IMG 0001")
    assert import_photos.field_value(item, HASH) == sha_of(archive, "2024/Garage/IMG_0001.jpg")
    assert import_photos.field_value(item, import_photos.SOURCE_FIELD) == "export.zip:2024/Garage/IMG_0001.jpg"
    assert item["attachments"][0]["title"] == "IMG_0001.jpg"
    assert not (archive.parent / "2024").exists()  # nothing extracted


def test_zip_rerun_and_same_photos_from_a_folder_are_skipped(run, homebox: FakeHomebox, archive: Path, tmp_path):
    run(str(archive), "-l", "Garage", "--no-ai", "--yes")
    folder = tmp_path / "unzipped"
    with zipfile.ZipFile(archive) as zf:
        zf.extract("IMG_0002.png", folder)

    again = run(str(archive), "-l", "Garage", "--no-ai", "--yes")
    from_folder = run(str(folder), "-l", "Garage", "--no-ai", "--yes")

    assert count(again.out, "Already imported") == 2
    assert count(from_folder.out, "Already imported") == 1
    assert len(homebox.items) == 2


def test_zip_and_folder_together(run, homebox: FakeHomebox, archive: Path, photos: Path):
    result = run(str(archive), str(photos), "-l", "Garage", "--no-ai", "--yes")

    # The zip's IMG_0001.jpg has the same bytes as the folder's: imported once.
    assert count(result.out, "Duplicates in source") == 1
    assert count(result.out, "Created") == 3
    assert len(homebox.items) == 3


def test_not_a_zip(run, homebox: FakeHomebox, tmp_path: Path):
    fake = tmp_path / "photos.zip"
    fake.write_bytes(b"PK? no")

    result = run(str(fake), "-l", "Garage", "--no-ai", "--yes")

    assert result.code == 1
    assert "is not a valid zip file" in result.out
    assert homebox.writes == []


def test_oversized_zip_entry_is_skipped(run, homebox: FakeHomebox, archive: Path, monkeypatch):
    with zipfile.ZipFile(archive) as zf:
        sizes = {i.filename: i.file_size for i in zf.infolist()}
    assert sizes["IMG_0002.png"] < sizes["2024/Garage/IMG_0001.jpg"]
    monkeypatch.setattr(import_photos, "ZIP_MEMBER_MAX", sizes["IMG_0002.png"])

    result = run(str(archive), "-l", "Garage", "--no-ai", "--yes")

    assert "skipped 2024/Garage/IMG_0001.jpg in export.zip" in result.out
    assert [i["name"] for i in homebox.items.values()] == ["IMG 0002"]


def test_corrupt_zip_entry_fails_alone(run, homebox: FakeHomebox, tmp_path: Path):
    path = tmp_path / "bad.zip"
    good = make_photo(tmp_path / "good.jpg")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("broken.jpg", b"A" * 4000)
        zf.write(good, "good.jpg")
    data = bytearray(path.read_bytes())
    data[data.index(b"A" * 100) + 50] = ord("B")  # CRC no longer matches
    path.write_bytes(bytes(data))

    result = run(str(path), "-l", "Garage", "--no-ai", "--yes")

    assert result.code == 1
    assert "can't read bad.zip:broken.jpg" in result.out
    assert count(result.out, "Failed") == 1
    assert [i["name"] for i in homebox.items.values()] == ["good"]


def test_open_photo_from_zip_writes_a_temp_copy(run, homebox, archive: Path, monkeypatch):
    opened: list[Path] = []
    monkeypatch.setattr(click, "launch", lambda path: opened.append(Path(path)) or 0)

    run(str(archive), "-l", "Garage", "--no-ai", answer="y\no\ns\ns\n")

    [path] = opened
    assert path.name.endswith("IMG_0001.jpg")
    assert not path.exists()  # the temp folder is removed at the end


# ---------------------------------------------------------------------------
# Plan and "Start import?"
# ---------------------------------------------------------------------------


def test_plan_counts_new_imported_resume_and_duplicates(run, homebox: FakeHomebox, photos: Path, tmp_path):
    first, second = sorted(photos.iterdir())
    homebox.add("Done", fields={HASH: hashlib.sha256(first.read_bytes()).hexdigest()}, photo=True)
    homebox.add("Half", fields={HASH: hashlib.sha256(second.read_bytes()).hexdigest()})
    (photos / "zz-copy.jpg").write_bytes(first.read_bytes())
    make_photo(photos / "new.jpg", color=(9, 9, 9))

    result = run(str(photos), "-l", "Garage", "--no-ai", "--dry-run")

    assert count(result.out, "Photos found") == 4
    assert count(result.out, "New") == 1
    assert count(result.out, "Missing their photo") == 1
    assert count(result.out, "Imported before") == 1
    assert count(result.out, "Duplicates in source") == 1
    assert "already imported as Done" in result.out
    assert "off (--no-ai)" in result.out


def test_answer_no_to_start_writes_nothing(run, homebox: FakeHomebox, photos: Path):
    result = run(str(photos), "-l", "Garage", "--no-ai", answer="n\n")

    assert result.code == 0
    assert "Start import of 2 photo(s)?" in result.out
    assert "cancelled, nothing was written" in result.out
    assert homebox.writes == []


def test_nothing_to_do_skips_the_question_and_gemini(run, homebox: FakeHomebox, photos: Path):
    run(str(photos), "-l", "Garage", "--no-ai", "--yes")

    # A terminal but no answers, and no GEMINI_API_KEY: neither may be needed.
    result = run(str(photos), "-l", "Garage", answer="")

    assert result.code == 0, result.out
    assert "Nothing to import" in result.out
    assert "Start import" not in result.out


# ---------------------------------------------------------------------------
# Wizard
# ---------------------------------------------------------------------------


def test_wizard_asks_for_source_and_location(run, homebox: FakeHomebox, photos: Path):
    # Locations are listed by name: 1 Basement, 2 Basement/Shelf 2, 3 Garage, ...
    answers = ["/no/such/folder", str(photos), "Attic", "3", "y", "a", "a"]

    result = run("--no-ai", answer="\n".join(answers) + "\n")

    assert result.code == 0, result.out
    assert "/no/such/folder is not a folder, zip or photo" in result.out
    assert "no location 'Attic' in Homebox" in result.out
    assert "Homebox locations" in result.out
    assert {i["parent"]["id"] for i in homebox.items.values()} == {"loc-garage"}
    assert len(homebox.items) == 2


def test_wizard_location_by_name_and_zip_source(run, homebox: FakeHomebox, archive: Path):
    answers = [f"'{archive}'", "garage/shelf 2", "y", "a", "a"]

    result = run("--no-ai", answer="\n".join(answers) + "\n")

    assert result.code == 0, result.out
    assert {i["parent"]["id"] for i in homebox.items.values()} == {"loc-garage-shelf"}


def test_wizard_only_asks_what_is_missing(run, homebox: FakeHomebox, photos: Path):
    result = run(str(photos), "--no-ai", answer="5\ny\na\na\n")  # 5 = Living Room

    assert result.code == 0, result.out
    assert "Photos (folder" not in result.out
    assert {i["parent"]["id"] for i in homebox.items.values()} == {"loc-living"}


def test_wizard_needs_a_terminal(run, homebox: FakeHomebox, photos: Path):
    result = run(str(photos), "--no-ai", "--yes")

    assert result.code == 1
    assert "give PHOTOS and --location" in result.out
    assert homebox.writes == []


@pytest.mark.parametrize(("typed", "expected"), [
    ("/tmp/My Photos", "/tmp/My Photos"),
    ("'/tmp/My Photos'", "/tmp/My Photos"),
    ('"/tmp/My Photos.zip" ', "/tmp/My Photos.zip"),
    (r"/tmp/My\ Photos", "/tmp/My Photos"),
    ("~/pics", str(Path.home() / "pics")),
])
def test_parse_path_handles_dragged_paths(typed: str, expected: str):
    assert str(import_photos.parse_path(typed)) == expected
