"""Reading and validating proxy-hosts.yaml."""

from pathlib import Path

import pytest
import sync_hosts
from sync_hosts import SyncError, load_config, parse_config

HOST = "forward_host: h, forward_port: 1"


def parse(text):
    return parse_config(text, Path("hosts.yaml"))


def test_defaults_are_merged_and_a_host_overrides_them():
    defaults, hosts = parse(f"""
defaults: {{ssl_forced: true, http2_support: true}}
hosts:
  - {{domains: a.test, {HOST}, ssl_forced: false}}
""")
    assert defaults == {"ssl_forced": True, "http2_support": True}
    assert hosts == [{"domains": ["a.test"], "forward_host": "h", "forward_port": 1,
                      "ssl_forced": False, "http2_support": True}]


def test_domains_are_normalized():
    _, hosts = parse(f"hosts: [{{domains: [B.test, ' a.test', b.TEST], {HOST}}}]")
    assert hosts[0]["domains"] == ["a.test", "b.test"]


def test_empty_file_has_no_hosts():
    assert parse("") == ({}, [])


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("hosts: [", "not valid YAML"),
        ("- a", "expected a mapping"),
        ("hosts: {a: 1}", "`hosts` a list"),
        ("defaults: [a]", "`defaults` must be a mapping"),
        ("hosts: [a]", r"hosts\[1\] must be a mapping"),
        ("hosts: [{domains: a.test}]", "missing forward_host, forward_port"),
        (f"hosts: [{{{HOST}}}]", "missing domains"),
        (f"hosts: [{{domains: [1], {HOST}}}]", "must be a domain or a list"),
        (f"hosts: [{{domains: a.test, {HOST}, ssl: true}}]", r"unknown key\(s\) ssl"),
        ("defaults: {domains: a.test}", r"defaults: unknown key\(s\) domains"),
        (f"hosts: [{{domains: a.test, {HOST}}}, {{domains: A.test, {HOST}}}]", "listed in both"),
    ],
)
def test_invalid_files_are_rejected(text, message):
    with pytest.raises(SyncError, match=message):
        parse(text)


def test_missing_file_points_to_the_template(tmp_path):
    with pytest.raises(SyncError, match="Copy proxy-hosts.example.yaml"):
        load_config(tmp_path / "none.yaml")


def test_default_file_is_in_the_component_folder():
    assert sync_hosts.DEFAULT_FILE == Path(__file__).resolve().parent.parent / "proxy-hosts.yaml"


def test_the_example_file_is_valid():
    assert load_config(sync_hosts.DEFAULT_FILE.with_name("proxy-hosts.example.yaml"))
