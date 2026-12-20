"""Options, login and API errors."""

import httpx
import pytest


@pytest.mark.parametrize(
    "flags",
    [
        ("--import", "--prune"), ("--import-all", "--prune"), ("--import", "--import-all"),
        ("--check", "--import"), ("--check", "--import-all"), ("--check", "--prune"), ("--check", "--yes"),
    ],
    ids=" ".join,
)
def test_conflicting_flags_are_usage_errors(run, flags):
    result = run(*flags)
    assert result.code == 2
    assert "Usage:" in result.err


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help_lists_every_flag(run, flag):
    result = run(flag)
    assert result.code == 0
    for option in ("--file", "--url", "--identity", "--secret", "--dry-run", "--check", "--import ",
                   "--import-all", "--prune", "--yes"):
        assert option in result.out


@pytest.mark.parametrize("variable", ["NPM_IDENTITY", "NPM_SECRET"])
def test_credentials_are_required(run, monkeypatch, variable):
    monkeypatch.delenv(variable)
    result = run("--check")
    assert result.code == 1
    assert "Set NPM_IDENTITY and NPM_SECRET" in result.err


def test_wrong_password(run, hosts_file):
    hosts_file.write_text("hosts: []")
    result = run("--check", "--secret", "wrong")
    assert result.code == 1
    assert "Login to http://npm.test:81" in result.err and "Invalid email or password" in result.err


def test_two_factor_user_is_rejected(npm, run, hosts_file):
    npm.requires_2fa = True
    hosts_file.write_text("hosts: []")
    result = run("--check")
    assert result.code == 1
    assert "two-factor authentication" in result.err


def test_missing_file(run):
    result = run("--check")
    assert result.code == 1
    assert "not found" in result.err


def test_npm_unreachable(npm, run, hosts_file, monkeypatch):
    def refuse(request):
        raise httpx.ConnectError("Connection refused")

    monkeypatch.setattr(npm, "handle", refuse)
    hosts_file.write_text("hosts: []")
    result = run("--check")
    assert result.code == 1
    assert "Connection refused" in result.err


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(400, json={"error": {"message": "domain in use"}}), "returned 400: domain in use"),
        (httpx.Response(502, text="Bad Gateway"), "returned 502: Bad Gateway"),
    ],
    ids=["json", "text"],
)
def test_failed_write_shows_npms_message(npm, run, hosts_file, monkeypatch, response, message):
    handle = npm.handle
    monkeypatch.setattr(
        npm, "handle", lambda request: response if request.url.path == "/api/nginx/proxy-hosts"
        and request.method == "POST" else handle(request)
    )
    hosts_file.write_text("hosts: [{domains: a.test, forward_host: h, forward_port: 1}]")
    result = run("--yes")
    assert result.code == 1
    assert message in result.err
