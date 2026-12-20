"""A fake NPM and a runner for the script. No test can reach a real NPM."""

from __future__ import annotations

import io
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import sync_hosts  # noqa: E402

IDENTITY, SECRET = "sync@example.com", "secret"
WRITABLE = {
    "domain_names", "certificate_id", "access_list_id",
    *sync_hosts.BOOL_FIELDS, *sync_hosts.SCALAR_FIELDS, *sync_hosts.LIST_FIELDS,
}


class FakeNpm:
    """The parts of NPM's API that the script uses, kept in memory."""

    def __init__(self) -> None:
        self.hosts: list[dict[str, Any]] = []
        self.certs = [
            {"id": 1, "nice_name": "Wildcard", "domain_names": ["*.example.com", "example.com"]},
            {"id": 2, "nice_name": "Other", "domain_names": ["other.test"]},
        ]
        self.lists = [{"id": 5, "name": "Family"}]
        self.requires_2fa = False
        self.writes: list[tuple[str, str, Any]] = []

    def add(self, *domains: str, **fields: Any) -> dict[str, Any]:
        host = {
            "id": max((h["id"] for h in self.hosts), default=0) + 1,
            "domain_names": list(domains),
            "forward_scheme": "http",
            "forward_host": "10.0.0.1",
            "forward_port": 80,
            "certificate_id": 0,
            "access_list_id": 0,
            "advanced_config": "",
            "locations": None,
            "enabled": True,
            "meta": {},
            **dict.fromkeys(sync_hosts.BOOL_FIELDS, False),
            **fields,
        }
        self.hosts.append(host)
        return host

    def host(self, domain: str) -> dict[str, Any]:
        return next(h for h in self.hosts if domain in h["domain_names"])

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.path.removeprefix("/api")
        if path == "/tokens":
            if body != {"identity": IDENTITY, "secret": SECRET}:
                return self.error(400, "Invalid email or password")
            return httpx.Response(200, json={"requires_2fa": True} if self.requires_2fa else {"token": "t0k3n"})
        if request.headers.get("Authorization") != "Bearer t0k3n":
            return self.error(403, "Permission Denied")
        if request.method == "GET":
            items = {"/nginx/proxy-hosts": self.hosts, "/nginx/certificates": self.certs,
                     "/nginx/access-lists": self.lists}
            return httpx.Response(200, json=items[path])

        self.writes.append((request.method, path, body))
        # Like NPM, reject the keys it doesn't know.
        if set(body or {}) - WRITABLE:
            return self.error(400, "data must NOT have additional properties")
        parts = path.removeprefix("/nginx/proxy-hosts").strip("/").split("/")
        if request.method == "POST" and parts == [""]:
            return httpx.Response(201, json=self.add(*body["domain_names"], **body))
        host = next(h for h in self.hosts if h["id"] == int(parts[0]))
        if request.method == "PUT":
            host.update(body)
            return httpx.Response(200, json=host)
        if request.method == "DELETE":
            self.hosts.remove(host)
        else:
            host["enabled"] = {"enable": True, "disable": False}[parts[1]]
        return httpx.Response(200, json=True)

    @staticmethod
    def error(code: int, message: str) -> httpx.Response:
        return httpx.Response(code, json={"error": {"code": code, "message": message}})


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
    err: str


@pytest.fixture(autouse=True)
def npm(monkeypatch: pytest.MonkeyPatch) -> FakeNpm:
    """The fake NPM, used by every HTTP client the script creates."""
    fake = FakeNpm()
    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(fake.handle), **kwargs)
    )
    monkeypatch.setenv("NPM_URL", "http://npm.test:81")
    monkeypatch.setenv("NPM_IDENTITY", IDENTITY)
    monkeypatch.setenv("NPM_SECRET", SECRET)
    # Wide enough that tables and messages don't wrap.
    monkeypatch.setattr(sync_hosts.console, "width", 250)
    return fake


@pytest.fixture
def hosts_file(tmp_path: Path) -> Path:
    """Where the test's proxy-hosts.yaml goes; it doesn't exist yet."""
    return tmp_path / "proxy-hosts.yaml"


@pytest.fixture
def run(hosts_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> Callable[..., Result]:
    """Run the script on `hosts_file`. `answer` is typed at the prompt; None means no terminal."""

    def _run(*args: str, answer: str | None = None) -> Result:
        monkeypatch.setattr(sys, "stdin", Stdin(answer or "", tty=answer is not None))
        with pytest.raises(SystemExit) as exit_info:
            sync_hosts.main(["--file", str(hosts_file), *args])
        captured = capsys.readouterr()
        return Result(exit_info.value.code or 0, captured.out, captured.err)

    return _run
