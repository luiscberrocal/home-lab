"""--provider ollama: OllamaRecognizer against a fake Ollama server (no network)."""

from __future__ import annotations

import base64
from pathlib import Path

import click
import httpx
import pytest

import import_photos
from conftest import OLLAMA_URL, FakeGemini, FakeHomebox, FakeOllama
from test_import_photos import count


def recognizer(model: str = "qwen3-vl:8b-instruct") -> import_photos.OllamaRecognizer:
    return import_photos.OllamaRecognizer(OLLAMA_URL + "/", model)


def identify(model: str = "qwen3-vl:8b-instruct") -> import_photos.Proposal:
    return recognizer(model).identify(b"\xff\xd8jpeg", "Garage/Shelf 2", ["Garden", "Tools"])


# ---------------------------------------------------------------------------
# The recognizer
# ---------------------------------------------------------------------------


def test_sends_photo_prompt_and_schema(ollama: FakeOllama):
    ollama.answers = [import_photos.Proposal(name="Rake", quantity=2, tags=["Garden"])]

    proposal = identify()

    assert (proposal.name, proposal.quantity, proposal.tags) == ("Rake", 2, ["Garden"])
    [chat] = ollama.chats
    assert chat["model"] == "qwen3-vl:8b-instruct"
    assert chat["stream"] is False
    assert chat["format"] == import_photos.Proposal.model_json_schema()
    [message] = chat["messages"]
    assert base64.b64decode(message["images"][0]) == b"\xff\xd8jpeg"
    assert "Garage/Shelf 2" in message["content"]
    assert "['Garden', 'Tools']" in message["content"]


def test_bad_json_is_asked_again_once(ollama: FakeOllama):
    ollama.answers = ["not json", import_photos.Proposal(name="Saw")]

    assert identify().name == "Saw"
    assert len(ollama.chats) == 2


def test_bad_json_twice_stops(ollama: FakeOllama):
    ollama.answers = ["not json", '{"description": "no name"}']

    with pytest.raises(click.ClickException, match="no usable answer"):
        identify()
    assert len(ollama.chats) == 2


def test_missing_model_says_how_to_pull_it(ollama: FakeOllama):
    with pytest.raises(click.ClickException, match="just pull llava:7b"):
        identify("llava:7b")


def test_server_error_is_reported(ollama: FakeOllama):
    ollama.answers = [500]

    with pytest.raises(click.ClickException, match="Ollama error 500: model runner"):
        identify()
    assert len(ollama.chats) == 1


def test_timeout_suggests_a_smaller_model(ollama: FakeOllama):
    ollama.answers = [httpx.ReadTimeout("timed out")]

    with pytest.raises(click.ClickException, match="smaller model"):
        identify()
    assert len(ollama.chats) == 1  # no retry: it would only wait as long again


def test_check_accepts_a_model_named_without_tag(ollama: FakeOllama):
    ollama.models = ["gemma3:latest"]

    recognizer("gemma3").check()


def test_check_lists_the_pulled_models(ollama: FakeOllama):
    with pytest.raises(click.ClickException, match=r"pulled: gemma3:4b, qwen3-vl:8b-instruct"):
        recognizer("llava:7b").check()


def test_check_says_where_it_looked_when_down(ollama: FakeOllama):
    ollama.down = True

    with pytest.raises(click.ClickException, match=r"can't reach Ollama at http://ollama.test \(OLLAMA_URL\)"):
        recognizer().check()


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


def test_provider_ollama_creates_items_without_a_gemini_key(run, homebox: FakeHomebox, ollama: FakeOllama,
                                                            photos: Path):
    ollama.answers = [import_photos.Proposal(name="Hedge trimmer"), import_photos.Proposal(name="Rake")]

    result = run(str(photos), "-l", "Garage", "--provider", "ollama", "--yes")

    assert result.code == 0, result.out
    assert count(result.out, "Created") == 2
    assert sorted(item["name"] for item in homebox.items.values()) == ["Hedge trimmer", "Rake"]
    assert "Ollama qwen3-vl:8b-instruct at http://ollama.test" in result.out
    # The photo sent is the one uploaded.
    item = next(i for i in homebox.items.values() if i["name"] == "Rake")
    assert base64.b64decode(ollama.chats[1]["messages"][0]["images"][0]) == homebox.uploads[item["id"]][0]


def test_provider_and_model_come_from_env(run, ollama: FakeOllama, photos: Path, monkeypatch):
    monkeypatch.setenv("HOMEBOX_IMPORT_PROVIDER", "Ollama")
    monkeypatch.setenv("OLLAMA_MODEL", "gemma3:4b")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-ignored")

    result = run(str(photos), "-l", "Garage", "--yes", "--dry-run")
    assert result.code == 0, result.out
    assert {chat["model"] for chat in ollama.chats} == {"gemma3:4b"}

    ollama.chats.clear()
    run(str(photos), "-l", "Garage", "--yes", "--dry-run", "--model", "qwen3-vl:8b-instruct")
    assert {chat["model"] for chat in ollama.chats} == {"qwen3-vl:8b-instruct"}


def test_option_beats_env_provider(run, gemini: FakeGemini, ollama: FakeOllama, photos: Path, monkeypatch):
    monkeypatch.setenv("HOMEBOX_IMPORT_PROVIDER", "ollama")

    result = run(str(photos), "-l", "Garage", "--yes", "--dry-run", "--provider", "gemini")

    assert result.code == 0, result.out
    assert len(gemini.calls) == 2 and not ollama.chats
    assert gemini.model == import_photos.DEFAULT_MODEL


def test_unknown_provider_in_env_is_an_error(run, photos: Path, monkeypatch):
    monkeypatch.setenv("HOMEBOX_IMPORT_PROVIDER", "openai")

    result = run(str(photos), "-l", "Garage", "--yes")

    assert result.code == 1
    assert "HOMEBOX_IMPORT_PROVIDER is 'openai'" in result.out


def test_missing_model_stops_before_anything_is_created(run, homebox: FakeHomebox, ollama: FakeOllama,
                                                        photos: Path):
    result = run(str(photos), "-l", "Garage", "--provider", "ollama", "--model", "llava:7b", "--yes")

    assert result.code == 1
    assert "just pull llava:7b" in result.out
    assert not homebox.items and not ollama.chats


def test_ollama_down_stops_before_anything_is_created(run, homebox: FakeHomebox, ollama: FakeOllama,
                                                      photos: Path):
    ollama.down = True

    result = run(str(photos), "-l", "Garage", "--provider", "ollama", "--yes")

    assert result.code == 1
    assert "can't reach Ollama" in result.out
    assert not homebox.items


def test_nothing_new_needs_no_ollama(run, ollama: FakeOllama, photos: Path):
    run(str(photos), "-l", "Garage", "--no-ai", "--yes")
    ollama.down = True

    result = run(str(photos), "-l", "Garage", "--provider", "ollama", "--yes")

    assert result.code == 0, result.out
    assert "Nothing to import" in result.out
