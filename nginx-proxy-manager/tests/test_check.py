"""--check: compare the file with NPM and write nothing."""

import pytest

A = "hosts:\n  - {domains: a.test, forward_host: 10.0.0.1, forward_port: 80}\n"


@pytest.fixture(autouse=True)
def writes_nothing(npm, hosts_file):
    hosts_file.write_text(A)
    yield
    assert npm.writes == []
    assert hosts_file.read_text() == A


def test_match_exits_0(npm, run):
    npm.add("a.test")
    result = run("--check")
    assert result.code == 0
    assert "The file and NPM match." in result.out
    assert "Hosts:" not in result.out  # no table, so no legend


def test_fields_the_file_does_not_set_are_ignored(npm, run):
    npm.add("a.test", hsts_enabled=True)
    assert run("--check").code == 0


def test_changed_field_exits_3(npm, run):
    npm.add("a.test", forward_port=81)
    result = run("--check")
    assert result.code == 3
    assert "~ differs" in result.out and "forward_port: 81 → 80" in result.out
    assert "1 host differs between" in result.out
    assert "red = NPM's value, green = the file's value" in result.out


def test_hosts_on_one_side_exit_3(npm, run):
    npm.add("extra.test")
    result = run("--check")
    assert result.code == 3
    assert "+ only in file" in result.out and "- only in NPM" in result.out
    assert "2 hosts differ between" in result.out
    assert "green = only in the file, yellow = in both, but different, red = only in NPM" in result.out
    assert "Values:" not in result.out  # no changed values to explain


def test_errors_exit_1(npm, run):
    npm.add("a.test", "b.test")
    assert run("--check").code == 1
