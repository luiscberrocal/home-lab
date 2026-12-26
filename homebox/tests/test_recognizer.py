"""import_photos.Recognizer, the Gemini adapter, with a fake google-genai client (no network)."""

from __future__ import annotations

from types import SimpleNamespace

import click
import httpx
import pytest
from google import genai
from google.genai import errors

import import_photos


class FakeModels:
    def __init__(self, responses: list) -> None:
        self.responses = responses
        self.requests: list[dict] = []

    def generate_content(self, **request):
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch):
    """Make Recognizer use a fake genai.Client whose answers the test sets."""
    fake = SimpleNamespace(models=FakeModels([]), api_key=None)

    def make(api_key: str, http_options=None):
        fake.api_key = api_key
        return fake

    monkeypatch.setattr(genai, "Client", make)
    monkeypatch.setattr(import_photos.time, "sleep", lambda seconds: None)
    return fake


def api_error(code: int) -> errors.APIError:
    cls = errors.ClientError if code < 500 else errors.ServerError
    return cls(code, {"error": {"code": code, "message": f"error {code}", "status": "X"}})


def identify() -> import_photos.Proposal:
    recognizer = import_photos.Recognizer("key-123", "gemini-test")
    return recognizer.identify(b"\xff\xd8jpeg", "Garage/Shelf 2", ["Garden", "Tools"])


def test_sends_photo_location_tags_and_schema(client):
    client.models.responses = [SimpleNamespace(parsed=import_photos.Proposal(name="Rake"), text="")]

    assert identify().name == "Rake"

    assert client.api_key == "key-123"
    [request] = client.models.requests
    assert request["model"] == "gemini-test"
    part, prompt = request["contents"]
    assert (part.inline_data.data, part.inline_data.mime_type) == (b"\xff\xd8jpeg", "image/jpeg")
    assert "Garage/Shelf 2" in prompt and "['Garden', 'Tools']" in prompt
    assert request["config"].response_schema is import_photos.Proposal
    assert request["config"].response_mime_type == "application/json"


def test_parses_json_text_when_sdk_did_not(client):
    client.models.responses = [SimpleNamespace(parsed=None, text='{"name": "Hose", "quantity": 2}')]

    proposal = identify()

    assert (proposal.name, proposal.quantity, proposal.tags) == ("Hose", 2, [])


def test_retries_rate_limits_and_server_errors(client):
    client.models.responses = [api_error(429), api_error(503),
                               SimpleNamespace(parsed=import_photos.Proposal(name="Saw"), text="")]

    assert identify().name == "Saw"
    assert len(client.models.requests) == 3


def test_retries_deadline_expired(client):
    client.models.responses = [api_error(504),
                               SimpleNamespace(parsed=import_photos.Proposal(name="Cable"), text="")]

    assert identify().name == "Cable"
    assert len(client.models.requests) == 2


def test_quota_still_exhausted_after_retries(client):
    client.models.responses = [api_error(429)] * 4

    with pytest.raises(import_photos.QuotaError):
        identify()
    assert len(client.models.requests) == 4


def test_other_errors_are_not_retried(client):
    client.models.responses = [api_error(400)]

    with pytest.raises(click.ClickException, match="Gemini error 400"):
        identify()
    assert len(client.models.requests) == 1


def test_unknown_model_lists_the_ones_this_key_has(client):
    client.models.responses = [api_error(404)]
    client.models.list = lambda: [
        SimpleNamespace(name="models/gemini-9-flash", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-9-flash-image", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-9-pro", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/embed-flash", supported_actions=["embedContent"]),
    ]

    with pytest.raises(click.ClickException, match=r"no model 'gemini-test'.*one of: gemini-9-flash$"):
        identify()


def test_timeouts_are_retried_then_reported(client):
    client.models.responses = [httpx.ReadTimeout("slow")] * 4

    with pytest.raises(click.ClickException, match="Gemini did not answer"):
        identify()
    assert len(client.models.requests) == 4


def test_client_has_a_timeout(client, monkeypatch):
    seen = {}
    monkeypatch.setattr(genai, "Client", lambda api_key, http_options: seen.update(opts=http_options) or client)

    import_photos.Recognizer("k", "m")

    assert seen["opts"].timeout == import_photos.GEMINI_TIMEOUT_MS
