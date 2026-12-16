"""Gemini's SDK lets a transport error (httpx.ReadTimeout, httpx.ReadError ...)
through unwrapped. A real-time transcription used to treat one as final, and
the image was lost: five images in the Rende Morti run (2026-12-15). The
transcription call now retries a dropped connection like any other temporary
error, and a read timeout (which only arrives after 10 minutes) once."""

from __future__ import annotations

import httpx
import pytest

from customizable_transcriber import core


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(core.time, "sleep", lambda _seconds: None)


def _flaky(monkeypatch, errors):
    calls = {"n": 0}
    pending = list(errors)

    def fake_transcribe_image(*_args, **_kwargs):
        calls["n"] += 1
        if pending:
            raise pending.pop(0)
        return "real transcription text"

    monkeypatch.setattr(core, "transcribe_image", fake_transcribe_image)
    return calls


def _transcribe(progress=None):
    return core.transcribe_image_with_retry(
        client=object(), image_path=core.Path("Image (18).jpg"), system_prompt="sys",
        model="gemini-3.1-pro-preview", progress=progress,
    )


def test_read_error_is_retried(monkeypatch):
    calls = _flaky(monkeypatch, [httpx.ReadError("connection reset")] * 2)
    messages: list[str] = []
    assert _transcribe(messages.append) == "real transcription text"
    assert calls["n"] == 3
    assert any("retrying" in message for message in messages)


def test_read_error_gives_up_after_the_usual_retries(monkeypatch):
    calls = _flaky(monkeypatch, [httpx.ReadError("reset")] * (core.MAX_TRANSIENT_RETRIES + 1))
    with pytest.raises(httpx.ReadError):
        _transcribe()
    assert calls["n"] == core.MAX_TRANSIENT_RETRIES + 1


def test_read_timeout_is_retried_once(monkeypatch):
    calls = _flaky(monkeypatch, [httpx.ReadTimeout("timed out")])
    assert _transcribe() == "real transcription text"
    assert calls["n"] == 2


def test_read_timeout_gives_up_after_one_retry(monkeypatch):
    calls = _flaky(monkeypatch, [httpx.ReadTimeout("timed out")] * 3)
    with pytest.raises(httpx.ReadTimeout):
        _transcribe()
    assert calls["n"] == core.MAX_TIMEOUT_RETRIES + 1 == 2


def test_other_callers_still_do_not_retry_network_errors():
    # XLS Conversion and Translate handle a timeout themselves (Translate
    # splits the request in halves), so the default stays off.
    calls = {"n": 0}

    def call():
        calls["n"] += 1
        raise httpx.ReadTimeout("timed out")

    with pytest.raises(httpx.ReadTimeout):
        core._with_transient_retry(call)
    assert calls["n"] == 1


def test_non_network_errors_are_still_not_retried(monkeypatch):
    calls = _flaky(monkeypatch, [ValueError("bug")])
    with pytest.raises(ValueError):
        _transcribe()
    assert calls["n"] == 1


@pytest.mark.parametrize(
    "exc, wording",
    [
        (httpx.ReadTimeout("https://example.invalid/secret?key=abc"), "timed out (ReadTimeout)"),
        (httpx.ReadError("https://example.invalid/secret?key=abc"), "was dropped (ReadError)"),
        (httpx.RemoteProtocolError("https://example.invalid/secret?key=abc"), "was dropped (RemoteProtocolError)"),
    ],
)
def test_network_error_message_names_the_cause_without_the_raw_text(exc, wording):
    for include_original in (False, True):
        message = core.humanize_provider_error(exc, "gemini-3.1-pro-preview", include_original=include_original)
        assert message.startswith(f"The connection to Google AI {wording}")
        assert "not your API key or this app" in message
        assert "secret" not in message and "key=abc" not in message
