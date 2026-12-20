"""--import: add the NPM hosts missing from the file to it."""

import pytest
import yaml

TEXT = """\
# my hosts
defaults:
  ssl_forced: true
  certificate: Wildcard
hosts:
  - domains: a.test  # mine
    forward_host: changed-here
    forward_port: 80
"""


@pytest.fixture(autouse=True)
def never_writes_to_npm(npm):
    npm.add("a.test")
    yield
    assert npm.writes == []


def imported(hosts_file):
    return yaml.safe_load(hosts_file.read_text())["hosts"][-1]


def test_appends_missing_hosts_and_keeps_the_rest(npm, run, hosts_file):
    npm.add("b.test", ssl_forced=True, certificate_id=1)
    hosts_file.write_text(TEXT)
    result = run("--import", "--yes")
    assert result.code == 0
    assert "1 host(s) to add" in result.out and "imported b.test (id 2)" in result.out
    assert hosts_file.read_text().startswith(TEXT)
    # What `defaults` already say is left out; the scheme is not in them.
    assert imported(hosts_file) == {"domains": "b.test", "forward_scheme": "http",
                                    "forward_host": "10.0.0.1", "forward_port": 80}


def test_writes_out_what_differs_from_defaults(npm, run, hosts_file):
    npm.add("b.test", "c.test", certificate_id=2, access_list_id=5, enabled=False,
            advanced_config="one;\ntwo;\n", locations=[{"id": 8, "path": "/x", "forward_port": 1}])
    hosts_file.write_text(TEXT)
    run("--import", "--yes")
    assert imported(hosts_file) == {
        "domains": ["b.test", "c.test"], "forward_scheme": "http", "forward_host": "10.0.0.1", "forward_port": 80,
        "advanced_config": "one;\ntwo;\n", "ssl_forced": False, "locations": [{"path": "/x", "forward_port": 1}],
        "certificate": "Other", "access_list": "Family", "enabled": False,
    }
    assert "advanced_config: |" in hosts_file.read_text()


def test_ambiguous_certificate_name_is_written_as_id(npm, run, hosts_file):
    npm.certs.append({"id": 3, "nice_name": "Other", "domain_names": ["other.test"]})
    npm.add("b.test", certificate_id=3)
    hosts_file.write_text(TEXT)
    run("--import", "--yes")
    assert imported(hosts_file)["certificate"] == 3


def test_creates_the_file(npm, run, hosts_file):
    assert run("--import", "--yes").code == 0
    assert imported(hosts_file)["domains"] == "a.test"
    assert run("--check").code == 0


def test_nothing_to_import(run, hosts_file):
    hosts_file.write_text(TEXT)
    result = run("--import")
    assert (result.code, hosts_file.read_text()) == (0, TEXT)
    assert "Nothing to import." in result.out


def test_partial_overlap_is_skipped(npm, run, hosts_file):
    npm.hosts[0]["domain_names"] = ["a.test", "b.test"]
    hosts_file.write_text(TEXT)
    result = run("--import", "--yes")
    assert (result.code, hosts_file.read_text()) == (0, TEXT)
    assert "skipped a.test, b.test (id 1)" in result.err


@pytest.mark.parametrize("text", ["hosts: []\n", TEXT + "defaults: {}\n"], ids=["flow list", "hosts not last"])
def test_refuses_a_file_it_cannot_append_to(npm, run, hosts_file, text):
    npm.add("b.test")
    hosts_file.write_text(text)
    result = run("--import", "--yes")
    assert (result.code, hosts_file.read_text()) == (1, text)
    assert "so it was not changed" in result.err


def test_dry_run(npm, run, hosts_file):
    npm.add("b.test")
    hosts_file.write_text(TEXT)
    result = run("--import", "--dry-run", "--yes")
    assert (result.code, hosts_file.read_text()) == (0, TEXT)
    assert "- domains: b.test" in result.out and "Dry run" in result.out


@pytest.mark.parametrize(
    ("answer", "code", "written"),
    [("y\n", 0, True), ("n\n", 1, False), ("\n", 1, False), (None, 1, False)],
    ids=["yes", "no", "enter", "no terminal"],
)
def test_prompt(npm, run, hosts_file, answer, code, written):
    npm.add("b.test")
    hosts_file.write_text(TEXT)
    result = run("--import", answer=answer)
    assert result.code == code
    assert "- domains: b.test" in result.out  # shown before asking
    assert (hosts_file.read_text() != TEXT) is written
