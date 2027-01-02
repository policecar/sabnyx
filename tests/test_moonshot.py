"""Moonshot / Kimi provider wiring — offline request-shape tests.

The live path is exercised by `sabnyx verify`; these pin the request
construction so the openai-compatible Moonshot path can't silently malform.
"""

from __future__ import annotations

import pytest

from sabnyx import llm
from sabnyx.schemas import HealthProbe, IngestChangeset


def test_moonshot_is_a_known_provider(monkeypatch):
    monkeypatch.setenv("SABNYX_LLM_PROVIDER", "moonshot")
    assert llm.provider() == "moonshot"


def test_moonshot_role_defaults(monkeypatch):
    for var in ("SABNYX_MODEL_FAST", "SABNYX_MODEL_STANDARD", "SABNYX_MODEL_DEEP"):
        monkeypatch.delenv(var, raising=False)
    # kimi-k2.5 and kimi-k2.6 were retired by Moonshot; retired ids answer 404.
    assert llm.model_for("fast", "moonshot") == "kimi-k3.2-flash"
    assert llm.model_for("standard", "moonshot") == "kimi-k3.2-flash"
    assert llm.model_for("deep", "moonshot") == "kimi-k3.1-pro"


def test_moonshot_model_override(monkeypatch):
    monkeypatch.setenv("SABNYX_MODEL_DEEP", "kimi-k2.7-code")
    assert llm.model_for("deep", "moonshot") == "kimi-k2.7-code"


def test_moonshot_base_url_default(monkeypatch):
    monkeypatch.delenv("SABNYX_LLM_BASE_URL", raising=False)
    assert llm.openai_base_url("moonshot") == llm.MOONSHOT_BASE_URL


def test_moonshot_api_key_honors_native_var(monkeypatch):
    monkeypatch.delenv("SABNYX_LLM_API_KEY", raising=False)
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-kimi")
    assert llm.openai_api_key("moonshot") == "sk-kimi"


def test_moonshot_api_key_missing_is_friendly(monkeypatch):
    monkeypatch.delenv("SABNYX_LLM_API_KEY", raising=False)
    monkeypatch.delenv("MOONSHOT_API_KEY", raising=False)
    with pytest.raises(ValueError, match="MOONSHOT_API_KEY"):
        llm.openai_api_key("moonshot")


def test_moonshot_body_uses_json_object_mode():
    b = llm.openai_body(
        model="kimi-k3.2-flash",
        task_system="t",
        user="u",
        output_format=IngestChangeset,
        max_tokens=4000,
        prov="moonshot",
    )
    # Moonshot doesn't support strict json_schema; it gets json_object mode.
    assert b["response_format"] == {"type": "json_object"}
    # ...but the schema still rides in the prompt, and the word "json" is
    # present (json_object mode requires it).
    assert "schema" in b["messages"][1]["content"].lower()
    assert "json" in b["messages"][1]["content"].lower()


def test_non_moonshot_body_keeps_json_schema():
    b = llm.openai_body(
        model="anthropic/claude-haiku-4.5",
        task_system="t",
        user="u",
        output_format=HealthProbe,
        max_tokens=200,
    )
    assert b["response_format"]["type"] == "json_schema"


# -- the empty-content / reasoning-budget path ----------------------------------------


class _FakeResp:
    """Minimal stand-in for an httpx.Response at the chat-completions boundary."""

    def __init__(self, payload: dict, status_code: int = 200, text: str = ""):
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def raise_for_status(self) -> None:  # 2xx in these tests
        pass

    def json(self) -> dict:
        return self._payload


def _completion(content: str, finish_reason: str = "stop") -> dict:
    return {
        "choices": [{"message": {"content": content}, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }


def _call(monkeypatch, payload: dict, *, max_tokens: int = 2048):
    import httpx

    monkeypatch.delenv("SABNYX_LLM_API_KEY", raising=False)
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-kimi")
    monkeypatch.setattr(httpx, "post", lambda *a, **k: _FakeResp(payload))
    return llm._call_openai_compatible(
        prov="moonshot",
        model="kimi-k3.2-flash",
        task_system="t",
        user="u",
        output_format=HealthProbe,
        max_tokens=max_tokens,
        purpose="verify",
    )


def test_openai_compatible_parses_valid_content(monkeypatch):
    parsed, usage = _call(monkeypatch, _completion('{"ok": true, "note": "hi"}'))
    assert parsed.ok is True
    assert parsed.note == "hi"
    assert usage["stop_reason"] == "stop"
    assert usage["output_tokens"] == 5


def test_openai_compatible_empty_on_length_names_max_tokens(monkeypatch):
    # The original verify failure: reasoning ate the budget, content == "".
    with pytest.raises(RuntimeError, match=r"empty output.*max_tokens=2048"):
        _call(monkeypatch, _completion("", finish_reason="length"))


def test_openai_compatible_empty_on_stop_is_clear(monkeypatch):
    with pytest.raises(RuntimeError, match=r"empty output.*finish_reason='stop'"):
        _call(monkeypatch, _completion("", finish_reason="stop"))


# -- the repair re-ask path ----------------------------------------------------------


def _seq_call(monkeypatch, payloads: list[dict], *, max_tokens: int = 2048):
    """Drive _call_openai_compatible with a sequence of httpx responses, one per
    POST, so the repair re-ask sees a different reply than the first call."""
    import httpx

    monkeypatch.delenv("SABNYX_LLM_API_KEY", raising=False)
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-kimi")
    state = {"n": 0}

    def fake_post(*a, **k):
        i = min(state["n"], len(payloads) - 1)
        state["n"] += 1
        return _FakeResp(payloads[i])

    monkeypatch.setattr(httpx, "post", fake_post)
    result = llm._call_openai_compatible(
        prov="moonshot",
        model="kimi-k3.2-flash",
        task_system="t",
        user="u",
        output_format=HealthProbe,
        max_tokens=max_tokens,
        purpose="ask",
    )
    return result, state


# a valid JSON object whose `note` violates HealthProbe's max_length=200
_TOO_LONG = '{"ok": true, "note": "' + ("x" * 250) + '"}'


def test_openai_compatible_repairs_after_one_failure(monkeypatch):
    (parsed, usage), state = _seq_call(
        monkeypatch,
        [_completion(_TOO_LONG), _completion('{"ok": true, "note": "fixed"}')],
    )
    assert parsed.note == "fixed"
    assert usage["repair_attempts"] == 1
    assert state["n"] == 2  # original call + one repair re-ask


def test_openai_compatible_repair_exhausted_raises_structured_error(monkeypatch):
    with pytest.raises(llm.StructuredOutputError) as ei:
        _seq_call(monkeypatch, [_completion(_TOO_LONG), _completion(_TOO_LONG)])
    err = ei.value
    assert err.output_format is HealthProbe
    assert err.raw_content is not None
    assert "xxxx" in err.raw_content  # carries the bad output for salvage
    assert "after 2 attempt(s)" in str(err)


def test_structured_output_error_is_a_runtime_error():
    # callers that catch RuntimeError keep working
    assert issubclass(llm.StructuredOutputError, RuntimeError)


# -- provider errors ------------------------------------------------------------------


def _call_answered(monkeypatch, status: int, body: str):
    """One call that the provider answers with `status` and `body`."""
    import httpx

    monkeypatch.delenv("SABNYX_LLM_API_KEY", raising=False)
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-kimi-secret")
    monkeypatch.setenv("SABNYX_LLM_MAX_RETRIES", "0")
    request = httpx.Request("POST", f"{llm.MOONSHOT_BASE_URL}/chat/completions")
    response = httpx.Response(status, text=body, request=request)
    monkeypatch.setattr(httpx, "post", lambda *a, **k: response)
    with pytest.raises(httpx.HTTPStatusError) as raised:
        llm._call_openai_compatible(
            prov="moonshot",
            model="kimi-k2.5",
            task_system="t",
            user="u",
            output_format=HealthProbe,
            max_tokens=2048,
            purpose="verify",
        )
    return str(raised.value)


def test_provider_error_says_what_the_provider_said(monkeypatch):
    """The status line alone ("404 Not Found") did not say that the model id
    was retired; the provider's own message does, and the ledger keeps this
    text as the reason of `ingest.failed` / `wire.errored`."""
    body = (
        '{"error": {"message": "Not found the model kimi-k2.5 or Permission denied",\n'
        '           "type": "resource_not_found_error"}}'
    )
    message = _call_answered(monkeypatch, 404, body)

    assert "404" in message
    assert "'kimi-k2.5'" in message  # the model that was asked for
    assert "Not found the model kimi-k2.5 or Permission denied" in message
    assert "\n" not in message  # one ledger-friendly line


def test_provider_error_never_carries_the_api_key(monkeypatch):
    message = _call_answered(monkeypatch, 401, "Incorrect API key provided: sk-kimi-secret")

    assert "sk-kimi-secret" not in message
    assert "Incorrect API key provided: [redacted]" in message


def test_provider_error_body_is_bounded(monkeypatch):
    message = _call_answered(monkeypatch, 500, "<html>" + "x" * 50_000)

    assert len(message) < 600


def test_provider_error_with_an_empty_body(monkeypatch):
    message = _call_answered(monkeypatch, 404, "")

    assert message.endswith("(empty body)")


def test_openai_compatible_uses_configured_timeout(monkeypatch):
    import httpx

    monkeypatch.delenv("SABNYX_LLM_API_KEY", raising=False)
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-kimi")
    monkeypatch.setenv("SABNYX_LLM_TIMEOUT", "1500")
    seen: dict[str, object] = {}

    def fake_post(*a, **k):
        seen["timeout"] = k.get("timeout")
        return _FakeResp(_completion('{"ok": true, "note": "hi"}'))

    monkeypatch.setattr(httpx, "post", fake_post)
    llm._call_openai_compatible(
        prov="moonshot",
        model="kimi-k2.6",
        task_system="t",
        user="u",
        output_format=HealthProbe,
        max_tokens=64_000,
        purpose="ingest:test",
    )
    assert isinstance(seen["timeout"], httpx.Timeout)
    assert seen["timeout"].read == 1500.0
    assert seen["timeout"].connect == 10.0

    monkeypatch.setenv("SABNYX_LLM_TIMEOUT", "4")
    llm._call_openai_compatible(
        prov="moonshot",
        model="kimi-k2.6",
        task_system="t",
        user="u",
        output_format=HealthProbe,
        max_tokens=64_000,
        purpose="ingest:test",
    )
    assert isinstance(seen["timeout"], httpx.Timeout)
    assert seen["timeout"].read == 4.0
    assert seen["timeout"].connect == 4.0
