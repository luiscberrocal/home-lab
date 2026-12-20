"""Turning certificate and access list names into ids, and comparing values."""

import pytest
from sync_hosts import SyncError, desired_payload, normalize, resolve_access_list, resolve_certificate


@pytest.mark.parametrize(
    ("value", "expected"),
    [("wildcard", 1), ("*.example.com", 1), ("EXAMPLE.com", 1), ("Other", 2), (2, 2), (0, 0), ("none", 0), (None, 0)],
)
def test_certificate(npm, value, expected):
    assert resolve_certificate(value, npm.certs) == expected


@pytest.mark.parametrize(
    ("value", "message"),
    [("missing", "No certificate 'missing'"), (9, "no certificate has id 9"), (True, "not a certificate id")],
)
def test_certificate_errors(npm, value, message):
    with pytest.raises(SyncError, match=message):
        resolve_certificate(value, npm.certs)


def test_ambiguous_certificate_asks_for_the_id(npm):
    npm.certs.append({"id": 3, "nice_name": "Renewed", "domain_names": ["*.example.com"]})
    with pytest.raises(SyncError, match=r"matches several entries \(ids \[1, 3\]\); use the id"):
        resolve_certificate("*.example.com", npm.certs)


@pytest.mark.parametrize(("value", "expected"), [("family", 5), (5, 5), ("none", 0), ("public", 0), (None, 0)])
def test_access_list(npm, value, expected):
    assert resolve_access_list(value, npm.lists) == expected


@pytest.mark.parametrize(
    ("value", "message"),
    [("missing", "No access list 'missing'"), (9, "no access list has id 9"), (False, "not an access list id")],
)
def test_access_list_errors(npm, value, message):
    with pytest.raises(SyncError, match=message):
        resolve_access_list(value, npm.lists)


def test_payload_has_only_the_fields_that_are_set(npm):
    entry = {"domains": ["a.test"], "forward_host": "h", "forward_port": "8080",
             "certificate": "Wildcard", "access_list": "Family", "enabled": True}
    assert desired_payload(entry, npm.certs, npm.lists) == {
        "domain_names": ["a.test"], "forward_host": "h", "forward_port": 8080,
        "certificate_id": 1, "access_list_id": 5,
    }


@pytest.mark.parametrize(
    ("field", "message"),
    [({"forward_port": "http"}, "forward_port must be a number"), ({"ssl_forced": "yes"}, "must be true or false")],
)
def test_payload_errors(npm, field, message):
    with pytest.raises(SyncError, match=message):
        desired_payload({"domains": ["a.test"], "forward_host": "h", "forward_port": 1, **field}, npm.certs, npm.lists)


@pytest.mark.parametrize(
    ("key", "api", "file"),
    [
        ("ssl_forced", 1, True),
        ("domain_names", ["B.test", "a.test"], ["a.test", "b.test"]),
        ("forward_port", "80", 80),
        ("access_list_id", None, 0),
        ("advanced_config", None, ""),
        ("locations", [{"id": 3, "path": "/a"}], [{"path": "/a"}]),
        ("locations", None, []),
    ],
)
def test_equal_values_normalize_to_the_same(key, api, file):
    assert normalize(key, api) == normalize(key, file)
