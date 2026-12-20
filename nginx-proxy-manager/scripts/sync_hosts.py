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

The plan is shown first and nothing is written to NPM until it is confirmed
(--yes skips the question).

--import goes the other way: it appends the NPM hosts missing from the file to
it and changes nothing in NPM. It shows the new entries and asks before
writing the file.

--import-all does that too, and also updates the entries already in the file
with NPM's values. It shows a diff and asks in the same way. Entries
for hosts that NPM doesn't have are kept.

--check only compares the two, NPM hosts missing from the file included, and
writes to neither. It exits with 0 if they match, 3 if they differ and 1 on
an error.

Credentials come from NPM_URL, NPM_IDENTITY and NPM_SECRET (the folder's
.env when run through `just sync-hosts`). Template: proxy-hosts.example.yaml.
"""

from __future__ import annotations

import difflib
import sys
import textwrap
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import click
import httpx
import yaml
from rich import box
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Confirm
from rich.table import Table
from rich.text import Text

COMPONENT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_FILE = COMPONENT_DIR / "proxy-hosts.yaml"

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
# Exit code of --check when the file and NPM differ (1 is an error, 2 is click's usage error).
EXIT_DIFFERENT = 3

console = Console(highlight=False, soft_wrap=True)
err_console = Console(stderr=True, highlight=False, soft_wrap=True)


class SyncError(Exception):
    """A failure that ends the run with a clear message."""


@dataclass
class Plan:
    create: list[dict[str, Any]] = field(default_factory=list)
    # (existing host, payload of changed fields)
    update: list[tuple[dict[str, Any], dict[str, Any]]] = field(default_factory=list)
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
    return parse_config(path.read_text(), path)[1]


def parse_config(text: str, path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return `defaults` and the merged hosts; `path` is only for messages."""
    try:
        data = yaml.safe_load(text) or {}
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
    return defaults, merged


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

        changed = {k: v for k, v in payload.items() if normalize(k, host.get(k)) != normalize(k, v)}
        if changed:
            plan.update.append((host, changed))
        if "enabled" in entry and bool(host.get("enabled")) != bool(entry["enabled"]):
            plan.toggle.append((host, bool(entry["enabled"])))
        if not changed and not ("enabled" in entry and bool(host.get("enabled")) != bool(entry["enabled"])):
            plan.unchanged.append(host)

    if prune:
        plan.prune = [h for h in existing if h["id"] not in claimed]
    return plan


def show_plan(plan: Plan, check: bool = False) -> None:
    """Print a table of the hosts to write, then the unchanged ones.

    With `check`, the same rows are worded as differences instead of actions.
    """
    if check:
        title, column = "Differences (NPM → file)", "Status"
        create, change, delete = "+ only in file", "~ differs", "- only in NPM"
        legend = (("green", "only in the file"), ("yellow", "in both, but different"), ("red", "only in NPM"))
        old_value, new_value = "NPM's value", "the file's value"
    else:
        title, column = "Proxy host plan", "Action"
        create, change, delete = "+ create", "~ change", "- delete"
        legend = (("green", "will be created"), ("yellow", "will be changed"), ("red", "will be deleted"))
        old_value, new_value = "current value", "new value"
    table = Table(title=title, title_style="bold", box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False)
    table.add_column(column, no_wrap=True)
    table.add_column("Id", justify="right", no_wrap=True)
    table.add_column("Domains", overflow="fold")
    table.add_column("Details", overflow="fold")

    def add(action: str, style: str, host: dict[str, Any], details: Text) -> None:
        table.add_row(Text(action, style=style), str(host.get("id", "")),
                      Text("\n".join(host["domain_names"])), details)

    for payload in plan.create:
        details = Text(target(payload))
        if not payload["_enabled"]:
            details.append(" (disabled)", style="yellow")
        add(create, "bold green", payload, details)
    for host, changes in changes_by_host(plan):
        details = Text("\n").join(
            Text.assemble((f"{key}: ", "bold"), (repr(old), "red"), " → ", (repr(new), "green"))
            for key, old, new in changes
        )
        add(change, "bold yellow", host, details)
    for host in plan.prune:
        add(delete, "bold red", host, Text(target(host)))
    if table.row_count:
        console.print("Hosts:  " + ", ".join(f"[bold {color}]{color}[/] = {meaning}" for color, meaning in legend))
        if plan.update or plan.toggle:
            console.print(f"Values: [red]red[/] = {old_value}, [green]green[/] = {new_value}")
        console.print()
        console.print(table, soft_wrap=False)
        console.print()
    for host in plan.unchanged:
        console.print(f"[dim]= unchanged {escape(', '.join(host['domain_names']))} (id {host['id']})[/dim]")


def target(host: dict[str, Any]) -> str:
    return f"{host.get('forward_scheme', 'http')}://{host['forward_host']}:{host['forward_port']}"


def changes_by_host(plan: Plan) -> list[tuple[dict[str, Any], list[tuple[str, Any, Any]]]]:
    """Each host to change with its (field, old, new) values, `enabled` included."""
    hosts: dict[int, tuple[dict[str, Any], list[tuple[str, Any, Any]]]] = {}
    for host, changed in plan.update:
        hosts[host["id"]] = (host, [(key, host.get(key), value) for key, value in changed.items()])
    for host, enabled in plan.toggle:
        hosts.setdefault(host["id"], (host, []))[1].append(("enabled", not enabled, enabled))
    return list(hosts.values())


def confirm_plan(plan: Plan, url: str) -> bool:
    """Ask before writing to NPM. The default answer is no."""
    counts = (
        ("create", "green", len(plan.create)),
        ("change", "yellow", len(changes_by_host(plan))),
        ("delete", "bold red", len(plan.prune)),
    )
    summary = Text("\n").join(
        Text(f"{count} host{'s' if count != 1 else ''} to {verb}", style=style)
        for verb, style, count in counts if count
    )
    console.print(
        Panel(summary, title=Text(f"About to write to {url}"), expand=False,
              border_style="red" if plan.prune else "yellow"),
        soft_wrap=False,
    )
    return ask_to_apply()


def ask_to_apply() -> bool:
    if not sys.stdin.isatty():
        raise SyncError("These changes need confirming, but there is no terminal to ask on. Pass --yes to apply them.")
    try:
        return Confirm.ask("Apply these changes?", console=console, default=False)
    except EOFError:
        return False


def apply_plan(npm: Npm, plan: Plan) -> None:
    for payload in plan.create:
        enabled = payload.pop("_enabled")
        created = npm.post("/nginx/proxy-hosts", payload)
        if not enabled:
            npm.post(f"/nginx/proxy-hosts/{created['id']}/disable")
        console.print(f"[green]created[/green] {escape(', '.join(payload['domain_names']))} (id {created['id']})")
    for host, changed in plan.update:
        npm.put(f"/nginx/proxy-hosts/{host['id']}", changed)
        console.print(f"[yellow]updated[/yellow] {escape(', '.join(host['domain_names']))} (id {host['id']})")
    for host, enabled in plan.toggle:
        npm.post(f"/nginx/proxy-hosts/{host['id']}/{'enable' if enabled else 'disable'}")
        console.print(f"[yellow]{'enabled' if enabled else 'disabled'}[/yellow] {escape(', '.join(host['domain_names']))}")
    for host in plan.prune:
        npm.delete(f"/nginx/proxy-hosts/{host['id']}")
        console.print(f"[red]deleted[/red] {escape(', '.join(host['domain_names']))} (id {host['id']})")


# ------------------------------------------------------------------ importing


class EntryDumper(yaml.SafeDumper):
    """Writes multi-line strings (advanced_config) as `|` blocks."""


def _represent_str(dumper: yaml.SafeDumper, value: str) -> yaml.Node:
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|" if "\n" in value else None)


EntryDumper.add_representer(str, _represent_str)


def reference(item_id: int, names: list[Any], items: list[dict[str, Any]], resolve: Callable) -> Any:
    """The first name that resolves back to this id, else the id itself."""
    if not item_id:
        return "none"
    for name in names:
        try:
            if name and resolve(name, items) == item_id:
                return name
        except SyncError:
            continue
    return item_id


def host_to_entry(host: dict[str, Any], defaults: dict[str, Any], certs: list, lists: list) -> dict[str, Any]:
    """The YAML entry for an NPM host: what `defaults` (or NPM's own) don't already say."""
    domains = host["domain_names"]
    entry: dict[str, Any] = {"domains": domains[0] if len(domains) == 1 else list(domains)}
    for key in (*SCALAR_FIELDS, *BOOL_FIELDS, *LIST_FIELDS):
        value = normalize(key, host.get(key))
        if key in REQUIRED_KEYS or value != normalize(key, defaults.get(key)):
            entry[key] = value

    cert_id = normalize("certificate_id", host.get("certificate_id"))
    if cert_id != resolve_certificate(defaults.get("certificate"), certs):
        cert = next((c for c in certs if c["id"] == cert_id), {})
        names = [cert.get("nice_name"), *cert.get("domain_names", [])]
        entry["certificate"] = reference(cert_id, names, certs, resolve_certificate)
    list_id = normalize("access_list_id", host.get("access_list_id"))
    if list_id != resolve_access_list(defaults.get("access_list"), lists):
        names = [a.get("name") for a in lists if a["id"] == list_id]
        entry["access_list"] = reference(list_id, names, lists, resolve_access_list)
    if bool(host.get("enabled")) != bool(defaults.get("enabled", True)):
        entry["enabled"] = bool(host.get("enabled"))
    return entry


def entries_to_append(text: str, entries: list[dict[str, Any]]) -> str:
    """YAML for the entries, to go at the end of a file that contains `text`."""
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    hosts = None
    if isinstance(root, yaml.MappingNode):
        hosts = next((value for key, value in root.value if key.value == "hosts"), None)
    has_items = isinstance(hosts, yaml.SequenceNode) and hosts.value
    indent = hosts.start_mark.column if has_items and not hosts.flow_style else 2

    blocks = [
        yaml.dump([e], Dumper=EntryDumper, sort_keys=False, allow_unicode=True, width=float("inf"))
        for e in entries
    ]
    prefix = "\n" if text and not text.endswith("\n") else ""
    prefix += "hosts:\n" if hosts is None else "\n"
    return prefix + textwrap.indent("\n".join(blocks), " " * indent)


def match_hosts(existing: list[dict], entries: list[dict]) -> tuple[list[dict], list[tuple[int, dict]]]:
    """NPM hosts missing from the file, and (entry index, host) for those in it.

    Hosts that only partly overlap an entry are in neither; a warning is printed.
    """
    listed = {domain: index for index, entry in enumerate(entries) for domain in entry["domains"]}
    missing, matched = [], []
    for host in existing:
        domains = normalize("domain_names", host["domain_names"])
        shared = [d for d in domains if d in listed]
        if not shared:
            missing.append(host)
        elif entries[listed[shared[0]]]["domains"] == domains:
            matched.append((listed[shared[0]], host))
        else:
            err_console.print(
                f"[yellow]skipped[/yellow] {escape(', '.join(domains))} (id {host['id']}): the file already "
                f"lists {escape(', '.join(shared))} with a different set of domains."
            )
    return missing, matched


def import_hosts(path: Path, existing: list[dict], certs: list, lists: list, dry_run: bool, yes: bool) -> None:
    """Append the NPM hosts missing from the file to it. Never writes to NPM."""
    text = path.read_text() if path.is_file() else ""
    defaults, entries = parse_config(text, path)
    missing, _ = match_hosts(existing, entries)
    if not missing:
        console.print("Nothing to import.")
        return

    addition = entries_to_append(text, [host_to_entry(h, defaults, certs, lists) for h in missing])
    # Check the result before writing: the old entries must be intact, and
    # syncing the new ones must change nothing in NPM.
    try:
        _, after = parse_config(text + addition, path)
        added = after[len(entries):]
        plan = build_plan(added, existing, certs, lists, prune=False)
        valid = after[: len(entries)] == entries and len(plan.unchanged) == len(missing) and not plan.writes()
    except SyncError:
        valid = False
    if not valid:
        console.print(addition, markup=False)
        raise SyncError(
            f"The entries above can't be appended to {path} safely, so it was not changed. "
            "`hosts` must be the last key and a block list (not `[]`); fix that or paste them by hand."
        )

    console.print(addition.strip("\n"), markup=False)
    console.print()
    console.print(escape(f"{len(missing)} host(s) to add to {path}"))
    if dry_run:
        console.print("[dim]Dry run: nothing was written.[/dim]")
        return
    if not yes and not ask_to_apply():
        console.print("[yellow]Cancelled:[/yellow] nothing was written.")
        sys.exit(1)
    with path.open("a") as handle:
        handle.write(addition)
    for host in missing:
        console.print(f"[green]imported[/green] {escape(', '.join(host['domain_names']))} (id {host['id']})")


def entry_changes(host: dict[str, Any], entry: dict[str, Any], certs: list, lists: list) -> dict[str, Any]:
    """The YAML keys to set on a (merged) entry so that it says what NPM has."""
    desired_payload(entry, certs, lists)  # reject invalid values with a clear message
    base = {"forward_scheme": "http", **entry}
    return {
        key: value
        for key, value in host_to_entry(host, base, certs, lists).items()
        if key != "domains" and (key not in REQUIRED_KEYS or value != normalize(key, entry[key]))
    }


def node_end(node: yaml.Node) -> int:
    """Where a node's text ends, without the blank lines and comments after it."""
    if isinstance(node, yaml.CollectionNode) and not node.flow_style and node.value:
        last = node.value[-1]
        return node_end(last[1] if isinstance(last, tuple) else last)
    text = node.start_mark.buffer[node.start_mark.pointer:node.end_mark.pointer]
    return node.start_mark.index + len(text.rstrip())


def edit_entries(text: str, changes: dict[int, dict[str, Any]]) -> str:
    """Set keys on the entries with these indexes; all other text stays as it is."""
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    hosts = next(value for key, value in root.value if key.value == "hosts")
    edits: list[tuple[int, int, str]] = []
    for index, values in changes.items():
        node = hosts.value[index]
        present = {key.value: (key, value) for key, value in node.value}
        indent = " " * node.value[0][0].start_mark.column
        added = ""
        for name, new in values.items():
            dumped = yaml.dump({name: new}, Dumper=EntryDumper, allow_unicode=True, width=float("inf"))
            block = textwrap.indent(dumped.rstrip("\n"), indent)
            if name in present:
                key, value = present[name]
                edits.append((key.start_mark.index, node_end(value), block[len(indent):]))
            else:  # unset, or inherited from `defaults`
                added += "\n" + block
        if added:
            line_end = text.find("\n", node_end(node))
            line_end = len(text) if line_end < 0 else line_end
            edits.append((line_end, line_end, added))
    for start, end, new_text in sorted(edits, reverse=True):
        text = text[:start] + new_text + text[end:]
    return text


def import_all(path: Path, existing: list[dict], certs: list, lists: list, dry_run: bool, yes: bool) -> None:
    """Make the file say what NPM has, for every NPM host. Never writes to NPM."""
    text = path.read_text() if path.is_file() else ""
    defaults, entries = parse_config(text, path)
    missing, matched = match_hosts(existing, entries)
    npm_domains = {d.lower() for host in existing for d in host["domain_names"]}
    for entry in entries:
        if npm_domains.isdisjoint(entry["domains"]):
            console.print(f"[dim]kept {escape(', '.join(entry['domains']))}: only in the file[/dim]")

    found = {index: entry_changes(host, entries[index], certs, lists) for index, host in matched}
    changes = {index: values for index, values in found.items() if values}
    if not missing and not changes:
        console.print("Nothing to import.")
        return

    # Check the result before writing: the other entries must be intact, and
    # the changed and new ones must say exactly what NPM has.
    try:
        new_text = edit_entries(text, changes) if changes else text
        if missing:
            new_text += entries_to_append(new_text, [host_to_entry(h, defaults, certs, lists) for h in missing])
        new_defaults, after = parse_config(new_text, path)
        pairs = [*matched, *enumerate(missing, start=len(entries))]
        valid = (
            new_defaults == defaults
            and len(after) == len(entries) + len(missing)
            and all(after[i] == entry for i, entry in enumerate(entries) if i not in changes)
            and all(after[i]["domains"] == normalize("domain_names", host["domain_names"]) for i, host in pairs)
            and not any(entry_changes(host, after[i], certs, lists) for i, host in pairs)
        )
    except (SyncError, yaml.YAMLError):
        valid = False
    if not valid:
        raise SyncError(
            f"{path} can't be updated safely, so it was not changed. `hosts` must be the last key and a "
            "block list (not `[]`), with each host written as a block (not `{...}`)."
        )

    styles = {"+": "green", "-": "red", "@": "cyan"}
    diff = difflib.unified_diff(text.splitlines(), new_text.splitlines(), f"{path.name} (now)",
                                f"{path.name} (from NPM)", lineterm="")
    for line in diff:
        console.print(Text(line, style=styles.get(line[:1], "")))
    console.print()
    summary = f"{len(changes)} host(s) to update and {len(missing)} to add in {path}"
    console.print(escape(summary))
    if dry_run:
        console.print("[dim]Dry run: nothing was written.[/dim]")
        return
    if not yes and not ask_to_apply():
        console.print("[yellow]Cancelled:[/yellow] nothing was written.")
        sys.exit(1)
    path.write_text(new_text)
    console.print(f"[green]Updated[/green] {escape(str(path))}")


# ------------------------------------------------------------------------ CLI


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.option(
    "-f", "--file", "config_file", type=click.Path(path_type=Path), default=DEFAULT_FILE,
    show_default="proxy-hosts.yaml in nginx-proxy-manager/", help="Hosts file to apply.",
)
@click.option("--url", envvar="NPM_URL", default="http://localhost:81", show_default=True,
              help="NPM admin URL (env NPM_URL).")
@click.option("--identity", envvar="NPM_IDENTITY", help="NPM login email (env NPM_IDENTITY).")
@click.option("--secret", envvar="NPM_SECRET", help="NPM password (env NPM_SECRET).")
@click.option("-n", "--dry-run", is_flag=True, help="Show what would change; write nothing.")
@click.option("--check", is_flag=True,
              help="Compare the file with NPM and write nothing; exit with 3 if they differ.")
@click.option("--import", "do_import", is_flag=True,
              help="Add NPM proxy hosts missing from the file to it; NPM is not changed.")
@click.option("--import-all", "import_all_hosts", is_flag=True,
              help="Like --import, but also update the hosts already in the file with NPM's values.")
@click.option("--prune", is_flag=True, help="Also delete NPM proxy hosts that are not in the file.")
@click.option("-y", "--yes", is_flag=True, help="Apply without asking for confirmation.")
def main(config_file: Path, url: str, identity: str | None, secret: str | None,
         dry_run: bool, check: bool, do_import: bool, import_all_hosts: bool,
         prune: bool, yes: bool) -> None:
    """Create or update Nginx Proxy Manager proxy hosts from a YAML file."""
    if do_import + import_all_hosts + prune > 1:
        raise click.UsageError("Use only one of --import, --import-all and --prune.")
    if check and (do_import or import_all_hosts or prune or yes):
        raise click.UsageError("--check can't be used with --import, --import-all, --prune or --yes.")
    try:
        if not identity or not secret:
            raise SyncError("Set NPM_IDENTITY and NPM_SECRET (in .env) or pass --identity/--secret.")
        entries = [] if do_import or import_all_hosts else load_config(config_file)
        npm = Npm(url, identity, secret)
        existing = npm.get("/nginx/proxy-hosts")
        certs = npm.get("/nginx/certificates")
        lists = npm.get("/nginx/access-lists")
        if do_import:
            import_hosts(config_file, existing, certs, lists, dry_run, yes)
            return
        if import_all_hosts:
            import_all(config_file, existing, certs, lists, dry_run, yes)
            return
        # A check also reports the hosts only NPM has, which are the ones --prune would delete.
        plan = build_plan(entries, existing, certs, lists, prune=prune or check)

        show_plan(plan, check)
        if check:
            if plan.writes():
                count = len(plan.create) + len(changes_by_host(plan)) + len(plan.prune)
                hosts = "1 host differs" if count == 1 else f"{count} hosts differ"
                console.print(f"[yellow]{hosts} between the file and NPM.[/yellow]")
                sys.exit(EXIT_DIFFERENT)
            console.print("[green]The file and NPM match.[/green]")
            return
        if not plan.writes():
            console.print("Nothing to do.")
            return
        if dry_run:
            console.print("[dim]Dry run: nothing was written.[/dim]")
            return
        if not yes and not confirm_plan(plan, url):
            console.print("[yellow]Cancelled:[/yellow] nothing was written.")
            sys.exit(1)
        apply_plan(npm, plan)
    except SyncError as exc:
        err_console.print(f"[bold red]Error:[/bold red] {escape(str(exc))}")
        sys.exit(1)


if __name__ == "__main__":
    main()
