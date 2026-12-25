#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "click>=8.1",
#     "google-genai>=1.0",
#     "httpx>=0.27",
#     "pillow>=11.1",
#     "pillow-heif>=0.21",
#     "pydantic>=2.7",
#     "rich>=13.7",
# ]
# ///
"""Create one Homebox item per photo, in a location you name.

Photos (JPEG, PNG, WebP or HEIC) come from folders, single files or .zip
files. A folder is read without its subfolders; a zip is read whole, every
subfolder included, straight from the archive (nothing is extracted). With
no PHOTOS or no --location, the script asks for them.

It first checks every photo against Homebox and shows what it will do, then
asks "Start import?". For each new photo it then:

1. makes a smaller JPEG (--max-size, --quality), upright, with no EXIF, so
   no GPS position leaves the machine;
2. asks a vision model what is in it: name, description, manufacturer,
   model, quantity, and tags picked only from the tags that already exist in
   Homebox. The model is Google Gemini (--provider gemini, the default) or
   one that runs on your own Ollama server (--provider ollama, see
   ../ollama), so no photo leaves the network and there is no quota;
3. shows the proposal and asks to accept, edit or skip it;
4. creates the item in the location and attaches the small JPEG as its
   primary photo.

Idempotency: each item it creates gets a custom field "Photo SHA-256" with
the hash of the original photo, so a re-run (with any --max-size, and
whether the photo now comes from a folder or a zip) skips the photos already
imported, archived items included. If a run stopped after the item was
created but before the photo was uploaded, the next run uploads the photo to
that item instead of creating a second one.

Settings come from the environment or this folder's .env (the environment
wins): HOMEBOX_URL, HOMEBOX_API_KEY (or HOMEBOX_USERNAME and
HOMEBOX_PASSWORD), HOMEBOX_IMPORT_PROVIDER, GEMINI_API_KEY, GEMINI_MODEL,
OLLAMA_URL, OLLAMA_MODEL, HOMEBOX_IMPORT_MAX_SIZE and HOMEBOX_IMPORT_QUALITY.
Run it with `just import-photos`.
"""

from __future__ import annotations

import base64
import hashlib
import io
import os
import shlex
import sys
import tempfile
import time
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import click
import httpx
from PIL import Image, ImageOps
from pydantic import BaseModel, Field, ValidationError
from rich import box
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Confirm, IntPrompt, Prompt
from rich.table import Table
from rich.theme import Theme

COMPONENT_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = COMPONENT_DIR / ".env"
PHOTO_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}
HASH_FIELD = "Photo SHA-256"
SOURCE_FIELD = "Source photo"
DEFAULT_MODEL = "gemini-3.5-flash"  # Google retires models: on a 404 the error lists the current ones
GEMINI_TIMEOUT_MS = 120_000
PROVIDERS = ("gemini", "ollama")
DEFAULT_OLLAMA_URL = "http://localhost:11434"
DEFAULT_OLLAMA_MODEL = "qwen3-vl:8b-instruct"  # 6 GB; qwen3-vl:4b-instruct is faster on a CPU
OLLAMA_TIMEOUT_S = 600  # a CPU-only host can take minutes per photo, more for the first (model load)
DESCRIPTION_MAX = 1000
ZIP_MEMBER_MAX = 200_000_000  # bytes; a bigger "photo" in a zip is skipped

# One palette for everything the script prints, so panels, prompts and
# messages look alike.
THEME = Theme({
    "accent": "bold cyan",
    "border": "cyan",
    "label": "bold",
    "muted": "dim",
    "ok": "green",
    "warn": "yellow",
    "err": "bold red",
    "prompt.choices": "bold cyan",
    "prompt.default": "dim cyan",
    "rule.line": "cyan",
})

console = Console(highlight=False, soft_wrap=True, theme=THEME)


def say(kind: str, message: str) -> None:
    """One status line: ✓ ok, ↷ skipped, ! warning, ✗ error, • info."""
    icon, style = {
        "ok": ("✓", "ok"), "skip": ("↷", "muted"), "warn": ("!", "warn"),
        "err": ("✗", "err"), "info": ("•", "accent"),
    }[kind]
    console.print(f"[{style}]{icon}[/{style}] {message}")


def panel(body: Any, title: str) -> Panel:
    return Panel(body, title=f"[accent]{title}[/accent]", title_align="left",
                 border_style="border", box=box.ROUNDED, padding=(0, 1))


def grid() -> Table:
    table = Table.grid(padding=(0, 2))
    table.add_column(style="label", no_wrap=True)
    table.add_column()
    return table


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------


def load_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines of a .env file; comments, blanks and quotes handled."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def setting(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name) or load_env_file(ENV_FILE).get(name)
    return value or default


# --------------------------------------------------------------------------
# Homebox API
# --------------------------------------------------------------------------


class Homebox:
    """The few Homebox 0.27 endpoints this script needs (items are "entities")."""

    def __init__(self, url: str, api_key: str | None, username: str | None, password: str | None):
        self.http = httpx.Client(base_url=url.rstrip("/") + "/api/v1", timeout=60)
        if api_key:
            token = api_key if api_key.startswith("Bearer ") else f"Bearer {api_key}"
        elif username and password:
            response = self.http.post("/users/login", json={"username": username, "password": password})
            self.check(response, "log in")
            token = response.json()["token"]
        else:
            raise click.ClickException(
                "set HOMEBOX_API_KEY (or HOMEBOX_USERNAME and HOMEBOX_PASSWORD) in .env"
            )
        self.http.headers["Authorization"] = token

    @staticmethod
    def check(response: httpx.Response, what: str) -> None:
        if response.is_success:
            return
        detail = response.text.strip()[:300]
        raise click.ClickException(f"Homebox could not {what}: HTTP {response.status_code} {detail}")

    def get(self, path: str, what: str, **params: Any) -> Any:
        response = self.http.get(path, params=params)
        self.check(response, what)
        return response.json()

    def locations(self) -> dict[str, str]:
        """Location path ("Garage/Shelf 2") -> id, for every location."""
        paths: dict[str, str] = {}

        def walk(nodes: list[dict], prefix: str) -> None:
            for node in nodes:
                if node.get("type") != "location":
                    continue
                path = f"{prefix}{node['name']}"
                paths[path] = node["id"]
                walk(node.get("children") or [], path + "/")

        walk(self.get("/entities/tree", "list the locations"), "")
        return paths

    def tags(self) -> dict[str, str]:
        """Tag name -> id."""
        return {tag["name"]: tag["id"] for tag in self.get("/tags", "list the tags")}

    def find_by_hash(self, sha: str) -> dict | None:
        """The item whose "Photo SHA-256" field is exactly sha, archived ones included."""
        result = self.get(
            "/entities", "search the items", q=sha, includeArchived="true", pageSize=50
        )
        for summary in result.get("items") or []:
            item = self.get(f"/entities/{summary['id']}", "read an item")
            if field_value(item, HASH_FIELD) == sha:
                return item
        return None

    def create_item(self, proposal: Proposal, location_id: str, tag_ids: list[str],
                    sha: str, source: str) -> dict:
        body = {
            "name": proposal.name,
            "description": proposal.description,
            "parentId": location_id,
            "manufacturer": proposal.manufacturer,
            "modelNumber": proposal.model_number,
            "quantity": proposal.quantity,
            "tagIds": tag_ids,
        }
        response = self.http.post("/entities", json=body)
        self.check(response, "create the item")
        item = response.json()
        # The create endpoint ignores custom fields, so the hash goes in with an
        # update. Without it a re-run would create the item again, so undo the
        # create if the update fails.
        update = update_body(item)
        update["fields"] = [
            {"name": HASH_FIELD, "type": "text", "textValue": sha},
            {"name": SOURCE_FIELD, "type": "text", "textValue": source},
        ]
        try:
            response = self.http.put(f"/entities/{item['id']}", json=update)
            self.check(response, "save the photo hash on the item")
        except BaseException:  # Ctrl-C too: an item without its hash would be duplicated
            try:
                self.http.delete(f"/entities/{item['id']}").raise_for_status()
            except Exception:  # noqa: BLE001
                raise click.ClickException(
                    f"item {item['name']!r} (id {item['id']}) was created without its photo hash "
                    "and could not be removed: delete it in Homebox, or a re-run will duplicate it"
                ) from None
            raise
        return response.json()

    def upload_photo(self, item_id: str, content: bytes, name: str) -> None:
        response = self.http.post(
            f"/entities/{item_id}/attachments",
            files={"file": (name, content, "image/jpeg")},
            data={"type": "photo", "primary": "true", "name": name},
        )
        self.check(response, "upload the photo")


def field_value(item: dict, name: str) -> str | None:
    for item_field in item.get("fields") or []:
        if item_field.get("name") == name:
            return item_field.get("textValue")
    return None


def has_photo(item: dict) -> bool:
    return any(a.get("type") == "photo" for a in item.get("attachments") or [])


def update_body(item: dict) -> dict:
    """A full PUT body that keeps everything the item has."""
    keys = (
        "name", "description", "manufacturer", "modelNumber", "serialNumber", "quantity",
        "notes", "insured", "archived", "assetId", "lifetimeWarranty", "warrantyDetails",
        "purchaseFrom", "purchasePrice", "soldTo", "soldPrice", "soldNotes",
        "syncChildEntityLocations",
    )
    body = {key: item[key] for key in keys if key in item}
    body["id"] = item["id"]
    body["parentId"] = (item.get("parent") or {}).get("id")
    body["entityTypeId"] = (item.get("entityType") or {}).get("id")
    body["tagIds"] = [tag["id"] for tag in item.get("tags") or []]
    body["fields"] = [
        {key: f[key] for key in ("id", "name", "type", "textValue", "numberValue", "booleanValue") if key in f}
        for f in item.get("fields") or []
    ]
    return body


def resolve_location(locations: dict[str, str], wanted: str) -> tuple[str, str]:
    """(path, id) of the location named by its full path or a unique name."""
    wanted_key = wanted.strip().strip("/").casefold()
    exact = [path for path in locations if path.casefold() == wanted_key]
    if not exact:
        exact = [path for path in locations if path.rsplit("/", 1)[-1].casefold() == wanted_key]
    if len(exact) == 1:
        return exact[0], locations[exact[0]]
    listing = "\n  ".join(sorted(locations)) or "(none)"
    if exact:
        raise click.ClickException(
            f"{wanted!r} matches several locations, give the full path:\n  " + "\n  ".join(sorted(exact))
        )
    raise click.ClickException(f"no location {wanted!r} in Homebox. Locations:\n  {listing}")


# --------------------------------------------------------------------------
# Photos
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Photo:
    """A photo file, or a photo inside a zip (then `member` is its name there)."""

    path: Path
    member: str | None = None

    @property
    def file_name(self) -> str:
        return PurePosixPath(self.member).name if self.member else self.path.name

    @property
    def stem(self) -> str:
        return PurePosixPath(self.file_name).stem

    @property
    def label(self) -> str:
        """Shown on screen and stored in the item's "Source photo" field."""
        return f"{self.path.name}:{self.member}" if self.member else self.path.name

    def read(self) -> bytes:
        if self.member is None:
            return self.path.read_bytes()
        with zipfile.ZipFile(self.path) as archive:
            return archive.read(self.member)

    def local_file(self, folder: Path) -> Path:
        """A file that a photo viewer can open."""
        if self.member is None:
            return self.path
        target = folder / f"{abs(hash(self.label))}-{self.file_name}"
        if not target.exists():
            target.write_bytes(self.read())
        return target


def is_photo_name(name: str) -> bool:
    return PurePosixPath(name).suffix.lower() in PHOTO_SUFFIXES


def zip_photos(path: Path) -> list[Photo]:
    """Every photo in the zip, in any folder, minus macOS junk and hidden files."""
    try:
        archive = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        raise click.ClickException(f"{path} is not a valid zip file") from None
    photos = []
    with archive:
        for info in archive.infolist():
            parts = PurePosixPath(info.filename).parts
            if info.is_dir() or not is_photo_name(info.filename):
                continue
            if any(part.startswith(".") or part == "__MACOSX" for part in parts):
                continue
            if info.file_size > ZIP_MEMBER_MAX:
                say("warn", f"skipped {escape(info.filename)} in {escape(path.name)}: "
                            f"{info.file_size / 1e6:.0f} MB is too big for a photo")
                continue
            photos.append(Photo(path, info.filename))
    return sorted(photos, key=lambda p: p.member.casefold())


def collect_photos(paths: tuple[Path, ...]) -> list[Photo]:
    """The photos in PHOTOS: folders (without subfolders), files and zips."""
    photos: list[Photo] = []
    for path in paths:
        if path.is_dir():
            photos.extend(sorted(
                (Photo(p) for p in path.iterdir()
                 if p.is_file() and is_photo_name(p.name) and not p.name.startswith(".")),
                key=lambda p: p.path.name,
            ))
        elif path.suffix.lower() == ".zip":
            photos.extend(zip_photos(path))
        elif is_photo_name(path.name):
            photos.append(Photo(path))
        else:
            say("skip", f"skipped {escape(str(path))}: not a photo, folder or zip")
    return photos


def shrink(content: bytes, max_size: int, quality: int) -> bytes:
    """An upright JPEG no larger than max_size on its longer side, without EXIF."""
    with Image.open(io.BytesIO(content)) as image:
        image = ImageOps.exif_transpose(image)
        if image.mode != "RGB":
            image = image.convert("RGB")
        image.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        image.save(out, "JPEG", quality=quality, optimize=True, progressive=True)
        return out.getvalue()


# --------------------------------------------------------------------------
# Plan: what each photo needs, before anything is written
# --------------------------------------------------------------------------

NEW, RESUME, DONE, DUPLICATE, UNREADABLE = "new", "resume", "done", "duplicate", "unreadable"


@dataclass
class Step:
    photo: Photo
    status: str
    sha: str = ""
    item: dict | None = None  # the existing item, for DONE and RESUME
    note: str = ""


def plan(photos: list[Photo], homebox: Homebox) -> list[Step]:
    steps: list[Step] = []
    seen: dict[str, Photo] = {}
    with console.status(f"[accent]Checking {len(photos)} photo(s) against Homebox...[/accent]"):
        for photo in photos:
            try:
                sha = hashlib.sha256(photo.read()).hexdigest()
            except Exception as exc:  # noqa: BLE001 - unreadable (encrypted zip entry...), keep going
                steps.append(Step(photo, UNREADABLE, note=str(exc)))
                continue
            if sha in seen:
                steps.append(Step(photo, DUPLICATE, sha, note=f"same photo as {seen[sha].label}"))
                continue
            seen[sha] = photo
            item = homebox.find_by_hash(sha)
            if item is None:
                steps.append(Step(photo, NEW, sha))
            elif has_photo(item):
                steps.append(Step(photo, DONE, sha, item, f"already imported as {item['name']}"))
            else:
                steps.append(Step(photo, RESUME, sha, item, f"{item['name']} exists without its photo"))
    return steps


def show_plan(steps: list[Step], sources: tuple[Path, ...], location: str, settings: dict[str, str]) -> None:
    for step in steps:
        if step.status in (DONE, DUPLICATE):
            say("skip", f"{escape(step.photo.label)} [muted]- {escape(step.note)}[/muted]")
        elif step.status == UNREADABLE:
            say("err", f"can't read {escape(step.photo.label)}: {escape(step.note)}")
    counts = Counter(step.status for step in steps)
    table = grid()
    table.add_row("Source", escape(", ".join(str(s) for s in sources)))
    table.add_row("Location", f"[accent]{escape(location)}[/accent]")
    table.add_row("Photos found", str(len(steps)))
    table.add_row("New", f"[ok]{counts[NEW]}[/ok]")
    if counts[RESUME]:
        table.add_row("Missing their photo", f"[warn]{counts[RESUME]}[/warn] [muted](photo will be uploaded)[/muted]")
    table.add_row("Imported before", f"[muted]{counts[DONE]}[/muted]")
    if counts[DUPLICATE]:
        table.add_row("Duplicates in source", f"[muted]{counts[DUPLICATE]}[/muted]")
    if counts[UNREADABLE]:
        table.add_row("Unreadable", f"[err]{counts[UNREADABLE]}[/err]")
    for label, value in settings.items():
        table.add_row(label, escape(value))
    console.print(panel(table, "Import plan"))


# --------------------------------------------------------------------------
# Recognition (Gemini or Ollama)
# --------------------------------------------------------------------------


def recognition_prompt(location: str, tag_names: list[str]) -> str:
    return (
        "You are cataloguing a home inventory. Identify the main object in this photo "
        f"(it is stored in: {location}). Reply in English. Use a manufacturer or model number "
        "only if you can read it or are certain; never guess. "
        f"For tags, choose zero or more from exactly this list and nothing else: {tag_names}."
    )


class Proposal(BaseModel):
    name: str = Field(description="Short item name, as a person would label it, e.g. 'Cordless drill'")
    description: str = Field(default="", description="One or two sentences: what it is, color, size, condition")
    manufacturer: str = Field(default="", description="Brand, only if visible or certain; else empty")
    model_number: str = Field(default="", description="Model number, only if visible; else empty")
    quantity: int = Field(default=1, description="How many identical objects are in the photo")
    tags: list[str] = Field(default_factory=list, description="Names from the allowed tag list only")


class QuotaError(Exception):
    pass


class Recognizer:
    """Google Gemini, through the google-genai SDK."""

    brand = "Gemini"

    def __init__(self, api_key: str, model: str):
        from google import genai  # imported here so --no-ai needs no key
        from google.genai import types

        self.client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS))
        self.model = model

    def available_models(self) -> list[str]:
        """Flash models this key can call, best effort (for the error message)."""
        try:
            return sorted(
                m.name.removeprefix("models/") for m in self.client.models.list()
                if "flash" in (m.name or "") and "generateContent" in (m.supported_actions or [])
                and "image" not in m.name
            )
        except Exception:  # noqa: BLE001
            return []

    def identify(self, jpeg: bytes, location: str, tag_names: list[str]) -> Proposal:
        from google.genai import errors, types

        prompt = recognition_prompt(location, tag_names)
        config = types.GenerateContentConfig(
            response_mime_type="application/json", response_schema=Proposal, temperature=0.2
        )
        contents = [types.Part.from_bytes(data=jpeg, mime_type="image/jpeg"), prompt]
        for attempt in range(4):
            try:
                response = self.client.models.generate_content(
                    model=self.model, contents=contents, config=config
                )
                break
            except errors.APIError as exc:
                if exc.code in (429, 500, 503, 504) and attempt < 3:
                    wait = 20 * (attempt + 1)
                    say("warn", f"Gemini returned {exc.code}, retrying in {wait}s...")
                    time.sleep(wait)
                    continue
                if exc.code == 429:
                    raise QuotaError(str(exc)) from exc
                if exc.code == 404:
                    models = ", ".join(self.available_models()) or "see https://aistudio.google.com/docs/models"
                    raise click.ClickException(
                        f"Gemini has no model {self.model!r} for this key. Set GEMINI_MODEL "
                        f"(or --model) to one of: {models}") from exc
                raise click.ClickException(f"Gemini error {exc.code}: {exc.message}") from exc
            except httpx.TimeoutException as exc:
                if attempt < 3:
                    say("warn", "Gemini did not answer in time, retrying...")
                    continue
                raise click.ClickException("Gemini did not answer; try again later") from exc
        if isinstance(response.parsed, Proposal):
            return response.parsed
        return Proposal.model_validate_json(response.text or "{}")


class OllamaRecognizer:
    """A vision model on an Ollama server (see ../ollama), through its REST API."""

    brand = "Ollama"

    def __init__(self, url: str, model: str):
        self.url = url.rstrip("/")
        self.model = model
        self.http = httpx.Client(base_url=self.url, timeout=httpx.Timeout(OLLAMA_TIMEOUT_S, connect=10))

    @staticmethod
    def same_model(a: str, b: str) -> bool:
        """Ollama names a model with no tag "name:latest"."""
        def full(name: str) -> str:
            return name if ":" in name else f"{name}:latest"
        return full(a) == full(b)

    def pull_hint(self) -> str:
        return f"pull it on the Ollama host: `just pull {self.model}` in the ollama folder"

    def check(self) -> None:
        """Fail before the import starts if the server is down or lacks the model."""
        try:
            response = self.http.get("/api/tags")
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise click.ClickException(
                f"can't reach Ollama at {self.url} (OLLAMA_URL): {exc}. "
                "Start it with `just up` in the ollama folder, or use --provider gemini") from None
        pulled = [m.get("name", "") for m in response.json().get("models", [])]
        if not any(self.same_model(name, self.model) for name in pulled):
            raise click.ClickException(
                f"Ollama has no model {self.model!r}: {self.pull_hint()} "
                f"(pulled: {', '.join(sorted(pulled)) or 'none'})")

    def identify(self, jpeg: bytes, location: str, tag_names: list[str]) -> Proposal:
        body = {
            "model": self.model,
            "messages": [{
                "role": "user",
                "content": recognition_prompt(location, tag_names) + " Answer with the JSON object only.",
                "images": [base64.b64encode(jpeg).decode()],
            }],
            "format": Proposal.model_json_schema(),
            "stream": False,
            "options": {"temperature": 0.2},
        }
        for attempt in range(2):  # small models now and then break the JSON: ask once more
            try:
                response = self.http.post("/api/chat", json=body)
            except httpx.TimeoutException:
                raise click.ClickException(
                    f"Ollama did not answer in {OLLAMA_TIMEOUT_S // 60} minutes; on a CPU-only host "
                    "try a smaller model (--model qwen3-vl:4b-instruct) or --max-size 1024") from None
            except httpx.HTTPError as exc:
                raise click.ClickException(f"lost Ollama at {self.url} (OLLAMA_URL): {exc}") from None
            if response.status_code == 404:
                raise click.ClickException(f"Ollama has no model {self.model!r}: {self.pull_hint()}")
            if response.is_error:
                try:
                    detail = response.json().get("error", response.text)
                except ValueError:
                    detail = response.text
                raise click.ClickException(f"Ollama error {response.status_code}: {detail}")
            content = (response.json().get("message") or {}).get("content") or ""
            try:
                return Proposal.model_validate_json(content)
            except ValidationError:
                if attempt == 0:
                    say("warn", "Ollama's answer was not valid JSON, asking again...")
        raise click.ClickException(f"Ollama's {self.model} gave no usable answer for this photo; "
                                   "run again, or try another model (--model)")


# --------------------------------------------------------------------------
# Review
# --------------------------------------------------------------------------


@dataclass
class Review:
    tag_ids: dict[str, str]  # tag name -> id
    ask: bool
    viewer_dir: Path | None = None  # where zip photos are written to open them
    tag_lookup: dict[str, str] = field(init=False)

    def __post_init__(self) -> None:
        self.tag_lookup = {name.casefold(): name for name in self.tag_ids}

    def known_tags(self, names: list[str]) -> tuple[list[str], list[str]]:
        known, unknown = [], []
        for name in names:
            match = self.tag_lookup.get(name.strip().casefold())
            if match and match not in known:
                known.append(match)
            elif not match and name.strip():
                unknown.append(name.strip())
        return known, unknown


def clean(proposal: Proposal, review: Review) -> Proposal:
    tags, dropped = review.known_tags(proposal.tags)
    if dropped:
        say("info", f"[muted]ignored tags that don't exist in Homebox: {escape(', '.join(dropped))}[/muted]")
    return proposal.model_copy(update={
        "name": proposal.name.strip()[:255] or "Unnamed item",
        "description": proposal.description.strip()[:DESCRIPTION_MAX],
        "manufacturer": proposal.manufacturer.strip(),
        "model_number": proposal.model_number.strip(),
        "quantity": max(1, proposal.quantity),
        "tags": tags,
    })


def show(proposal: Proposal, photo: Photo, location: str, sizes: tuple[int, int]) -> None:
    table = grid()
    for label, value in (
        ("Name", proposal.name),
        ("Description", proposal.description),
        ("Manufacturer", proposal.manufacturer),
        ("Model", proposal.model_number),
        ("Quantity", str(proposal.quantity)),
        ("Tags", ", ".join(proposal.tags)),
        ("Location", location),
        ("Photo", f"{photo.label}  ({sizes[0] / 1e6:.1f} MB -> {sizes[1] / 1e6:.2f} MB)"),
    ):
        table.add_row(label, escape(value) if value else "[muted]-[/muted]")
    console.print(panel(table, "New item"))


def edit(proposal: Proposal, review: Review) -> Proposal:
    console.print("[muted]Enter keeps the value shown; '-' clears a text field.[/muted]")

    def text(label: str, current: str) -> str:
        value = Prompt.ask(f"[label]{label}[/label]", default=current or "", show_default=bool(current))
        return "" if value.strip() == "-" else value.strip()

    name = ""
    while not name:
        name = text("Name", proposal.name)
    values: dict[str, Any] = {
        "name": name,
        "description": text("Description", proposal.description),
        "manufacturer": text("Manufacturer", proposal.manufacturer),
        "model_number": text("Model", proposal.model_number),
        "quantity": IntPrompt.ask("[label]Quantity[/label]", default=proposal.quantity),
    }
    console.print(f"[muted]Tags: {escape(', '.join(sorted(review.tag_ids)))}[/muted]")
    while True:
        raw = text("Tags (comma-separated)", ", ".join(proposal.tags))
        tags, unknown = review.known_tags(raw.split(",") if raw else [])
        if not unknown:
            break
        say("err", f"Not Homebox tags: {escape(', '.join(unknown))}")
    values["tags"] = tags
    return proposal.model_copy(update=values)


def decide(proposal: Proposal, photo: Photo, location: str, sizes: tuple[int, int],
           review: Review) -> Proposal | None:
    """The proposal to create, None to skip it. Raises Abort on quit."""
    while True:
        show(proposal, photo, location, sizes)
        if not review.ask:
            return proposal
        choice = Prompt.ask(
            r"[accent]\[a][/accent]ccept  [accent]\[e][/accent]dit  [accent]\[s][/accent]kip  "
            r"[accent]\[o][/accent]pen photo  [accent]\[q][/accent]uit",
            choices=["a", "e", "s", "o", "q"], default="a", show_choices=False,
        )
        if choice == "a":
            return proposal
        if choice == "s":
            return None
        if choice == "q":
            raise click.Abort()
        if choice == "o":
            click.launch(str(photo.local_file(review.viewer_dir or Path(tempfile.gettempdir()))))
        if choice == "e":
            proposal = clean(edit(proposal, review), review)


# --------------------------------------------------------------------------
# Wizard: asked when PHOTOS or --location is missing
# --------------------------------------------------------------------------


def parse_path(text: str) -> Path:
    """A path as typed or dragged into the terminal (quotes, '\\ ' and ~ handled)."""
    text = text.strip()
    try:
        parts = shlex.split(text)
    except ValueError:
        parts = [text]
    return Path((parts[0] if len(parts) == 1 else text)).expanduser()


def ask_source() -> Path:
    while True:
        answer = Prompt.ask("[label]Photos[/label] [muted](folder or .zip; you can drag it here)[/muted]")
        path = parse_path(answer)
        if not answer.strip():
            continue
        if path.is_dir() or (path.is_file() and (path.suffix.lower() == ".zip" or is_photo_name(path.name))):
            return path
        say("err", f"{escape(str(path))} is not a folder, zip or photo")


def ask_location(locations: dict[str, str]) -> str:
    paths = sorted(locations, key=str.casefold)
    table = Table(box=box.SIMPLE_HEAD, header_style="label", border_style="border", pad_edge=False)
    table.add_column("#", justify="right", style="accent")
    table.add_column("Location")
    for number, path in enumerate(paths, 1):
        table.add_row(str(number), escape(path))
    console.print(panel(table, "Homebox locations"))
    while True:
        answer = Prompt.ask("[label]Location[/label] [muted](number or name)[/muted]").strip()
        if answer.isdigit() and 1 <= int(answer) <= len(paths):
            return paths[int(answer) - 1]
        try:
            return resolve_location(locations, answer)[0]
        except click.ClickException as exc:
            say("err", escape(exc.format_message().splitlines()[0]))


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


@dataclass
class Tally:
    created: int = 0
    resumed: int = 0
    already: int = 0
    skipped: int = 0
    failed: int = 0

    def show(self, dry_run: bool, stopped: str | None = None) -> None:
        table = grid()
        table.add_row("Would create" if dry_run else "Created", f"[ok]{self.created}[/ok]")
        table.add_row("Photo added to earlier item", str(self.resumed))
        table.add_row("Already imported", f"[muted]{self.already}[/muted]")
        table.add_row("Skipped", f"[muted]{self.skipped}[/muted]")
        table.add_row("Failed", f"[err]{self.failed}[/err]" if self.failed else "0")
        if stopped:
            table.add_row("Stopped", f"[warn]{escape(stopped)}[/warn]")
        console.print(panel(table, "Dry run" if dry_run else "Summary"))


def import_photo(step: Step, homebox: Homebox, recognizer: Recognizer | OllamaRecognizer | None,
                 review: Review,
                 location: tuple[str, str], resize: tuple[int, int], dry_run: bool, tally: Tally) -> None:
    photo = step.photo
    try:
        original = photo.read()
        small = shrink(original, *resize)
    except Exception as exc:  # noqa: BLE001 - unreadable photo, keep going
        say("err", f"can't read {escape(photo.label)}: {escape(str(exc))}")
        tally.failed += 1
        return
    upload_name = f"{photo.stem}.jpg"

    if step.status == RESUME:  # created by an earlier run that stopped before the upload
        say("info", f"{escape(step.note)}: uploading it")
        if not dry_run:
            homebox.upload_photo(step.item["id"], small, upload_name)
        say("ok", f"photo added to [label]{escape(step.item['name'])}[/label]")
        tally.resumed += 1
        return

    if recognizer:
        with console.status(f"[accent]Asking {recognizer.brand} what this is...[/accent]"):
            proposal = recognizer.identify(small, location[0], sorted(review.tag_ids))
    else:
        proposal = Proposal(name=photo.stem.replace("_", " ").replace("-", " "))
    proposal = clean(proposal, review)

    chosen = decide(proposal, photo, location[0], (len(original), len(small)), review)
    if chosen is None:
        say("skip", "skipped")
        tally.skipped += 1
        return
    if dry_run:
        tally.created += 1
        return
    item = homebox.create_item(chosen, location[1], [review.tag_ids[t] for t in chosen.tags],
                               step.sha, photo.label)
    try:
        homebox.upload_photo(item["id"], small, upload_name)
    except (click.ClickException, httpx.HTTPError) as exc:
        say("err", f"{escape(str(exc))} - the item was created; run again to upload its photo")
        tally.failed += 1
        return
    say("ok", f"created [label]{escape(item['name'])}[/label]")
    tally.created += 1


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.argument("photos", nargs=-1, type=click.Path(exists=True, path_type=Path))
@click.option("-l", "--location",
              help="Homebox location of the items: its full path ('Garage/Shelf 2') or a unique name. "
                   "Asked for when missing.")
@click.option("--max-size", type=click.IntRange(min=320), show_default="HOMEBOX_IMPORT_MAX_SIZE or 1600",
              help="Longer side, in pixels, of the photo uploaded and sent to the model.")
@click.option("--quality", type=click.IntRange(40, 95), show_default="HOMEBOX_IMPORT_QUALITY or 82",
              help="JPEG quality of that photo.")
@click.option("--provider", type=click.Choice(PROVIDERS, case_sensitive=False),
              show_default="HOMEBOX_IMPORT_PROVIDER or gemini",
              help="Who identifies the photos: Google Gemini, or your Ollama server (OLLAMA_URL).")
@click.option("--model", show_default=f"GEMINI_MODEL or {DEFAULT_MODEL}; OLLAMA_MODEL or {DEFAULT_OLLAMA_MODEL}",
              help="Model of the provider.")
@click.option("--no-ai", is_flag=True, help="Don't call a model: propose the file name and type the rest.")
@click.option("--dry-run", is_flag=True, help="Show the plan and the proposals; create nothing in Homebox.")
@click.option("-y", "--yes", is_flag=True, help="Start without asking and accept every proposal.")
def main(photos: tuple[Path, ...], location: str | None, max_size: int | None, quality: int | None,
         provider: str | None, model: str | None, no_ai: bool, dry_run: bool, yes: bool) -> None:
    """Create one Homebox item per photo in PHOTOS (folders, photos or .zip files).

    With no PHOTOS or no --location, asks for them.
    """
    provider = (provider or setting("HOMEBOX_IMPORT_PROVIDER", "gemini")).strip().lower()
    if provider not in PROVIDERS:
        raise click.ClickException(
            f"HOMEBOX_IMPORT_PROVIDER is {provider!r}; use one of: {', '.join(PROVIDERS)}")
    brand = OllamaRecognizer.brand if provider == "ollama" else Recognizer.brand
    if provider == "ollama":
        model = model or setting("OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL)
    else:
        model = model or setting("GEMINI_MODEL", DEFAULT_MODEL)
    max_size = max_size or int(setting("HOMEBOX_IMPORT_MAX_SIZE", "1600"))
    quality = quality or int(setting("HOMEBOX_IMPORT_QUALITY", "82"))
    terminal = sys.stdin.isatty()
    ask = not yes and not dry_run
    if ask and not terminal:
        raise click.ClickException("no terminal to confirm in: pass --yes (or --dry-run)")
    if (not photos or not location) and not terminal:
        raise click.ClickException("no terminal to ask in: give PHOTOS and --location")

    try:
        from pillow_heif import register_heif_opener
        register_heif_opener()
    except ImportError:  # pragma: no cover - declared in the script header
        pass

    console.print(panel(
        "[muted]One item per photo, "
        + ("named by you" if no_ai else f"identified by {brand}")
        + (", confirmed by you.[/muted]" if not yes else ".[/muted]"),
        "Homebox photo import" + ("  [warn](dry run)[/warn]" if dry_run else ""),
    ))
    url = setting("HOMEBOX_URL", "http://localhost:3100")
    try:
        homebox = Homebox(
            url, setting("HOMEBOX_API_KEY"), setting("HOMEBOX_USERNAME"), setting("HOMEBOX_PASSWORD"),
        )
        locations = homebox.locations()
        tag_ids = homebox.tags()
    except httpx.HTTPError as exc:
        raise click.ClickException(f"can't reach Homebox at {url} (HOMEBOX_URL): {exc}") from None

    if not photos:
        photos = (ask_source(),)
    files = collect_photos(photos)
    if not files:
        raise click.ClickException("no photos found")
    location_path, location_id = resolve_location(locations, location or ask_location(locations))

    try:
        steps = plan(files, homebox)
    except httpx.HTTPError as exc:
        raise click.ClickException(f"lost Homebox at {url}: {exc}") from None
    todo = [step for step in steps if step.status in (NEW, RESUME)]
    new = sum(step.status == NEW for step in todo)
    recognizer: Recognizer | OllamaRecognizer | None = None
    if new and not no_ai and provider == "ollama":
        recognizer = OllamaRecognizer(setting("OLLAMA_URL", DEFAULT_OLLAMA_URL), model)
        recognizer.check()
    elif new and not no_ai:
        gemini_key = setting("GEMINI_API_KEY")
        if not gemini_key:
            raise click.ClickException(
                "set GEMINI_API_KEY in .env (free key: https://aistudio.google.com/apikey), "
                "or pass --provider ollama or --no-ai")
        recognizer = Recognizer(gemini_key, model)

    show_plan(steps, photos, location_path, {
        "Photo size": f"{max_size} px, JPEG quality {quality}, no EXIF",
        "Recognition": "off (--no-ai)" if no_ai else f"{brand} {model}"
                       + (f" at {setting('OLLAMA_URL', DEFAULT_OLLAMA_URL)}" if provider == "ollama" else ""),
        "Review": "dry run, nothing is written" if dry_run else
                  "accept every proposal (--yes)" if yes else "confirm each item",
    })
    tally = Tally(
        already=sum(step.status in (DONE, DUPLICATE) for step in steps),
        failed=sum(step.status == UNREADABLE for step in steps),
    )
    if not todo:
        say("ok", "Nothing to import: every photo is already in Homebox.")
        tally.show(dry_run)
        sys.exit(1 if tally.failed else 0)
    if ask and not Confirm.ask(f"[label]Start import of {len(todo)} photo(s)?[/label]", default=True):
        say("skip", "cancelled, nothing was written")
        return

    stopped = None
    with tempfile.TemporaryDirectory(prefix="homebox-import-") as viewer_dir:
        review = Review(tag_ids=tag_ids, ask=ask, viewer_dir=Path(viewer_dir))
        try:
            for index, step in enumerate(todo, 1):
                console.rule(f"[accent]{index}/{len(todo)}[/accent] {escape(step.photo.label)}",
                             align="left", style="rule.line")
                import_photo(step, homebox, recognizer, review, (location_path, location_id),
                             (max_size, quality), dry_run, tally)
        except QuotaError as exc:
            say("err", f"Gemini quota used up: {escape(str(exc)[:300])}")
            stopped = ("Gemini quota used up; run again later or with --provider ollama, "
                       "imported photos are skipped")
        except click.Abort:
            stopped = "you quit"
        except (click.ClickException, httpx.HTTPError) as exc:
            message = exc.format_message() if isinstance(exc, click.ClickException) else f"network error: {exc}"
            say("err", escape(message))
            stopped = "error; run again to carry on"
            tally.failed += 1

    tally.show(dry_run, stopped)
    if tally.failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
