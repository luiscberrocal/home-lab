"""import_photos.py against the fake Homebox (and a fake Gemini where it is used)."""

from __future__ import annotations

import hashlib
import io
import re
from pathlib import Path

import httpx
import pytest
from PIL import Image

import import_photos
from conftest import FakeGemini, FakeHomebox, make_photo

HASH = import_photos.HASH_FIELD


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def field(item: dict, name: str) -> str | None:
    return import_photos.field_value(item, name)


def count(out: str, label: str) -> int:
    """The number next to `label` in the last panel that shows it."""
    found = re.findall(rf"{re.escape(label)}\s+(\d+)", out)
    assert found, f"no {label!r} in:\n{out}"
    return int(found[-1])


# ---------------------------------------------------------------------------
# Creating items
# ---------------------------------------------------------------------------


def test_creates_one_item_per_photo_with_hash_and_photo(run, homebox: FakeHomebox, photos: Path):
    result = run(str(photos), "-l", "Garage", "--no-ai", "--yes")

    assert result.code == 0, result.out
    assert count(result.out, "Created") == 2
    items = sorted(homebox.items.values(), key=lambda i: i["name"])
    assert [i["name"] for i in items] == ["IMG 0001", "IMG 0002"]
    for item, photo in zip(items, sorted(photos.iterdir())):
        assert item["parent"]["id"] == "loc-garage"
        assert field(item, HASH) == sha(photo)
        assert field(item, import_photos.SOURCE_FIELD) == photo.name
        [attachment] = item["attachments"]
        assert attachment == {**attachment, "type": "photo", "primary": True, "title": f"{photo.stem}.jpg"}


def test_uses_ai_proposal_and_keeps_only_existing_tags(run, homebox: FakeHomebox, gemini: FakeGemini, photos: Path):
    gemini.proposal = import_photos.Proposal(
        name="  Cordless drill ", description="Yellow, 18 V", manufacturer="DeWalt",
        model_number="DCD771", quantity=0, tags=["tools", "Power tools", "TOOLS"],
    )

    result = run(str(photos / "IMG_0001.jpg"), "-l", "garage", "--yes")

    assert result.code == 0, result.out
    assert "ignored tags that don't exist in Homebox: Power tools" in result.out
    item = homebox.only()
    assert (item["name"], item["description"], item["manufacturer"], item["modelNumber"]) == (
        "Cordless drill", "Yellow, 18 V", "DeWalt", "DCD771")
    assert item["quantity"] == 1  # never below 1
    assert [t["name"] for t in item["tags"]] == ["Tools"]
    [(jpeg, location, tags)] = gemini.calls
    assert location == "Garage"
    assert tags == ["Electronics", "Garden", "Tools"]
    assert Image.open(io.BytesIO(jpeg)).format == "JPEG"


def test_gemini_gets_the_same_small_photo_that_is_uploaded(run, homebox, gemini, photos: Path):
    run(str(photos / "IMG_0001.jpg"), "-l", "Garage", "--yes", "--max-size", "800")

    [(jpeg, _, _)] = gemini.calls
    [uploaded] = homebox.uploads[homebox.only()["id"]]
    assert jpeg == uploaded
    assert max(Image.open(io.BytesIO(uploaded)).size) == 800


def test_model_comes_from_option_then_env(run, gemini: FakeGemini, photos: Path, monkeypatch):
    run(str(photos), "-l", "Garage", "--yes", "--dry-run")
    assert gemini.model == import_photos.DEFAULT_MODEL
    monkeypatch.setenv("GEMINI_MODEL", "gemini-from-env")
    run(str(photos), "-l", "Garage", "--yes", "--dry-run")
    assert gemini.model == "gemini-from-env"
    run(str(photos), "-l", "Garage", "--yes", "--dry-run", "--model", "gemini-option")
    assert gemini.model == "gemini-option"


def test_nested_location_by_full_path(run, homebox: FakeHomebox, photos: Path):
    result = run(str(photos / "IMG_0001.jpg"), "-l", "Basement/Shelf 2", "--no-ai", "--yes")

    assert result.code == 0, result.out
    assert homebox.only()["parent"]["id"] == "loc-basement-shelf"


def test_ambiguous_location_lists_the_candidates(run, homebox: FakeHomebox, photos: Path):
    result = run(str(photos), "-l", "shelf 2", "--no-ai", "--yes")

    assert result.code == 1
    assert "matches several locations" in result.out
    assert "Basement/Shelf 2" in result.out and "Garage/Shelf 2" in result.out
    assert homebox.items == {}


def test_unknown_location_is_never_created(run, homebox: FakeHomebox, photos: Path):
    result = run(str(photos), "-l", "Attic", "--no-ai", "--yes")

    assert result.code == 1
    assert "no location 'Attic'" in result.out and "Living Room" in result.out
    assert homebox.writes == []


def test_dry_run_writes_nothing(run, homebox: FakeHomebox, photos: Path):
    result = run(str(photos), "-l", "Garage", "--no-ai", "--dry-run")

    assert result.code == 0, result.out
    assert count(result.out, "Would create") == 2
    assert homebox.writes == []


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


def test_second_run_creates_nothing_even_with_other_resize_settings(run, homebox: FakeHomebox, photos: Path):
    run(str(photos), "-l", "Garage", "--no-ai", "--yes")
    writes = len(homebox.writes)

    result = run(str(photos), "-l", "Garage", "--no-ai", "--yes", "--max-size", "640", "--quality", "50")

    assert result.code == 0, result.out
    assert count(result.out, "Already imported") == 2
    assert "Nothing to import" in result.out
    assert len(homebox.items) == 2
    assert len(homebox.writes) == writes


def test_imported_photo_is_skipped_in_another_location_too(run, homebox: FakeHomebox, photos: Path):
    run(str(photos), "-l", "Garage", "--no-ai", "--yes")

    result = run(str(photos), "-l", "Living Room", "--no-ai", "--yes")

    assert count(result.out, "Already imported") == 2
    assert len(homebox.items) == 2


def test_same_file_twice_in_one_run_makes_one_item(run, homebox: FakeHomebox, photos: Path):
    (photos / "copy.jpg").write_bytes((photos / "IMG_0001.jpg").read_bytes())

    result = run(str(photos), "-l", "Garage", "--no-ai", "--yes")

    assert "same photo as IMG_0001.jpg" in result.out
    assert len(homebox.items) == 2


def test_archived_item_still_counts_as_imported(run, homebox: FakeHomebox, photos: Path):
    photo = photos / "IMG_0001.jpg"
    homebox.add("Old drill", fields={HASH: sha(photo)}, photo=True, archived=True)

    result = run(str(photo), "-l", "Garage", "--no-ai", "--yes")

    assert "already imported as Old drill" in result.out
    assert len(homebox.items) == 1


def test_hash_must_match_exactly_not_as_a_substring(run, homebox: FakeHomebox, photos: Path):
    photo = photos / "IMG_0001.jpg"
    homebox.add("Look-alike", fields={HASH: sha(photo) + "00"}, photo=True)
    homebox.add("Mentions it", fields={"Notes": f"see {sha(photo)}"}, photo=True)

    result = run(str(photo), "-l", "Garage", "--no-ai", "--yes")

    assert count(result.out, "Created") == 1
    assert len(homebox.items) == 3


def test_item_without_its_photo_gets_the_photo_not_a_twin(run, homebox: FakeHomebox, photos: Path):
    photo = photos / "IMG_0001.jpg"
    item = homebox.add("Drill", fields={HASH: sha(photo)})

    result = run(str(photo), "-l", "Garage", "--no-ai", "--yes")

    assert "exists without its photo: uploading it" in result.out
    assert len(homebox.items) == 1
    assert [a["type"] for a in item["attachments"]] == ["photo"]


def test_failed_upload_is_finished_by_the_next_run(run, homebox: FakeHomebox, photos: Path):
    photo = photos / "IMG_0001.jpg"
    homebox.fail = {"upload"}
    first = run(str(photo), "-l", "Garage", "--no-ai", "--yes")
    assert first.code == 1
    assert "run again to upload its photo" in first.out
    assert homebox.only()["attachments"] == []

    homebox.fail = set()
    second = run(str(photo), "-l", "Garage", "--no-ai", "--yes")

    assert second.code == 0, second.out
    assert count(second.out, "Photo added to earlier item") == 1
    assert len(homebox.only()["attachments"]) == 1


def test_item_is_deleted_when_its_hash_cannot_be_saved(run, homebox: FakeHomebox, photos: Path):
    homebox.fail = {"put"}

    result = run(str(photos / "IMG_0001.jpg"), "-l", "Garage", "--no-ai", "--yes")

    assert result.code == 1
    assert "could not save the photo hash" in result.out
    assert homebox.items == {}
    assert homebox.writes[-1][0] == "DELETE"


def test_names_the_item_when_the_rollback_fails_too(run, homebox: FakeHomebox, photos: Path):
    homebox.fail = {"put", "delete"}

    result = run(str(photos / "IMG_0001.jpg"), "-l", "Garage", "--no-ai", "--yes")

    item = homebox.only()
    assert result.code == 1
    assert f"(id {item['id']}) was created without its photo hash" in result.out


# ---------------------------------------------------------------------------
# Confirmation
# ---------------------------------------------------------------------------


def test_without_terminal_needs_yes(run, homebox: FakeHomebox, photos: Path):
    result = run(str(photos), "-l", "Garage", "--no-ai")

    assert result.code == 1
    assert "pass --yes" in result.out
    assert homebox.writes == []


def test_accept_and_skip(run, homebox: FakeHomebox, photos: Path):
    result = run(str(photos), "-l", "Garage", "--no-ai", answer="y\na\ns\n")

    assert result.code == 0, result.out
    assert count(result.out, "Created") == 1 and count(result.out, "Skipped") == 1
    assert homebox.only()["name"] == "IMG 0001"


def test_quit_stops_before_the_rest(run, homebox: FakeHomebox, photos: Path):
    result = run(str(photos), "-l", "Garage", "--no-ai", answer="y\nq\n")

    assert "you quit" in result.out
    assert homebox.items == {}


def test_edit_every_field_and_reject_unknown_tags(run, homebox: FakeHomebox, gemini: FakeGemini, photos: Path):
    gemini.proposal = import_photos.Proposal(name="Drill", manufacturer="Acme", model_number="X1")
    answers = [
        "y",                    # start the import
        "e",                    # edit
        "Hammer drill",         # name
        "Corded, 800 W",        # description
        "",                     # manufacturer: keep Acme
        "-",                    # model: clear
        "3",                    # quantity
        "tools, Bogus",         # tags: Bogus isn't a Homebox tag, asked again
        "tools, electronics",
        "a",                    # accept the edited proposal
    ]

    result = run(str(photos / "IMG_0001.jpg"), "-l", "Garage", answer="\n".join(answers) + "\n")

    assert result.code == 0, result.out
    assert "Not Homebox tags: Bogus" in result.out
    item = homebox.only()
    assert (item["name"], item["description"], item["manufacturer"], item["modelNumber"], item["quantity"]) == (
        "Hammer drill", "Corded, 800 W", "Acme", "", 3)
    assert sorted(t["name"] for t in item["tags"]) == ["Electronics", "Tools"]


# ---------------------------------------------------------------------------
# Settings and errors
# ---------------------------------------------------------------------------


def test_logs_in_with_username_and_password(run, homebox: FakeHomebox, photos: Path, monkeypatch):
    monkeypatch.delenv("HOMEBOX_API_KEY")
    monkeypatch.setenv("HOMEBOX_USERNAME", "me@example.com")
    monkeypatch.setenv("HOMEBOX_PASSWORD", "secret")

    result = run(str(photos), "-l", "Garage", "--no-ai", "--yes")

    assert result.code == 0, result.out
    assert len(homebox.items) == 2


def test_wrong_password_is_one_line(run, photos: Path, monkeypatch):
    monkeypatch.delenv("HOMEBOX_API_KEY")
    monkeypatch.setenv("HOMEBOX_USERNAME", "me@example.com")
    monkeypatch.setenv("HOMEBOX_PASSWORD", "wrong")

    result = run(str(photos), "-l", "Garage", "--no-ai", "--yes")

    assert result.code == 1
    assert "Homebox could not log in: HTTP 401" in result.out


def test_no_credentials(run, photos: Path, monkeypatch):
    monkeypatch.delenv("HOMEBOX_API_KEY")

    result = run(str(photos), "-l", "Garage", "--no-ai", "--yes")

    assert result.code == 1
    assert "set HOMEBOX_API_KEY" in result.out


def test_unreachable_homebox(run, homebox: FakeHomebox, photos: Path, monkeypatch):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    monkeypatch.setattr(homebox, "handle", refuse)

    result = run(str(photos), "-l", "Garage", "--no-ai", "--yes")

    assert result.code == 1
    assert "can't reach Homebox at http://homebox.test (HOMEBOX_URL): Connection refused" in result.out


def test_missing_gemini_key(run, photos: Path):
    result = run(str(photos), "-l", "Garage", "--yes")

    assert result.code == 1
    assert "set GEMINI_API_KEY" in result.out


def test_gemini_quota_stops_cleanly(run, homebox: FakeHomebox, gemini: FakeGemini, photos: Path):
    gemini.error = import_photos.QuotaError("RESOURCE_EXHAUSTED")

    result = run(str(photos), "-l", "Garage", "--yes")

    assert result.code == 0
    assert "Gemini quota used up" in result.out and "run again later" in result.out
    assert len(gemini.calls) == 1
    assert homebox.items == {}


def test_settings_come_from_env_file_and_env_wins(tmp_path: Path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text('# comment\n\nHOMEBOX_IMPORT_QUALITY="70"\nGEMINI_MODEL=from-file\nBROKEN LINE\n')
    monkeypatch.setattr(import_photos, "ENV_FILE", env)
    monkeypatch.setenv("GEMINI_MODEL", "from-env")

    assert import_photos.setting("HOMEBOX_IMPORT_QUALITY") == "70"
    assert import_photos.setting("GEMINI_MODEL") == "from-env"
    assert import_photos.setting("NOT_SET", "default") == "default"


def test_bad_photo_is_reported_and_the_rest_imported(run, homebox: FakeHomebox, photos: Path):
    (photos / "broken.jpg").write_bytes(b"not a picture")

    result = run(str(photos), "-l", "Garage", "--no-ai", "--yes")

    assert result.code == 1
    assert "can't read broken.jpg" in result.out
    assert len(homebox.items) == 2


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def test_shrink_turns_upright_drops_exif_and_never_enlarges(tmp_path: Path):
    sideways = make_photo(tmp_path / "a.jpg", size=(4000, 3000), orientation=6)
    rgba = tmp_path / "b.png"
    Image.new("RGBA", (300, 200), (0, 255, 0, 128)).save(rgba)

    small = Image.open(io.BytesIO(import_photos.shrink(sideways.read_bytes(), 1600, 82)))
    tiny = Image.open(io.BytesIO(import_photos.shrink(rgba.read_bytes(), 1600, 82)))

    assert small.size == (1200, 1600)  # rotated, then fitted
    assert not small.info.get("exif")
    assert (tiny.format, tiny.mode, tiny.size) == ("JPEG", "RGB", (300, 200))


def test_shrink_reads_heic(tmp_path: Path):
    from pillow_heif import register_heif_opener

    register_heif_opener()
    heic = make_photo(tmp_path / "IMG.HEIC", size=(1000, 800), fmt="HEIF")

    assert Image.open(io.BytesIO(import_photos.shrink(heic.read_bytes(), 500, 82))).size == (500, 400)


def test_collect_photos_keeps_photos_in_name_order(tmp_path: Path, capsys):
    for name in ("b.JPG", "a.heic", "c.png", ".hidden.jpg", "notes.txt"):
        (tmp_path / name).write_bytes(b"x")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "d.jpg").write_bytes(b"x")

    found = import_photos.collect_photos((tmp_path, tmp_path / "notes.txt"))

    assert [p.label for p in found] == ["a.heic", "b.JPG", "c.png"]
    assert "notes.txt: not a photo, folder or zip" in capsys.readouterr().out


@pytest.mark.parametrize(("wanted", "expected"), [
    ("Garage", "Garage"),
    ("living room", "Living Room"),
    ("/Garage/Shelf 2/", "Garage/Shelf 2"),
    ("GARAGE/shelf 2", "Garage/Shelf 2"),
])
def test_resolve_location(wanted: str, expected: str):
    locations = {"Garage": "1", "Garage/Shelf 2": "2", "Basement/Shelf 2": "3", "Living Room": "4"}

    assert import_photos.resolve_location(locations, wanted)[0] == expected


def test_update_body_keeps_what_the_item_has(homebox: FakeHomebox):
    item = homebox.add("Drill", fields={"Color": "red"})
    item["tags"] = [{"id": "tag-tools", "name": "Tools"}]

    body = import_photos.update_body(item)

    assert body["parentId"] == "loc-garage"
    assert body["entityTypeId"] == "type-item"
    assert body["tagIds"] == ["tag-tools"]
    assert [(f["name"], f["textValue"]) for f in body["fields"]] == [("Color", "red")]
    assert "attachments" not in body and "parent" not in body
