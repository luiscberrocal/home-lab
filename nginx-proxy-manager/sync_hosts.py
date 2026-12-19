#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "click>=8.1",
#     "httpx>=0.27",
#     "pyyaml>=6.0",
#     "rich>=13.7",
# ]
# ///
"""Create or update Nginx Proxy Manager proxy hosts from proxy-hosts.yaml.

Each host in the file is matched to an existing NPM proxy host by its domain
names. If no host has any of those domains, it is created. If one host has
exactly the same set, the fields the file sets are compared and changed when
they differ; fields the file does not set (locations, advanced config...)
are left as they are in NPM. Hosts in NPM that are not in the file are never
touched, unless --prune is given.

Credentials come from NPM_URL, NPM_IDENTITY and NPM_SECRET (the folder's
.env when run through `just sync-hosts`). Template: proxy-hosts.example.yaml.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import click
import httpx
import yaml
from rich.console import Console
from rich.markup import escape

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_FILE = SCRIPT_DIR / "proxy-hosts.yaml"

# Fields the API accepts on create/update (NPM 2.17 schema), minus `meta`,
# which holds NPM's own state, and `enabled`, which has its own endpoints.
BOOL_FIELDS = (
    "ssl_forced",
    "hsts_enabled",
    "hsts_subdomains",
    "trust_forwarded_proto",
    "http2_support",
    "block_exploits",
    "caching_enabled",
    "allow_websocket_upgrade",
)
SCALAR_FIELDS = ("forward_scheme", "forward_host", "forward_port", "advanced_config")
# YAML keys that are resolved before they become API fields.
NAMED_FIELDS = {"certificate": "certificate_id", "access_list": "access_list_id"}
LIST_FIELDS = ("locations",)
HOST_KEYS = {"domains", "enabled", *BOOL_FIELDS, *SCALAR_FIELDS, *NAMED_FIELDS, *LIST_FIELDS}
REQUIRED_KEYS = ("domains", "forward_host", "forward_port")

console = Console(highlight=False, soft_wrap=True)
err_console = Console(stderr=True, highlight=False, soft_wrap=True)


class SyncError(Exception):
    """A failure that ends the run with a clear message."""


@dataclass
class Plan:
    create: list[dict[str, Any]] = field(default_factory=list)
    # (existing host, payload of changed fields, human-readable changes)
    update: list[tuple[dict[str, Any], dict[str, Any], list[str]]] = field(default_factory=list)
    toggle: list[tuple[dict[str, Any], bool]] = field(default_factory=list)
    unchanged: list[dict[str, Any]] = field(default_factory=list)
    prune: list[dict[str, Any]] = field(default_factory=list)

    def writes(self) -> int:
        return len(self.create) + len(self.update) + len(self.toggle) + len(self.prune)


# --------------------------------------------------------------------------- API


class Npm:
    def __init__(self, url: str, identity: str, secret: str) -> None:
        self.client = httpx.Client(base_url=url.rstrip("/") + "/api", timeout=30)
        try:
            data = self._call("POST", "/tokens", json={"identity": identity, "secret": secret})
        except SyncError as exc:
            raise SyncError(f"Login to {url} as {identity} failed: {exc}") from None
        if data.get("requires_2fa"):
            raise SyncError(
                f"{identity} has two-factor authentication on; use an NPM user without it for this script."
            )
        self.client.headers["Authorization"] = f"Bearer {data['token']}"

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            resp = self.client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise SyncError(f"{method} {path}: {exc}") from None
        if resp.is_error:
            try:
                detail = resp.json().get("error", {}).get("message") or resp.text
            except ValueError:
                detail = resp.text
            raise SyncError(f"{method} {path} returned {resp.status_code}: {detail}")
        return resp.json() if resp.content else None

    def get(self, path: str) -> Any:
        return self._call("GET", path)

    def post(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        return self._call("POST", path, json=payload)

    def put(self, path: str, payload: dict[str, Any]) -> Any:
        return self._call("PUT", path, json=payload)

    def delete(self, path: str) -> Any:
        return self._call("DELETE", path)


# ---------------------------------------------------------------- config file


def load_config(path: Path) -> list[dict[str, Any]]:
    """Read the YAML file and return each host merged over `defaults`."""
    if not path.is_file():
        raise SyncError(f"{path} not found. Copy proxy-hosts.example.yaml to it and edit it.")
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as exc:
        raise SyncError(f"{path} is not valid YAML: {exc}") from None
    if not isinstance(data, dict):
        raise SyncError(f"{path}: expected a mapping with `defaults` and `hosts`.")

    defaults = data.get("defaults") or {}
    hosts = data.get("hosts") or []
    if not isinstance(defaults, dict) or not isinstance(hosts, list):
        raise SyncError(f"{path}: `defaults` must be a mapping and `hosts` a list.")
    check_keys(defaults, "defaults", allow_required=False)

    merged, seen = [], {}
    for index, host in enumerate(hosts, start=1):
        where = f"hosts[{index}]"
        if not isinstance(host, dict):
            raise SyncError(f"{path}: {where} must be a mapping.")
        check_keys(host, where, allow_required=True)
        entry = {**defaults, **host}
        domains = entry.get("domains")
        if isinstance(domains, str):
            domains = [domains]
        missing = [key for key in REQUIRED_KEYS if not entry.get(key)]
        if missing:
            raise SyncError(f"{path}: {where} is missing {', '.join(missing)}.")
        if not isinstance(domains, list) or not all(isinstance(d, str) for d in domains):
            raise SyncError(f"{path}: {where}.domains must be a domain or a list of domains.")
        entry["domains"] = sorted({d.strip().lower() for d in domains})
        for domain in entry["domains"]:
            if domain in seen:
                raise SyncError(f"{path}: {domain} is listed in both {seen[domain]} and {where}.")
            seen[domain] = where
        merged.append(entry)
    return merged


def check_keys(mapping: dict[str, Any], where: str, allow_required: bool) -> None:
    allowed = HOST_KEYS if allow_required else HOST_KEYS - {"domains"}
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise SyncError(f"{where}: unknown key(s) {', '.join(unknown)}. Known: {', '.join(sorted(allowed))}.")


# ------------------------------------------------------------------ resolving


def resolve_certificate(value: Any, certs: list[dict[str, Any]]) -> int:
    """Turn a cert reference into an id: an int id, `none`, a name or a domain.

    A domain such as `*.example.com` or `example.com` matches a certificate
    whose domain names include it.
    """
    if value is None or (isinstance(value, str) and value.lower() == "none"):
        return 0
    if isinstance(value, bool):
        raise SyncError(f"certificate: {value!r} is not a certificate id, name or domain.")
    if isinstance(value, int):
        if value and not any(c["id"] == value for c in certs):
            raise SyncError(f"certificate: no certificate has id {value}.")
        return value
    wanted = str(value).strip().lower()
    matches = [
        c
        for c in certs
        if (c.get("nice_name") or "").lower() == wanted
        or wanted in [d.lower() for d in c.get("domain_names", [])]
    ]
    return pick_one(matches, f"certificate {value!r}", [c.get("nice_name") or c["domain_names"] for c in certs])


def resolve_access_list(value: Any, lists: list[dict[str, Any]]) -> int:
    if value is None or (isinstance(value, str) and value.lower() in ("none", "public")):
        return 0
    if isinstance(value, bool):
        raise SyncError(f"access_list: {value!r} is not an access list id or name.")
    if isinstance(value, int):
        if value and not any(a["id"] == value for a in lists):
            raise SyncError(f"access_list: no access list has id {value}.")
        return value
    matches = [a for a in lists if (a.get("name") or "").lower() == str(value).strip().lower()]
    return pick_one(matches, f"access list {value!r}", [a.get("name") for a in lists])


def pick_one(matches: list[dict[str, Any]], what: str, available: list[Any]) -> int:
    if len(matches) == 1:
        return matches[0]["id"]
    if not matches:
        raise SyncError(f"No {what} in NPM. Available: {available or 'none'}.")
    raise SyncError(f"{what} matches several entries (ids {[m['id'] for m in matches]}); use the id.")


def desired_payload(entry: dict[str, Any], certs: list, lists: list) -> dict[str, Any]:
    """The API fields this entry sets, with names resolved to ids."""
    payload: dict[str, Any] = {"domain_names": entry["domains"]}
    for key in (*BOOL_FIELDS, *SCALAR_FIELDS, *LIST_FIELDS):
        if key in entry:
            payload[key] = entry[key]
    if "certificate" in entry:
        payload["certificate_id"] = resolve_certificate(entry["certificate"], certs)
    if "access_list" in entry:
        payload["access_list_id"] = resolve_access_list(entry["access_list"], lists)
    for key in BOOL_FIELDS:
        if key in payload and not isinstance(payload[key], bool):
            raise SyncError(f"{entry['domains'][0]}: {key} must be true or false.")
    try:
        payload["forward_port"] = int(payload["forward_port"])
    except (TypeError, ValueError):
        raise SyncError(f"{entry['domains'][0]}: forward_port must be a number.") from None
    payload["forward_host"] = str(payload["forward_host"])
    return payload


def normalize(key: str, value: Any) -> Any:
    """Make API and YAML values comparable (older NPM returns 0/1 for bools)."""
    if key in BOOL_FIELDS:
        return bool(value)
    if key == "domain_names":
        return sorted(d.lower() for d in value)
    if key in ("forward_port", "certificate_id", "access_list_id"):
        return int(value or 0)
    if key == "locations":
        # Ids are assigned by NPM; compare the rest of each location.
        return [{k: v for k, v in loc.items() if k != "id"} for loc in value or []]
    if value is None:
        return ""
    return value


# ------------------------------------------------------------------- planning


def build_plan(entries: list[dict], existing: list[dict], certs: list, lists: list, prune: bool) -> Plan:
    plan = Plan()
    by_domain = {d.lower(): host for host in existing for d in host["domain_names"]}
    claimed: set[int] = set()

    for entry in entries:
        payload = desired_payload(entry, certs, lists)
        hits = {by_domain[d]["id"]: by_domain[d] for d in entry["domains"] if d in by_domain}
        if not hits:
            payload.setdefault("forward_scheme", "http")  # required by the create API
            plan.create.append({**payload, "_enabled": entry.get("enabled", True)})
            continue
        if len(hits) > 1:
            raise SyncError(
                f"{', '.join(entry['domains'])} is spread over NPM hosts {sorted(hits)}; "
                "merge or remove them in the UI first."
            )
        host = next(iter(hits.values()))
        if normalize("domain_names", host["domain_names"]) != entry["domains"]:
            raise SyncError(
                f"NPM host {host['id']} serves {', '.join(host['domain_names'])}, which only partly "
                f"matches {', '.join(entry['domains'])}; make them the same in the file or the UI."
            )
        claimed.add(host["id"])

        changes, changed = [], {}
        for key, value in payload.items():
            if normalize(key, host.get(key)) != normalize(key, value):
                changed[key] = value
                changes.append(f"{key}: {host.get(key)!r} -> {value!r}")
        if changed:
            plan.update.append((host, changed, changes))
        if "enabled" in entry and bool(host.get("enabled")) != bool(entry["enabled"]):
            plan.toggle.append((host, bool(entry["enabled"])))
        if not changed and not ("enabled" in entry and bool(host.get("enabled")) != bool(entry["enabled"])):
            plan.unchanged.append(host)

    if prune:
        plan.prune = [h for h in existing if h["id"] not in claimed]
    return plan


def show_plan(plan: Plan) -> None:
    for payload in plan.create:
        target = f"{payload.get('forward_scheme', 'http')}://{payload['forward_host']}:{payload['forward_port']}"
        console.print(f"[green]+ create[/green] {escape(', '.join(payload['domain_names']))} -> {escape(target)}")
    for host, _, changes in plan.update:
        console.print(f"[yellow]~ update[/yellow] {escape(', '.join(host['domain_names']))} (id {host['id']})")
        for change in changes:
            console.print(f"    {escape(change)}")
    for host, enabled in plan.toggle:
        verb = "enable" if enabled else "disable"
        console.print(f"[yellow]~ {verb}[/yellow] {escape(', '.join(host['domain_names']))} (id {host['id']})")
    for host in plan.unchanged:
        console.print(f"[dim]= unchanged {escape(', '.join(host['domain_names']))} (id {host['id']})[/dim]")
    for host in plan.prune:
        console.print(f"[red]- delete[/red] {escape(', '.join(host['domain_names']))} (id {host['id']})")


def apply_plan(npm: Npm, plan: Plan) -> None:
    for payload in plan.create:
        enabled = payload.pop("_enabled")
        created = npm.post("/nginx/proxy-hosts", payload)
        if not enabled:
            npm.post(f"/nginx/proxy-hosts/{created['id']}/disable")
        console.print(f"[green]created[/green] {escape(', '.join(payload['domain_names']))} (id {created['id']})")
    for host, changed, _ in plan.update:
        npm.put(f"/nginx/proxy-hosts/{host['id']}", changed)
        console.print(f"[yellow]updated[/yellow] {escape(', '.join(host['domain_names']))} (id {host['id']})")
    for host, enabled in plan.toggle:
        npm.post(f"/nginx/proxy-hosts/{host['id']}/{'enable' if enabled else 'disable'}")
        console.print(f"[yellow]{'enabled' if enabled else 'disabled'}[/yellow] {escape(', '.join(host['domain_names']))}")
    for host in plan.prune:
        npm.delete(f"/nginx/proxy-hosts/{host['id']}")
        console.print(f"[red]deleted[/red] {escape(', '.join(host['domain_names']))} (id {host['id']})")


# ------------------------------------------------------------------------ CLI


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.option(
    "-f", "--file", "config_file", type=click.Path(path_type=Path), default=DEFAULT_FILE,
    show_default="proxy-hosts.yaml next to this script", help="Hosts file to apply.",
)
@click.option("--url", envvar="NPM_URL", default="http://localhost:81", show_default=True,
              help="NPM admin URL (env NPM_URL).")
@click.option("--identity", envvar="NPM_IDENTITY", help="NPM login email (env NPM_IDENTITY).")
@click.option("--secret", envvar="NPM_SECRET", help="NPM password (env NPM_SECRET).")
@click.option("-n", "--dry-run", is_flag=True, help="Show what would change; write nothing.")
@click.option("--prune", is_flag=True, help="Also delete NPM proxy hosts that are not in the file.")
@click.option("-y", "--yes", is_flag=True, help="Don't ask before deleting with --prune.")
def main(config_file: Path, url: str, identity: str | None, secret: str | None,
         dry_run: bool, prune: bool, yes: bool) -> None:
    """Create or update Nginx Proxy Manager proxy hosts from a YAML file."""
    try:
        if not identity or not secret:
            raise SyncError("Set NPM_IDENTITY and NPM_SECRET (in .env) or pass --identity/--secret.")
        entries = load_config(config_file)
        npm = Npm(url, identity, secret)
        existing = npm.get("/nginx/proxy-hosts")
        certs = npm.get("/nginx/certificates")
        lists = npm.get("/nginx/access-lists")
        plan = build_plan(entries, existing, certs, lists, prune)

        show_plan(plan)
        if not plan.writes():
            console.print("Nothing to do.")
            return
        if dry_run:
            console.print("[dim]Dry run: nothing was written.[/dim]")
            return
        if plan.prune and not yes:
            click.confirm(f"Delete {len(plan.prune)} proxy host(s) that are not in the file?", abort=True)
        apply_plan(npm, plan)
    except SyncError as exc:
        err_console.print(f"[bold red]Error:[/bold red] {escape(str(exc))}")
        sys.exit(1)


if __name__ == "__main__":
    main()
