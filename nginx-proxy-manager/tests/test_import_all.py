"""--import-all: make the file say what NPM has."""

import pytest
import yaml

TEXT = """\
defaults:
  ssl_forced: true
  certificate: Wildcard
hosts:
  # first
  - domains: a.test  # one
    forward_host: "10.0.0.9"  # two
    forward_port: 80  # three

  # second
  - domains: [b.test]
    forward_host: 10.0.0.1
    forward_port: 80
"""


@pytest.fixture(autouse=True)
def never_writes_to_npm(npm):
    yield
    assert npm.writes == []


@pytest.fixture
def two_hosts(npm, hosts_file):
    """NPM and the file differ only in the address of a.test."""
    for domain in ("a.test", "b.test"):
        npm.add(domain, ssl_forced=True, certificate_id=1)
    hosts_file.write_text(TEXT)


def test_updates_values_and_keeps_everything_else(two_hosts, run, hosts_file):
    result = run("--import-all", "--yes")
    assert result.code == 0
    assert '-    forward_host: "10.0.0.9"' in result.out and "+    forward_host: 10.0.0.1" in result.out
    assert hosts_file.read_text() == TEXT.replace('"10.0.0.9"', "10.0.0.1")
    assert run("--check").code == 0


def test_second_run_has_nothing_to_import(two_hosts, run):
    run("--import-all", "--yes")
    assert "Nothing to import." in run("--import-all").out


def test_values_from_defaults_are_set_on_the_host(two_hosts, npm, run, hosts_file):
    npm.host("b.test").update(ssl_forced=False, certificate_id=0, access_list_id=5, enabled=False, hsts_enabled=True)
    run("--import-all", "--yes")
    data = yaml.safe_load(hosts_file.read_text())
    assert data["defaults"] == {"ssl_forced": True, "certificate": "Wildcard"}
    assert data["hosts"][1] == {
        "domains": ["b.test"], "forward_host": "10.0.0.1", "forward_port": 80, "ssl_forced": False,
        "certificate": "none", "access_list": "Family", "enabled": False, "hsts_enabled": True,
    }
    assert run("--check").code == 0


def test_multi_line_values(npm, run, hosts_file):
    npm.add("a.test", advanced_config="new one;\nnew two;\n", locations=[{"id": 1, "path": "/new", "forward_port": 2}])
    hosts_file.write_text("""\
hosts:
  - domains: a.test
    advanced_config: |
      old;
      older;
    # about locations
    locations:
      - path: /old
        forward_port: 1
    # about the target
    forward_host: 10.0.0.1
    forward_port: 80
""")
    assert run("--import-all", "--yes").code == 0
    text = hosts_file.read_text()
    assert "# about locations" in text and "# about the target" in text
    host = yaml.safe_load(text)["hosts"][0]
    assert host["advanced_config"] == "new one;\nnew two;\n"
    assert host["locations"] == [{"path": "/new", "forward_port": 2}]


def test_adds_missing_hosts_and_keeps_file_only_ones(two_hosts, npm, run, hosts_file):
    npm.hosts.remove(npm.host("b.test"))
    npm.add("c.test")
    result = run("--import-all", "--yes")
    assert "kept b.test: only in the file" in result.out
    assert "1 host(s) to update and 1 to add" in result.out
    hosts = yaml.safe_load(hosts_file.read_text())["hosts"]
    assert [h["domains"] for h in hosts] == ["a.test", ["b.test"], "c.test"]


def test_creates_the_file(npm, run, hosts_file):
    npm.add("a.test")
    assert run("--import-all", "--yes").code == 0
    assert run("--check").code == 0


def test_partial_overlap_is_skipped(two_hosts, npm, run, hosts_file):
    npm.host("b.test")["domain_names"].append("c.test")
    result = run("--import-all", "--yes")
    assert result.code == 0
    assert "skipped b.test, c.test" in result.err
    assert hosts_file.read_text() == TEXT.replace('"10.0.0.9"', "10.0.0.1")


def test_refuses_an_entry_it_cannot_edit(npm, run, hosts_file):
    npm.add("a.test", hsts_enabled=True)
    text = "hosts:\n  - {domains: a.test, forward_host: 10.0.0.1, forward_port: 80}\n"
    hosts_file.write_text(text)
    result = run("--import-all", "--yes")
    assert (result.code, hosts_file.read_text()) == (1, text)
    assert "can't be updated safely" in result.err


def test_dry_run(two_hosts, run, hosts_file):
    result = run("--import-all", "--dry-run", "--yes")
    assert (result.code, hosts_file.read_text()) == (0, TEXT)
    assert "+    forward_host: 10.0.0.1" in result.out and "Dry run" in result.out


@pytest.mark.parametrize(
    ("answer", "code", "written"),
    [("y\n", 0, True), ("n\n", 1, False), ("\n", 1, False), (None, 1, False)],
    ids=["yes", "no", "enter", "no terminal"],
)
def test_prompt(two_hosts, run, hosts_file, answer, code, written):
    result = run("--import-all", answer=answer)
    assert result.code == code
    assert "+    forward_host: 10.0.0.1" in result.out  # shown before asking
    assert (hosts_file.read_text() != TEXT) is written
