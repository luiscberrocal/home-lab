"""The default mode: apply the file to NPM. Also --dry-run, --prune and --yes."""

import pytest

A = "hosts:\n  - {domains: a.test, forward_host: 10.0.0.1, forward_port: 80%s}\n"


def test_creates_a_missing_host(npm, run, hosts_file):
    hosts_file.write_text(A % ", certificate: Wildcard, ssl_forced: true")
    result = run("--yes")
    assert result.code == 0
    assert "+ create" in result.out and "created a.test (id 1)" in result.out
    assert npm.writes == [("POST", "/nginx/proxy-hosts", {
        "domain_names": ["a.test"], "forward_scheme": "http", "forward_host": "10.0.0.1",
        "forward_port": 80, "certificate_id": 1, "ssl_forced": True})]


def test_creates_a_disabled_host(npm, run, hosts_file):
    hosts_file.write_text(A % ", enabled: false")
    result = run("--yes")
    assert "(disabled)" in result.out
    assert npm.host("a.test")["enabled"] is False


def test_updates_only_the_fields_that_differ(npm, run, hosts_file):
    npm.add("a.test", forward_host="10.0.0.9", advanced_config="from the UI")
    hosts_file.write_text(A % "")
    result = run("--yes")
    assert result.code == 0
    assert "forward_host: '10.0.0.9' → '10.0.0.1'" in result.out
    assert npm.writes == [("PUT", "/nginx/proxy-hosts/1", {"forward_host": "10.0.0.1"})]
    assert npm.host("a.test")["advanced_config"] == "from the UI"


@pytest.mark.parametrize(("in_npm", "in_file", "action"), [(True, "false", "disable"), (False, "true", "enable")])
def test_enables_and_disables(npm, run, hosts_file, in_npm, in_file, action):
    npm.add("a.test", enabled=in_npm)
    hosts_file.write_text(A % f", enabled: {in_file}")
    assert run("--yes").code == 0
    assert npm.writes == [("POST", f"/nginx/proxy-hosts/1/{action}", None)]


def test_a_second_run_has_nothing_to_do(npm, run, hosts_file):
    hosts_file.write_text(A % ", certificate: Wildcard, locations: [{path: /x, forward_port: 1}]")
    run("--yes")
    npm.writes.clear()
    result = run()
    assert (result.code, npm.writes) == (0, [])
    assert "= unchanged a.test" in result.out and "Nothing to do." in result.out


def test_unlisted_hosts_are_kept_without_prune(npm, run, hosts_file):
    npm.add("a.test")
    npm.add("extra.test")
    hosts_file.write_text(A % "")
    assert "Nothing to do." in run("--yes").out
    assert npm.writes == []


def test_prune_deletes_unlisted_hosts(npm, run, hosts_file):
    npm.add("a.test")
    npm.add("extra.test")
    hosts_file.write_text(A % "")
    result = run("--prune", "--yes")
    assert "- delete" in result.out and "deleted extra.test (id 2)" in result.out
    assert npm.writes == [("DELETE", "/nginx/proxy-hosts/2", None)]


def test_partial_domain_overlap_is_an_error(npm, run, hosts_file):
    npm.add("a.test", "b.test")
    hosts_file.write_text(A % "")
    result = run("--yes")
    assert (result.code, npm.writes) == (1, [])
    assert "only partly matches a.test" in result.err


def test_entry_spread_over_several_hosts_is_an_error(npm, run, hosts_file):
    npm.add("a.test")
    npm.add("b.test")
    hosts_file.write_text("hosts: [{domains: [a.test, b.test], forward_host: h, forward_port: 1}]")
    result = run("--yes")
    assert (result.code, npm.writes) == (1, [])
    assert "spread over NPM hosts [1, 2]" in result.err


def test_dry_run_writes_nothing(npm, run, hosts_file):
    npm.add("extra.test")
    hosts_file.write_text(A % "")
    result = run("--dry-run", "--prune", "--yes")
    assert (result.code, npm.writes) == (0, [])
    assert "+ create" in result.out and "- delete" in result.out
    assert "Dry run: nothing was written." in result.out


def test_prompt_yes_applies(npm, run, hosts_file):
    hosts_file.write_text(A % "")
    result = run(answer="y\n")
    assert result.code == 0
    assert "1 host to create" in result.out and "http://npm.test:81" in result.out
    assert len(npm.writes) == 1


@pytest.mark.parametrize("answer", ["n\n", "\n", ""], ids=["no", "enter", "eof"])
def test_prompt_anything_else_cancels(npm, run, hosts_file, answer):
    hosts_file.write_text(A % "")
    result = run(answer=answer)
    assert (result.code, npm.writes) == (1, [])
    assert "Cancelled: nothing was written." in result.out


def test_without_a_terminal_yes_is_required(npm, run, hosts_file):
    hosts_file.write_text(A % "")
    result = run()
    assert (result.code, npm.writes) == (1, [])
    assert "Pass --yes" in result.err


def test_legend_explains_the_plan_colors(npm, run, hosts_file):
    npm.add("a.test", forward_port=81)
    hosts_file.write_text(A % "")
    out = run("--dry-run").out
    assert "green = will be created, yellow = will be changed, red = will be deleted" in out
    assert "red = current value, green = new value" in out
