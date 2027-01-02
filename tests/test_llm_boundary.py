"""LLM boundary failure paths: llm.failed compensation and Anthropic salvage.

The Anthropic client is faked at the module boundary — no network, no key.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from sabnyx import ledger, llm
from sabnyx.schemas import HealthProbe


class _FakeStream:
    def __init__(self, response: object) -> None:
        self._response = response

    def __enter__(self) -> _FakeStream:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def get_final_message(self) -> object:
        return self._response


class _FakeAnthropic:
    """Stands in for anthropic.Anthropic: returns one canned Message via stream()."""

    last_timeout: object = None
    last_params: dict | None = None

    def __init__(self, raw_text: str, stop_reason: str = "end_turn", timeout: object = None):
        type(self).last_timeout = timeout
        response = SimpleNamespace(
            content=[SimpleNamespace(type="text", text=raw_text)],
            stop_reason=stop_reason,
            usage=SimpleNamespace(input_tokens=7, output_tokens=3),
        )

        def _stream(**params):
            type(self).last_params = params
            return _FakeStream(response)

        self.messages = SimpleNamespace(stream=_stream)

    @classmethod
    def install(cls, monkeypatch, raw_text: str, stop_reason: str = "end_turn"):
        cls.last_timeout = None
        cls.last_params = None
        monkeypatch.setattr(
            "anthropic.Anthropic",
            lambda timeout=None: cls(raw_text, stop_reason, timeout=timeout),
        )


def _call_anthropic(output_format=HealthProbe):
    return llm._call_anthropic(
        model="claude-haiku-4-5",
        role="fast",
        task_system="t",
        user="u",
        output_format=output_format,
        max_tokens=200,
        purpose="test",
    )


# -- m5: a failed call leaves a compensating llm.failed action --------------------


def test_failed_call_appends_llm_failed_event(tmp_vault, monkeypatch):
    monkeypatch.setenv("SABNYX_LLM_PROVIDER", "moonshot")

    def boom(**kwargs):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(llm, "_call_openai_compatible", boom)
    with pytest.raises(RuntimeError, match="provider exploded"):
        llm.parse_structured(
            task_system="t",
            user="u",
            output_format=HealthProbe,
            role="fast",
            actor="pytest",
            purpose="test:failure",
        )
    events = list(ledger.replay())
    assert [e.kind for e in events] == ["llm.requested", "llm.failed"]
    failed = events[-1]
    assert failed.plane == "action"
    assert failed.subject == "test:failure"
    assert failed.payload["provider"] == "moonshot"
    assert failed.payload["role"] == "fast"
    assert failed.payload["error"] == "RuntimeError"
    assert failed.payload["message"].startswith("provider exploded")


def test_successful_call_appends_no_llm_failed(tmp_vault, monkeypatch):
    monkeypatch.setenv("SABNYX_LLM_PROVIDER", "moonshot")
    monkeypatch.setattr(
        llm, "_call_openai_compatible", lambda **k: (HealthProbe(ok=True, note="n"), {})
    )
    llm.parse_structured(
        task_system="t",
        user="u",
        output_format=HealthProbe,
        role="fast",
        actor="pytest",
        purpose="test:ok",
    )
    kinds = [e.kind for e in ledger.replay()]
    assert kinds == ["llm.requested", "llm.completed"]


# -- m6: Anthropic failures carry the raw text so salvage can fire ----------------


def test_anthropic_validation_failure_carries_raw_content(tmp_vault, monkeypatch):
    bad = json.dumps({"ok": True, "note": "x" * 250})  # note over max_length=200
    _FakeAnthropic.install(monkeypatch, bad)
    with pytest.raises(llm.StructuredOutputError) as ei:
        _call_anthropic()
    assert ei.value.raw_content == bad
    assert ei.value.output_format is HealthProbe


def test_anthropic_refusal_carries_raw_content(tmp_vault, monkeypatch):
    _FakeAnthropic.install(monkeypatch, "I can't help with that.", stop_reason="refusal")
    with pytest.raises(llm.StructuredOutputError, match="declined") as ei:
        _call_anthropic()
    assert ei.value.raw_content == "I can't help with that."


def test_anthropic_valid_output_parses(tmp_vault, monkeypatch):
    _FakeAnthropic.install(monkeypatch, '{"ok": true, "note": "fine"}')
    parsed, usage = _call_anthropic()
    assert parsed.ok is True
    assert usage["input_tokens"] == 7
    assert usage["stop_reason"] == "end_turn"


def test_ask_salvage_fires_on_anthropic(tmp_vault, monkeypatch):
    """End to end on the default provider: a too-long capture description no
    longer sinks the answer — salvage drops the capture and keeps the rest."""
    from sabnyx import services

    monkeypatch.delenv("SABNYX_LLM_PROVIDER", raising=False)  # anthropic default
    raw = json.dumps(
        {
            "answer": "Markdown is the surface. [[markdown-is-the-new-html]]",
            "cited": ["markdown-is-the-new-html"],
            "capture": {
                "type": "thought",
                "title": "Agents prefer markdown",
                "description": "x" * 250,  # over ProposedIntake's max_length=200
                "tags": [],
                "body": "b",
            },
        }
    )
    _FakeAnthropic.install(monkeypatch, raw)
    result = services.answer_question(question="what surface should agents get?")
    assert result.capture_dropped is True
    assert result.answer.capture is None
    assert "Markdown is the surface" in result.answer.answer


def test_parse_structured_default_max_tokens_and_env_override(tmp_vault, monkeypatch):
    import httpx

    monkeypatch.delenv("SABNYX_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("SABNYX_LLM_MAX_TOKENS", raising=False)
    monkeypatch.delenv("SABNYX_LLM_TIMEOUT", raising=False)
    _FakeAnthropic.install(monkeypatch, '{"ok": true, "note": "fine"}')
    llm.parse_structured(
        task_system="t",
        user="u",
        output_format=HealthProbe,
        role="fast",
        actor="pytest",
        purpose="test:defaults",
    )
    assert _FakeAnthropic.last_params is not None
    assert _FakeAnthropic.last_params["max_tokens"] == 64_000
    assert isinstance(_FakeAnthropic.last_timeout, httpx.Timeout)
    assert _FakeAnthropic.last_timeout.read == 1200.0
    assert _FakeAnthropic.last_timeout.connect == 10.0

    monkeypatch.setenv("SABNYX_LLM_MAX_TOKENS", "100000")
    monkeypatch.setenv("SABNYX_LLM_TIMEOUT", "3")
    llm.parse_structured(
        task_system="t",
        user="u",
        output_format=HealthProbe,
        role="deep",
        actor="pytest",
        purpose="test:override",
    )
    assert _FakeAnthropic.last_params["max_tokens"] == 100_000
    assert isinstance(_FakeAnthropic.last_timeout, httpx.Timeout)
    assert _FakeAnthropic.last_timeout.read == 3.0
    assert _FakeAnthropic.last_timeout.connect == 3.0


def test_max_tokens_and_timeout_invalid_env_raise(monkeypatch):
    for bad in ("abc", "0", "-10"):
        monkeypatch.setenv("SABNYX_LLM_MAX_TOKENS", bad)
        with pytest.raises(ValueError, match="SABNYX_LLM_MAX_TOKENS"):
            llm._default_max_tokens()
        monkeypatch.setenv("SABNYX_LLM_TIMEOUT", bad)
        with pytest.raises(ValueError, match="SABNYX_LLM_TIMEOUT"):
            llm._llm_timeout()
    for non_finite in ("inf", "infinity", "-inf", "nan", "1e309"):
        monkeypatch.setenv("SABNYX_LLM_TIMEOUT", non_finite)
        with pytest.raises(ValueError, match="SABNYX_LLM_TIMEOUT"):
            llm._llm_timeout()


def _install_flaky_anthropic(monkeypatch, first_exc: Exception, ok_text: str):
    """Install a fake Anthropic client whose stream() fails once, then succeeds."""
    calls = {"n": 0}
    ok_resp = SimpleNamespace(
        content=[SimpleNamespace(type="text", text=ok_text)],
        stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=7, output_tokens=3),
    )

    class _FlakyStream:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def get_final_message(self):
            calls["n"] += 1
            if calls["n"] == 1:
                raise first_exc
            return ok_resp

    class _Client:
        def __init__(self, timeout=None):
            self.messages = SimpleNamespace(stream=lambda **params: _FlakyStream())

    monkeypatch.setattr("anthropic.Anthropic", _Client)
    monkeypatch.setattr(llm.time, "sleep", lambda _s: None)
    monkeypatch.setenv("SABNYX_LLM_MAX_RETRIES", "2")
    return calls


def test_anthropic_retries_mid_stream_httpx_error(tmp_vault, monkeypatch):
    import httpx

    calls = _install_flaky_anthropic(
        monkeypatch, httpx.ReadTimeout("mid-stream timeout"), '{"ok": true, "note": "recovered"}'
    )
    parsed, _usage = _call_anthropic()
    assert parsed.note == "recovered"
    assert calls["n"] == 2


def test_anthropic_retries_mid_stream_sse_overloaded_error(tmp_vault, monkeypatch):
    import anthropic
    import httpx

    sse_err = anthropic.APIStatusError(
        "Overloaded",
        response=httpx.Response(200, request=httpx.Request("POST", "https://api.anthropic.com")),
        body={"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
    )
    calls = _install_flaky_anthropic(monkeypatch, sse_err, '{"ok": true, "note": "recovered"}')
    parsed, _usage = _call_anthropic()
    assert parsed.note == "recovered"
    assert calls["n"] == 2


def test_anthropic_does_not_retry_non_transient_sse_error(tmp_vault, monkeypatch):
    import anthropic
    import httpx

    sse_err = anthropic.APIStatusError(
        "Invalid",
        response=httpx.Response(200, request=httpx.Request("POST", "https://api.anthropic.com")),
        body={"type": "error", "error": {"type": "invalid_request_error", "message": "bad"}},
    )
    calls = _install_flaky_anthropic(monkeypatch, sse_err, '{"ok": true, "note": "never"}')
    with pytest.raises(anthropic.APIStatusError):
        _call_anthropic()
    assert calls["n"] == 1
