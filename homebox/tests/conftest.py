"""Fakes for the Homebox scripts' tests: no test reaches Homebox, Google, Ollama or homebox/data."""

from __future__ import annotations

import io
import json
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import HTTP
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import import_photos  # noqa: E402

API_KEY = "hb_testkey"
USERNAME, PASSWORD = "me@example.com", "secret"
LOCATIONS = {  # id -> (name, parent id)
    "loc-garage": ("Garage", None),
    "loc-garage-shelf": ("Shelf 2", "loc-garage"),
    "loc-basement": ("Basement", None),
    "loc-basement-shelf": ("Shelf 2", "loc-basement"),
    "loc-living": ("Living Room", None),
}
TAGS = {"tag-tools": "Tools", "tag-elec": "Electronics", "tag-garden": "Garden"}
ITEM_TYPE = "type-item"


class FakeHomebox:
    """The parts of Homebox 0.27's API the import script uses, kept in memory.

    Like the real one, POST /entities ignores `fields` and `notes`, search
    hides archived items unless includeArchived=true, and q is a substring
    match over names, descriptions and custom field values.
    """

    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self.uploads: dict[str, list[bytes]] = {}
        self.fail: set[str] = set()  # "put", "delete", "upload": answer 500
        self.writes: list[tuple[str, str]] = []

    # -- helpers for tests -------------------------------------------------

    def add(self, name: str, *, fields: dict[str, str] | None = None, photo: bool = False,
            archived: bool = False, parent: str = "loc-garage") -> dict[str, Any]:
        item = self.new_item({"name": name, "parentId": parent})
        item["archived"] = archived
        item["fields"] = [self.field(k, v) for k, v in (fields or {}).items()]
        if photo:
            item["attachments"].append({"id": "att-1", "type": "photo", "primary": True, "title": "x.jpg"})
        return item

    def only(self) -> dict[str, Any]:
        assert len(self.items) == 1, f"expected one item, got {len(self.items)}"
        return next(iter(self.items.values()))

    # -- the API -----------------------------------------------------------

    @staticmethod
    def field(name: str, value: str) -> dict[str, Any]:
        return {"id": str(uuid.uuid4()), "name": name, "type": "text", "textValue": value,
                "numberValue": 0, "booleanValue": False}

    def new_item(self, body: dict[str, Any]) -> dict[str, Any]:
        item_id = str(uuid.uuid4())
        parent = body.get("parentId")
        item = {
            "id": item_id, "name": body["name"], "description": body.get("description", ""),
            "manufacturer": body.get("manufacturer", ""), "modelNumber": body.get("modelNumber", ""),
            "serialNumber": "", "quantity": body.get("quantity", 1), "notes": "",
            "insured": False, "archived": False, "assetId": "000-001", "lifetimeWarranty": False,
            "warrantyDetails": "", "purchaseFrom": "", "purchasePrice": 0, "soldTo": "",
            "soldPrice": 0, "soldNotes": "", "syncChildEntityLocations": False,
            "parent": {"id": parent, "name": LOCATIONS[parent][0]} if parent else None,
            "entityType": {"id": body.get("entityTypeId") or ITEM_TYPE, "isLocation": False},
            "tags": [{"id": t, "name": TAGS[t]} for t in body.get("tagIds") or []],
            "fields": [], "attachments": [],
        }
        self.items[item_id] = item
        return item

    def tree(self, parent: str | None = None) -> list[dict[str, Any]]:
        return [
            {"id": loc_id, "name": name, "type": "location", "children": self.tree(loc_id)}
            for loc_id, (name, parent_id) in LOCATIONS.items() if parent_id == parent
        ]

    def matches(self, item: dict[str, Any], q: str) -> bool:
        texts = [item["name"], item["description"], *(f.get("textValue", "") for f in item["fields"])]
        return any(q.casefold() in text.casefold() for text in texts)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        if path == "/users/login":
            body = json.loads(request.content)
            if (body.get("username"), body.get("password")) != (USERNAME, PASSWORD):
                return httpx.Response(401, json={"error": "unauthorized"})
            return httpx.Response(200, json={"token": "Bearer session-token"})
        if request.headers.get("Authorization") not in (f"Bearer {API_KEY}", "Bearer session-token"):
            return httpx.Response(401, json={"error": "unauthorized"})

        parts = path.strip("/").split("/")
        if request.method != "GET":
            self.writes.append((request.method, path))
        if request.method == "GET":
            if path == "/entities/tree":
                return httpx.Response(200, json=self.tree())
            if path == "/tags":
                return httpx.Response(200, json=[{"id": k, "name": v} for k, v in TAGS.items()])
            if path == "/entities":
                q = request.url.params.get("q", "")
                archived = request.url.params.get("includeArchived") == "true"
                found = [{"id": i["id"], "name": i["name"]} for i in self.items.values()
                         if self.matches(i, q) and (archived or not i["archived"])]
                return httpx.Response(200, json={"items": found, "total": len(found)})
            return httpx.Response(200, json=self.items[parts[1]])
        if request.method == "POST" and path == "/entities":
            # Real Homebox drops these on create.
            body = {k: v for k, v in json.loads(request.content).items() if k not in ("fields", "notes")}
            return httpx.Response(201, json=self.new_item(body))
        item = self.items[parts[1]]
        if request.method == "PUT":
            if "put" in self.fail:
                return httpx.Response(500, json={"error": "boom"})
            body = json.loads(request.content)
            item.update({k: v for k, v in body.items() if k in item})
            item["tags"] = [{"id": t, "name": TAGS[t]} for t in body.get("tagIds") or []]
            item["fields"] = [{**self.field(f["name"], f.get("textValue", "")), **f} for f in body.get("fields") or []]
            return httpx.Response(200, json=item)
        if request.method == "DELETE":
            if "delete" in self.fail:
                return httpx.Response(500, json={"error": "boom"})
            del self.items[item["id"]]
            return httpx.Response(204)
        if request.method == "POST" and parts[2:] == ["attachments"]:
            if "upload" in self.fail:
                return httpx.Response(500, json={"error": "boom"})
            form = multipart(request)
            item["attachments"].append({"id": str(uuid.uuid4()), "type": form["type"].decode(),
                                        "primary": form["primary"] == b"true", "title": form["name"].decode()})
            self.uploads.setdefault(item["id"], []).append(form["file"])
            return httpx.Response(201, json=item)
        return httpx.Response(404, json={"error": "not found"})


def multipart(request: httpx.Request) -> dict[str, bytes]:
    head = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
    message = BytesParser(policy=HTTP).parsebytes(head + request.content)
    return {part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
            for part in message.iter_parts()}


OLLAMA_URL = "http://ollama.test"


class FakeOllama:
    """The two endpoints of Ollama's API the import script uses.

    `answers` are what /api/chat returns in turn: a Proposal (sent as its
    JSON), a str (sent as the message content as is), an int (an HTTP error
    with that status) or an exception (raised, like a network failure).
    """

    def __init__(self) -> None:
        self.models = ["qwen3-vl:8b-instruct", "gemma3:4b"]
        self.answers: list[Any] = []
        self.chats: list[dict[str, Any]] = []
        self.down = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        if request.method == "GET" and request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": m, "model": m} for m in self.models]})
        if request.method == "POST" and request.url.path == "/api/chat":
            body = json.loads(request.content)
            self.chats.append(body)
            if body["model"] not in self.models:
                return httpx.Response(404, json={"error": f"model '{body['model']}' not found"})
            answer = self.answers.pop(0) if self.answers else import_photos.Proposal(name="Cordless drill")
            if isinstance(answer, Exception):
                raise answer
            if isinstance(answer, int):
                return httpx.Response(answer, json={"error": "model runner has unexpectedly stopped"})
            content = answer if isinstance(answer, str) else answer.model_dump_json()
            return httpx.Response(200, json={"model": body["model"], "done": True,
                                             "message": {"role": "assistant", "content": content}})
        return httpx.Response(404, text="404 page not found")


class FakeGemini:
    """Stands in for import_photos.Recognizer: records calls, returns `proposal`."""

    brand = "Gemini"

    def __init__(self) -> None:
        self.proposal = import_photos.Proposal(name="Cordless drill")
        self.calls: list[tuple[bytes, str, list[str]]] = []
        self.error: Exception | None = None

    def __call__(self, api_key: str, model: str) -> FakeGemini:
        self.model = model
        return self

    def identify(self, jpeg: bytes, location: str, tag_names: list[str]) -> import_photos.Proposal:
        self.calls.append((jpeg, location, tag_names))
        if self.error:
            raise self.error
        return self.proposal


class Stdin(io.StringIO):
    def __init__(self, text: str, tty: bool) -> None:
        super().__init__(text)
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty


@dataclass
class Result:
    code: int
    out: str


@pytest.fixture(autouse=True)
def homebox(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeHomebox:
    """The fake Homebox, used by every HTTP client the script creates."""
    fake = FakeHomebox()
    fake.ollama = FakeOllama()

    def route(request: httpx.Request) -> httpx.Response:
        handler = fake.ollama.handle if request.url.host == "ollama.test" else fake.handle
        return handler(request)

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(route), **kwargs)
    )
    # Never read the real homebox/.env.
    monkeypatch.setattr(import_photos, "ENV_FILE", tmp_path / "no.env")
    for name in ("HOMEBOX_USERNAME", "HOMEBOX_PASSWORD", "GEMINI_API_KEY", "GEMINI_MODEL",
                 "HOMEBOX_IMPORT_MAX_SIZE", "HOMEBOX_IMPORT_QUALITY", "HOMEBOX_IMPORT_PROVIDER",
                 "OLLAMA_URL", "OLLAMA_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOMEBOX_URL", "http://homebox.test")
    monkeypatch.setenv("HOMEBOX_API_KEY", API_KEY)
    monkeypatch.setattr(import_photos.console, "width", 200)
    return fake


@pytest.fixture
def ollama(homebox: FakeHomebox, monkeypatch: pytest.MonkeyPatch) -> FakeOllama:
    """The fake Ollama server, at OLLAMA_URL."""
    monkeypatch.setenv("OLLAMA_URL", OLLAMA_URL)
    return homebox.ollama


@pytest.fixture
def gemini(monkeypatch: pytest.MonkeyPatch) -> FakeGemini:
    fake = FakeGemini()
    monkeypatch.setattr(import_photos, "Recognizer", fake)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    return fake


def make_photo(path: Path, size: tuple[int, int] = (2400, 1800), color: tuple[int, int, int] = (30, 120, 200),
               fmt: str | None = None, orientation: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", size, color)
    kwargs: dict[str, Any] = {}
    if orientation:
        exif = image.getexif()
        exif[0x0112] = orientation
        kwargs["exif"] = exif.tobytes()
    image.save(path, fmt, **kwargs)
    return path


@pytest.fixture
def photos(tmp_path: Path) -> Path:
    """A folder with two different photos."""
    folder = tmp_path / "photos"
    make_photo(folder / "IMG_0001.jpg")
    make_photo(folder / "IMG_0002.jpg", color=(200, 50, 50))
    return folder


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> Callable[..., Result]:
    """Run import_photos. `answer` is typed at the prompts; None means no terminal."""

    def _run(*args: str, answer: str | None = None) -> Result:
        monkeypatch.setattr(sys, "stdin", Stdin(answer or "", tty=answer is not None))
        with pytest.raises(SystemExit) as exit_info:
            import_photos.main([*args])
        captured = capsys.readouterr()
        return Result(exit_info.value.code or 0, captured.out + captured.err)

    return _run
