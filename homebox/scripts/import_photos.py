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

For each photo (JPEG, PNG, WebP or HEIC) the script:

1. reads it and computes the SHA-256 of the original file;
2. skips it if an item already carries that hash (see below);
3. makes a smaller JPEG (--max-size, --quality), upright, with no EXIF, so
   no GPS position leaves the machine;
4. asks Google Gemini what is in it: name, description, manufacturer, model,
   quantity, and tags picked only from the tags that already exist in Homebox;
5. shows the proposal and asks to accept, edit or skip it;
6. creates the item in the location and attaches the small JPEG as its
   primary photo.

Idempotency: each item it creates gets a custom field "Photo SHA-256" with
the hash of the original file, so a re-run (with any --max-size) skips the
photos already imported, archived items included. If a run stopped after the
item was created but before the photo was uploaded, the next run uploads the
photo to that item instead of creating a second one.

Settings come from the environment or this folder's .env (the environment
wins): HOMEBOX_URL, HOMEBOX_API_KEY (or HOMEBOX_USERNAME and
HOMEBOX_PASSWORD), GEMINI_API_KEY, GEMINI_MODEL, HOMEBOX_IMPORT_MAX_SIZE and
HOMEBOX_IMPORT_QUALITY. Run it with `just import-photos`.
"""

from __future__ import annotations

import hashlib
import io
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import click
import httpx
from PIL import Image, ImageOps
from pydantic import BaseModel, Field
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import IntPrompt, Prompt
from rich.table import Table

COMPONENT_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = COMPONENT_DIR / ".env"
PHOTO_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}
HASH_FIELD = "Photo SHA-256"
SOURCE_FIELD = "Source photo"
DEFAULT_MODEL = "gemini-flash-latest"
DESCRIPTION_MAX = 1000

console = Console(highlight=False, soft_wrap=True)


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


def collect_photos(paths: tuple[Path, ...]) -> list[Path]:
    photos: list[Path] = []
    for path in paths:
        if path.is_dir():
            photos.extend(sorted(
                p for p in path.iterdir()
                if p.is_file() and p.suffix.lower() in PHOTO_SUFFIXES and not p.name.startswith(".")
            ))
        elif path.suffix.lower() in PHOTO_SUFFIXES:
            photos.append(path)
        else:
            console.print(f"[yellow]skipped {escape(str(path))}: not a photo[/yellow]")
    return photos


# --------------------------------------------------------------------------
# Recognition (Gemini)
# --------------------------------------------------------------------------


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
    def __init__(self, api_key: str, model: str):
        from google import genai  # imported here so --no-ai needs no key

        self.client = genai.Client(api_key=api_key)
        self.model = model

    def identify(self, jpeg: bytes, location: str, tag_names: list[str]) -> Proposal:
        from google.genai import errors, types

        prompt = (
            "You are cataloguing a home inventory. Identify the main object in this photo "
            f"(it is stored in: {location}). Reply in English. Use a manufacturer or model number "
            "only if you can read it or are certain; never guess. "
            f"For tags, choose zero or more from exactly this list and nothing else: {tag_names}."
        )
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
                if exc.code in (429, 500, 503) and attempt < 3:
                    wait = 20 * (attempt + 1)
                    console.print(f"[yellow]Gemini returned {exc.code}, retrying in {wait}s...[/yellow]")
                    time.sleep(wait)
                    continue
                if exc.code == 429:
                    raise QuotaError(str(exc)) from exc
                raise click.ClickException(f"Gemini error {exc.code}: {exc.message}") from exc
        if isinstance(response.parsed, Proposal):
            return response.parsed
        return Proposal.model_validate_json(response.text or "{}")


# --------------------------------------------------------------------------
# Review
# --------------------------------------------------------------------------


@dataclass
class Review:
    tag_ids: dict[str, str]  # tag name -> id
    ask: bool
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
        console.print(f"[dim]ignored tags that don't exist in Homebox: {escape(', '.join(dropped))}[/dim]")
    return proposal.model_copy(update={
        "name": proposal.name.strip()[:255] or "Unnamed item",
        "description": proposal.description.strip()[:DESCRIPTION_MAX],
        "manufacturer": proposal.manufacturer.strip(),
        "model_number": proposal.model_number.strip(),
        "quantity": max(1, proposal.quantity),
        "tags": tags,
    })


def show(proposal: Proposal, photo: Path, location: str, sizes: tuple[int, int]) -> None:
    table = Table.grid(padding=(0, 2))
    table.add_column(style="bold")
    table.add_column()
    for label, value in (
        ("Name", proposal.name),
        ("Description", proposal.description),
        ("Manufacturer", proposal.manufacturer),
        ("Model", proposal.model_number),
        ("Quantity", str(proposal.quantity)),
        ("Tags", ", ".join(proposal.tags)),
        ("Location", location),
        ("Photo", f"{photo.name}  ({sizes[0] / 1e6:.1f} MB -> {sizes[1] / 1e6:.2f} MB)"),
    ):
        table.add_row(label, escape(value) if value else "[dim]-[/dim]")
    console.print(Panel(table, title="New item", title_align="left", border_style="cyan"))


def edit(proposal: Proposal, review: Review) -> Proposal:
    console.print("[dim]Enter keeps the value shown; '-' clears a text field.[/dim]")

    def text(label: str, current: str) -> str:
        value = Prompt.ask(label, default=current or "", show_default=bool(current))
        return "" if value.strip() == "-" else value.strip()

    name = ""
    while not name:
        name = text("Name", proposal.name)
    values: dict[str, Any] = {
        "name": name,
        "description": text("Description", proposal.description),
        "manufacturer": text("Manufacturer", proposal.manufacturer),
        "model_number": text("Model", proposal.model_number),
        "quantity": IntPrompt.ask("Quantity", default=proposal.quantity),
    }
    console.print(f"[dim]Tags: {escape(', '.join(sorted(review.tag_ids)))}[/dim]")
    while True:
        raw = text("Tags (comma-separated)", ", ".join(proposal.tags))
        tags, unknown = review.known_tags(raw.split(",") if raw else [])
        if not unknown:
            break
        console.print(f"[red]Not Homebox tags: {escape(', '.join(unknown))}[/red]")
    values["tags"] = tags
    return proposal.model_copy(update=values)


def decide(proposal: Proposal, photo: Path, location: str, sizes: tuple[int, int],
           review: Review) -> Proposal | None:
    """The proposal to create, None to skip it. Raises Abort on quit."""
    while True:
        show(proposal, photo, location, sizes)
        if not review.ask:
            return proposal
        choice = Prompt.ask(
            r"\[a]ccept, \[e]dit, \[s]kip, \[o]pen photo, \[q]uit",
            choices=["a", "e", "s", "o", "q"], default="a", show_choices=False,
        )
        if choice == "a":
            return proposal
        if choice == "s":
            return None
        if choice == "q":
            raise click.Abort()
        if choice == "o":
            click.launch(str(photo))
        if choice == "e":
            proposal = clean(edit(proposal, review), review)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.argument("photos", nargs=-1, required=True, type=click.Path(exists=True, path_type=Path))
@click.option("-l", "--location", required=True,
              help="Homebox location of the items: its full path ('Garage/Shelf 2') or a unique name.")
@click.option("--max-size", type=click.IntRange(min=320), show_default="HOMEBOX_IMPORT_MAX_SIZE or 1600",
              help="Longer side, in pixels, of the photo uploaded and sent to Gemini.")
@click.option("--quality", type=click.IntRange(40, 95), show_default="HOMEBOX_IMPORT_QUALITY or 82",
              help="JPEG quality of that photo.")
@click.option("--model", show_default=f"GEMINI_MODEL or {DEFAULT_MODEL}", help="Gemini model.")
@click.option("--no-ai", is_flag=True, help="Don't call Gemini: propose the file name and type the rest.")
@click.option("--dry-run", is_flag=True, help="Show the proposals; create nothing in Homebox.")
@click.option("-y", "--yes", is_flag=True, help="Accept every proposal without asking.")
def main(photos: tuple[Path, ...], location: str, max_size: int | None, quality: int | None,
         model: str | None, no_ai: bool, dry_run: bool, yes: bool) -> None:
    """Create one Homebox item per photo in PHOTOS (files or folders), in LOCATION."""
    max_size = max_size or int(setting("HOMEBOX_IMPORT_MAX_SIZE", "1600"))
    quality = quality or int(setting("HOMEBOX_IMPORT_QUALITY", "82"))
    ask = not yes and not dry_run
    if ask and not sys.stdin.isatty():
        raise click.ClickException("no terminal to confirm in: pass --yes (or --dry-run)")

    try:
        from pillow_heif import register_heif_opener
        register_heif_opener()
    except ImportError:  # pragma: no cover - declared in the script header
        pass

    files = collect_photos(photos)
    if not files:
        raise click.ClickException("no photos found")

    url = setting("HOMEBOX_URL", "http://localhost:3100")
    try:
        homebox = Homebox(
            url, setting("HOMEBOX_API_KEY"), setting("HOMEBOX_USERNAME"), setting("HOMEBOX_PASSWORD"),
        )
        location_path, location_id = resolve_location(homebox.locations(), location)
        review = Review(tag_ids=homebox.tags(), ask=ask)
    except httpx.HTTPError as exc:
        raise click.ClickException(f"can't reach Homebox at {url} (HOMEBOX_URL): {exc}") from None

    recognizer = None
    if not no_ai:
        gemini_key = setting("GEMINI_API_KEY")
        if not gemini_key:
            raise click.ClickException("set GEMINI_API_KEY in .env (free key: https://aistudio.google.com/apikey), or pass --no-ai")
        recognizer = Recognizer(gemini_key, model or setting("GEMINI_MODEL", DEFAULT_MODEL))

    console.print(f"{len(files)} photo(s) -> [bold]{escape(location_path)}[/bold]"
                  + ("  [yellow](dry run)[/yellow]" if dry_run else ""))
    counts = {"created": 0, "resumed": 0, "already": 0, "skipped": 0, "failed": 0}
    seen: dict[str, Path] = {}

    try:
        for index, photo in enumerate(files, 1):
            console.rule(f"[bold]{index}/{len(files)}[/bold] {escape(photo.name)}", align="left")
            original = photo.read_bytes()
            sha = hashlib.sha256(original).hexdigest()
            if sha in seen:
                console.print(f"same file as {escape(seen[sha].name)}, skipped")
                counts["already"] += 1
                continue
            seen[sha] = photo

            existing = homebox.find_by_hash(sha)
            if existing and has_photo(existing):
                console.print(f"already imported as [bold]{escape(existing['name'])}[/bold], skipped")
                counts["already"] += 1
                continue

            try:
                small = shrink(original, max_size, quality)
            except Exception as exc:  # noqa: BLE001 - unreadable photo, keep going
                console.print(f"[red]can't read {escape(photo.name)}: {escape(str(exc))}[/red]")
                counts["failed"] += 1
                continue
            upload_name = f"{photo.stem}.jpg"

            if existing:  # created by an earlier run that stopped before the upload
                console.print(f"item [bold]{escape(existing['name'])}[/bold] exists without its photo: uploading it")
                if not dry_run:
                    homebox.upload_photo(existing["id"], small, upload_name)
                counts["resumed"] += 1
                continue

            if recognizer:
                with console.status("Asking Gemini what this is..."):
                    proposal = recognizer.identify(small, location_path, sorted(review.tag_ids))
            else:
                proposal = Proposal(name=photo.stem.replace("_", " ").replace("-", " "))
            proposal = clean(proposal, review)

            chosen = decide(proposal, photo, location_path, (len(original), len(small)), review)
            if chosen is None:
                console.print("skipped")
                counts["skipped"] += 1
                continue
            if dry_run:
                counts["created"] += 1
                continue

            item = homebox.create_item(
                chosen, location_id, [review.tag_ids[t] for t in chosen.tags], sha, photo.name
            )
            try:
                homebox.upload_photo(item["id"], small, upload_name)
            except (click.ClickException, httpx.HTTPError) as exc:
                console.print(f"[red]{escape(str(exc))}[/red]\n"
                              "The item was created; run again to upload its photo.")
                counts["failed"] += 1
                continue
            console.print(f"[green]created[/green] [bold]{escape(item['name'])}[/bold]")
            counts["created"] += 1
    except QuotaError as exc:
        console.print(f"[red]Gemini quota used up: {escape(str(exc)[:300])}[/red]\n"
                      "Run again later: photos already imported are skipped.")
    except click.Abort:
        console.print("stopped")
    except (click.ClickException, httpx.HTTPError) as exc:
        message = exc.format_message() if isinstance(exc, click.ClickException) else f"network error: {exc}"
        console.print(f"[red]{escape(message)}[/red]\nStopped; run again to carry on.")
        counts["failed"] += 1

    verb = "would create" if dry_run else "created"
    console.rule()
    console.print(
        f"{verb} {counts['created']}, photo uploaded to {counts['resumed']} earlier item(s), "
        f"already imported {counts['already']}, skipped {counts['skipped']}, failed {counts['failed']}"
    )
    if counts["failed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
