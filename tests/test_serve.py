"""Tests for the Telegram adapter and serve loop (no network)."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from sabnyx import ledger
from sabnyx.adapters import telegram
from sabnyx.schemas import AskAnswer, IngestChangeset, ProposedIntake

# -- routing (pure) ----------------------------------------------------------------------


def test_classify():
    from sabnyx.commands import serve

    assert serve.classify("/ask what is x")[0] == "ask"
    assert serve.classify("/ask what is x")[1] == "what is x"
    assert serve.classify("is the sky blue?") == ("ask", "is the sky blue?")
    assert serve.classify("/status")[0] == "status"
    assert serve.classify("/health")[0] == "status"
    assert serve.classify("https://example.com/a") == ("ingest_url", "https://example.com/a")
    assert serve.classify("/remember buy milk")[0] == "ingest_text"
    assert serve.classify("/remember buy milk")[1] == "buy milk"
    assert serve.classify("a stray thought")[0] == "ingest_text"


def test_classify_greet():
    """/start and /help (and variants) route to 'greet', not ingest."""
    from sabnyx.commands import serve

    # Bare commands
    assert serve.classify("/start") == ("greet", "")
    assert serve.classify("/help") == ("greet", "")
    # Case-insensitive
    assert serve.classify("/START") == ("greet", "")
    assert serve.classify("/HELP") == ("greet", "")
    # Telegram @botname suffix
    assert serve.classify("/start@your-bot") == ("greet", "")
    assert serve.classify("/help@your-bot") == ("greet", "")
    # Deep-link payload after /start
    assert serve.classify("/start somedeeplink") == ("greet", "")
    assert serve.classify("/start@your-bot somedeeplink") == ("greet", "")


def test_greet_does_not_capture(tmp_vault, monkeypatch):
    """/start returns greeting text and writes no source/intake files."""
    from sabnyx.commands import serve

    sent: list[tuple] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append((chat, text)))

    serve._dispatch_batch([_update(1, "/start")], {"555"})

    # Greeting reply sent
    assert len(sent) == 1
    assert "sabnyx" in sent[0][1]
    # No source file written
    assert not list(tmp_vault["SOURCES"].rglob("*.md"))
    # No intake file written
    assert not list(tmp_vault["INTAKE"].glob("*.md"))


def test_help_does_not_capture(tmp_vault, monkeypatch):
    """/help behaves identically to /start — greeting, no capture."""
    from sabnyx.commands import serve

    sent: list[tuple] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append((chat, text)))

    serve._dispatch_batch([_update(2, "/help")], {"555"})

    assert len(sent) == 1
    assert "sabnyx" in sent[0][1]
    assert not list(tmp_vault["SOURCES"].rglob("*.md"))
    assert not list(tmp_vault["INTAKE"].glob("*.md"))


def test_start_botname_suffix_does_not_capture(tmp_vault, monkeypatch):
    """/start@your-bot routes to greeting, not capture."""
    from sabnyx.commands import serve

    sent: list[tuple] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append((chat, text)))

    serve._dispatch_batch([_update(3, "/start@your-bot")], {"555"})

    assert len(sent) == 1
    assert "sabnyx" in sent[0][1]
    assert not list(tmp_vault["SOURCES"].rglob("*.md"))


def test_start_deeplink_does_not_capture(tmp_vault, monkeypatch):
    """/start <payload> routes to greeting, not capture."""
    from sabnyx.commands import serve

    sent: list[tuple] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append((chat, text)))

    serve._dispatch_batch([_update(4, "/start somedeeplink")], {"555"})

    assert len(sent) == 1
    assert "sabnyx" in sent[0][1]
    assert not list(tmp_vault["SOURCES"].rglob("*.md"))


def test_plain_text_still_captures(tmp_vault, monkeypatch):
    """Normal text still triggers the capture path (guard against over-matching)."""
    from sabnyx.commands import serve

    _fake_llm(monkeypatch)
    sent: list[tuple] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append((chat, text)))

    serve._dispatch_batch([_update(5, "remember buy milk")], {"555"})

    assert (tmp_vault["INTAKE"] / "buy-milk-reminder.md").exists()
    assert "filed 1" in sent[0][1]


# -- adapter normalization ----------------------------------------------------------------


def test_envelope_for_update_maps_message():
    update = {
        "update_id": 42,
        "message": {
            "message_id": 7,
            "date": 1_700_000_000,
            "text": "hello",
            "chat": {"id": 999},
            "from": {"id": 555, "username": "op"},
        },
    }
    env = telegram.envelope_for_update(update)
    assert env is not None
    assert env.source == "telegram"
    assert env.source_id == "42"
    assert env.actor_raw == "555"
    assert env.actor_canonical == "op"
    assert env.payload["text"] == "hello"
    assert env.payload["chat_id"] == 999


def test_envelope_for_update_ignores_non_text():
    assert telegram.envelope_for_update({"update_id": 1, "message": {"sticker": {}}}) is None
    assert telegram.envelope_for_update({"update_id": 2}) is None


# -- token redaction (M5) -------------------------------------------------------------------


def test_telegram_http_errors_redact_token(monkeypatch):
    """httpx embeds the full URL — bot token included — in its exception text;
    get_updates/send_message must re-raise with the token gone from the message
    AND from the formatted traceback (serve prints these on poll/send errors)."""
    import traceback

    import httpx

    tok = "1234567:SECRETTOKENVALUE"
    monkeypatch.setenv("SABNYX_TELEGRAM_TOKEN", tok)
    monkeypatch.setattr(
        httpx, "get", lambda url, **kw: httpx.Response(409, request=httpx.Request("GET", url))
    )
    monkeypatch.setattr(
        httpx, "post", lambda url, **kw: httpx.Response(500, request=httpx.Request("POST", url))
    )

    def chain_text(e: BaseException) -> str:
        parts, seen = [], set()
        cur: BaseException | None = e
        while cur is not None and id(cur) not in seen:
            seen.add(id(cur))
            parts.append(str(cur))
            cur = cur.__context__ or cur.__cause__
        return "".join(parts)

    with pytest.raises(RuntimeError) as exc:
        telegram.get_updates(None)
    assert "HTTP 409" in str(exc.value)
    assert tok not in str(exc.value)
    assert tok not in "".join(traceback.format_exception(exc.value))
    # __context__ must be severed: the token-bearing httpx error must not be
    # reachable by a logger that walks the exception chain.
    assert exc.value.__context__ is None
    assert tok not in chain_text(exc.value)

    with pytest.raises(RuntimeError) as exc:
        telegram.send_message(999, "hi")
    assert "HTTP 500" in str(exc.value)
    assert tok not in str(exc.value)
    assert tok not in "".join(traceback.format_exception(exc.value))
    assert exc.value.__context__ is None
    assert tok not in chain_text(exc.value)


def test_telegram_non_json_200_is_redacted(monkeypatch):
    """A 200 with a non-JSON body (proxy/error page) makes resp.json() raise
    ValueError; it must be redacted like an HTTP error, not leak raw out of the
    poll loop (and the token-bearing URL must not reach __context__)."""
    import httpx

    tok = "1234567:SECRETTOKENVALUE"
    monkeypatch.setenv("SABNYX_TELEGRAM_TOKEN", tok)
    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **kw: httpx.Response(200, request=httpx.Request("GET", url), content=b"<html>"),
    )
    with pytest.raises(RuntimeError) as exc:
        telegram.get_updates(None)
    assert "getUpdates failed" in str(exc.value)
    assert tok not in str(exc.value)
    assert exc.value.__context__ is None


def test_telegram_transport_errors_redact_token(monkeypatch):
    """Transport-level httpx errors (no response) are redacted to the type name."""
    import httpx

    tok = "1234567:SECRETTOKENVALUE"
    monkeypatch.setenv("SABNYX_TELEGRAM_TOKEN", tok)

    def boom(url, **kw):
        raise httpx.ConnectError(f"failed for {url}", request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", boom)
    with pytest.raises(RuntimeError) as exc:
        telegram.get_updates(None)
    assert "ConnectError" in str(exc.value)
    assert tok not in str(exc.value)


# -- dispatch end to end (faked network + LLM) --------------------------------------------

INGEST_CS = IngestChangeset(
    summary="captured a thought about milk.",
    intake_files=[
        ProposedIntake(
            type="thought",
            title="Buy milk reminder",
            description="A reminder to buy milk, captured over telegram, long enough for schema.",
            tags=[],
            body="buy milk",
        )
    ],
    observations=[],
)

ASK_ANS = AskAnswer(
    answer="The sky is blue per [[sky]].",
    cited=["sky"],
    capture=None,
)


def _fake_llm(monkeypatch):
    from sabnyx import llm

    def fake(**kwargs):
        fmt = kwargs["output_format"]
        if fmt is IngestChangeset:
            return INGEST_CS
        if fmt is AskAnswer:
            return ASK_ANS
        raise AssertionError(fmt)

    monkeypatch.setattr(llm, "parse_structured", fake)


def _update(uid, text, from_id=555):
    return {
        "update_id": uid,
        "message": {
            "message_id": uid,
            "date": 1_700_000_000,
            "text": text,
            "chat": {"id": 999},
            "from": {"id": from_id, "username": "op"},
        },
    }


def test_dispatch_ingest_and_ask(tmp_vault, monkeypatch):
    from sabnyx.commands import serve

    _fake_llm(monkeypatch)
    sent: list[tuple] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append((chat, text)))

    serve._dispatch_batch(
        [_update(1, "remember buy milk"), _update(2, "is the sky blue?")], {"555"}
    )

    # ingest wrote an intake file; ask replied with the grounded answer
    assert (tmp_vault["INTAKE"] / "buy-milk-reminder.md").exists()
    assert len(sent) == 2
    assert "filed 1" in sent[0][1]
    assert "sky is blue" in sent[1][1]

    kinds = [e.kind for e in ledger.replay()]
    assert kinds.count("wire.received") == 2
    assert "source.captured" in kinds
    assert "intake.created" in kinds
    assert "ask.answered" in kinds


def test_dispatch_rejects_untrusted(tmp_vault, monkeypatch):
    from sabnyx.commands import serve

    _fake_llm(monkeypatch)
    sent: list[tuple] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append((chat, text)))

    serve._dispatch_batch([_update(1, "remember secret", from_id=666)], {"555"})

    assert sent == []  # no reply to an untrusted sender
    assert not list(tmp_vault["INTAKE"].glob("*.md"))
    kinds = [e.kind for e in ledger.replay()]
    assert "wire.rejected" in kinds
    assert "source.captured" not in kinds


def test_dispatch_empty_allowlist_fails_closed(tmp_vault, monkeypatch):
    """An empty trusted set rejects every sender — the dispatch primitive must
    not trust-by-default even though serve_cmd refuses to start open."""
    from sabnyx.commands import serve

    _fake_llm(monkeypatch)
    sent: list[tuple] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append((chat, text)))

    offset = serve._dispatch_batch([_update(1, "remember buy milk")], set())

    assert offset == 2  # offset still advances past the rejected update
    assert sent == []
    assert not list(tmp_vault["INTAKE"].glob("*.md"))
    kinds = [e.kind for e in ledger.replay()]
    assert "wire.rejected" in kinds
    assert "source.captured" not in kinds


def test_dispatch_error_reply_is_generic(tmp_vault, monkeypatch):
    """A failing handler replies generically; exception detail (paths, provider
    errors) goes to the wire.errored ledger only — mirrors serve_http's 500."""
    from sabnyx.commands import serve

    sent: list[str] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append(text))

    def boom(env):
        raise RuntimeError("/home/USER/sabnyx-vault leaked secret path")

    monkeypatch.setattr(serve, "handle", boom)
    offset = serve._dispatch_batch([_update(1, "hello")], {"555"})

    assert offset == 2
    assert len(sent) == 1
    assert "leaked secret path" not in sent[0]  # nothing from the exception text
    errs = [e for e in ledger.replay() if e.kind == "wire.errored"]
    assert errs
    assert "leaked secret path" in errs[-1].payload["error"]  # detail kept internally


def test_fetch_failure_reply_is_generic_and_ledgered(tmp_vault, monkeypatch):
    """A URL-fetch failure replies generically; the detail is ledgered."""
    from sabnyx.commands import serve

    sent: list[str] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append(text))

    def boom(url):
        raise RuntimeError("connect to 10.0.0.5 failed: secret detail")

    monkeypatch.setattr(serve, "telegram_fetch", boom)
    serve._dispatch_batch([_update(1, "https://example.com/x")], {"555"})

    assert sent == ["couldn't fetch that URL."]
    errs = [e for e in ledger.replay() if e.kind == "wire.errored"]
    assert errs
    assert errs[-1].payload["action"] == "ingest_url"
    assert "secret detail" in errs[-1].payload["error"]


def test_dispatch_send_failure_does_not_stall_offset(tmp_vault, monkeypatch):
    """One transient send_message failure must not unwind the batch: the offset
    still advances (no re-fetch, no re-run of LLM calls) and later messages
    still get their sends attempted; the failure is ledgered."""
    from sabnyx.commands import serve

    sent: list[tuple] = []
    calls = {"n": 0}

    def flaky_send(chat, text):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("network blip")
        sent.append((chat, text))

    monkeypatch.setattr(telegram, "send_message", flaky_send)
    offset = serve._dispatch_batch([_update(1, "/status"), _update(2, "/status")], {"555"})

    assert offset == 3  # offset advanced despite the first send failing
    assert calls["n"] == 2  # the second send was still attempted
    assert len(sent) == 1
    errs = [e for e in ledger.replay() if e.kind == "wire.errored"]
    assert errs
    assert errs[-1].payload["action"] == "send"
    assert "network blip" in errs[-1].payload["error"]


def test_quiet_console_is_per_call():
    """serve builds a fresh throwaway console per message (no shared StringIO
    accumulating for the process lifetime) — same fix as serve_http._quiet."""
    from sabnyx.commands import serve

    a, b = serve._quiet(), serve._quiet()
    assert a is not b
    assert a.file is not b.file


def test_dispatch_offset_advances(tmp_vault, monkeypatch):
    from sabnyx.commands import serve

    _fake_llm(monkeypatch)
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: None)
    offset = serve._dispatch_batch([_update(10, "/status"), _update(13, "/status")], {"555"})
    assert offset == 14  # max update_id + 1


def test_status_reply(tmp_vault, monkeypatch):
    from sabnyx.commands import serve

    sent: list[tuple] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append((chat, text)))
    serve._dispatch_batch([_update(1, "/status")], {"555"})
    assert "intake:" in sent[0][1]
    assert "atlas:" in sent[0][1]


def test_status_names_the_review_queue_only_when_nonempty(tmp_vault, monkeypatch):
    from test_tend import _good_meta, _make_intake

    from sabnyx.commands import serve

    monkeypatch.delenv("SABNYX_TRUSTED_SOURCES", raising=False)
    _make_intake(tmp_vault["INTAKE"], "from-laptop", _good_meta("note"))
    assert serve._status().startswith("intake: 1  atlas: ")

    _make_intake(
        tmp_vault["INTAKE"], "from-phone", _good_meta("note", source_agent="sabnyx-telegram")
    )
    assert serve._status().startswith("intake: 2 (1 need you)  atlas: ")


def test_serve_refuses_open(tmp_vault, monkeypatch):
    from sabnyx.commands import serve

    monkeypatch.delenv("SABNYX_TELEGRAM_ALLOW", raising=False)
    result = CliRunner().invoke(serve.serve_cmd, ["--once"])
    assert result.exit_code == 2
    assert "Refusing to run open" in result.output


def test_serve_once_drains(tmp_vault, monkeypatch):
    from sabnyx.commands import serve

    monkeypatch.setenv("SABNYX_TELEGRAM_ALLOW", "555")
    monkeypatch.setenv("SABNYX_TELEGRAM_TOKEN", "made-up")  # never sent: get_updates is stubbed
    _fake_llm(monkeypatch)
    monkeypatch.setattr(telegram, "get_updates", lambda offset, timeout=30: [_update(1, "/status")])
    sent: list[tuple] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append((chat, text)))

    result = CliRunner().invoke(serve.serve_cmd, ["--once"])
    assert result.exit_code == 0, result.output
    assert len(sent) == 1


def _serve_once_with_polls(monkeypatch, polls):
    """Run `serve --once` against a scripted getUpdates; returns (result, calls)."""
    from sabnyx.commands import serve

    monkeypatch.setenv("SABNYX_TELEGRAM_ALLOW", "555")
    monkeypatch.setenv("SABNYX_TELEGRAM_TOKEN", "made-up")  # never sent: get_updates is stubbed
    _fake_llm(monkeypatch)
    calls: list[tuple] = []

    def fake_get_updates(offset, timeout=30):
        calls.append((offset, timeout))
        step = polls[len(calls) - 1]
        if isinstance(step, Exception):
            raise step
        return step

    monkeypatch.setattr(telegram, "get_updates", fake_get_updates)
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: None)
    return CliRunner().invoke(serve.serve_cmd, ["--once"]), calls


def test_serve_once_acknowledges_its_batch(tmp_vault, monkeypatch):
    """Telegram confirms an update only when getUpdates is called again with a
    higher offset. Without that second call the next poller (the daemon after
    a `--once` smoke test, or the next cron run) was handed the same messages
    and answered, and extracted, them again."""
    result, calls = _serve_once_with_polls(
        monkeypatch, [[_update(10, "/status"), _update(13, "/status")], []]
    )
    assert result.exit_code == 0, result.output
    assert calls == [(None, 30), (14, 0)]  # ack: max update_id + 1, no long-poll


def test_serve_once_with_no_updates_does_not_ack(tmp_vault, monkeypatch):
    result, calls = _serve_once_with_polls(monkeypatch, [[]])
    assert result.exit_code == 0, result.output
    assert calls == [(None, 30)]


def test_serve_once_reports_a_failed_acknowledgement(tmp_vault, monkeypatch):
    """The batch was handled but not confirmed: say so and exit non-zero, so
    the operator knows the next poll will see these messages again."""
    result, calls = _serve_once_with_polls(
        monkeypatch,
        [[_update(10, "/status")], RuntimeError("telegram getUpdates failed: HTTP 502")],
    )
    assert result.exit_code == 1
    assert "not acknowledged" in result.output
    assert calls == [(None, 30), (11, 0)]


# -- capture reminder: replies that file into intake end with the queue size --


def test_capture_reply_ends_with_the_review_count(tmp_vault, monkeypatch):
    from sabnyx.commands import serve

    monkeypatch.delenv("SABNYX_TRUSTED_SOURCES", raising=False)
    _fake_llm(monkeypatch)
    sent: list[tuple] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append((chat, text)))

    serve._dispatch_batch([_update(1, "remember buy milk"), _update(2, "/status")], {"555"})

    assert "filed 1" in sent[0][1]
    assert sent[0][1].endswith("\n(1 waiting for review)")
    assert "waiting for review" not in sent[1][1]  # only replies that filed something


def test_ask_capture_reply_ends_with_the_review_count(tmp_vault, monkeypatch):
    from sabnyx import llm
    from sabnyx.commands import serve

    monkeypatch.delenv("SABNYX_TRUSTED_SOURCES", raising=False)
    capturing = AskAnswer(
        answer="The sky is blue.",
        cited=[],
        capture=ProposedIntake(
            type="thought",
            title="Why the sky is blue",
            description="Rayleigh scattering favours short wavelengths in clear air.",
            tags=[],
            body="Short wavelengths scatter more.",
        ),
    )
    monkeypatch.setattr(llm, "parse_structured", lambda **kw: capturing)
    sent: list[tuple] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append((chat, text)))

    serve._dispatch_batch([_update(1, "/ask why is the sky blue?")], {"555"})

    assert "(captured to " in sent[0][1]
    assert sent[0][1].endswith(")\n(1 waiting for review)")


def test_no_reminder_when_nothing_waits(tmp_vault, monkeypatch):
    from sabnyx.commands import serve

    monkeypatch.setenv("SABNYX_TRUSTED_SOURCES", "sabnyx-ingest,sabnyx-telegram")
    _fake_llm(monkeypatch)
    sent: list[tuple] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append((chat, text)))

    serve._dispatch_batch([_update(1, "remember buy milk")], {"555"})

    assert "filed 1" in sent[0][1]
    assert "waiting for review" not in sent[0][1]


def test_a_failing_count_never_breaks_the_capture_reply(tmp_vault, monkeypatch):
    from sabnyx import services
    from sabnyx.commands import serve

    def boom():
        raise OSError("intake unreadable")

    monkeypatch.setattr(services, "review_count", boom)
    _fake_llm(monkeypatch)
    sent: list[tuple] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append((chat, text)))

    serve._dispatch_batch([_update(1, "remember buy milk")], {"555"})

    assert "filed 1" in sent[0][1]
    assert "waiting for review" not in sent[0][1]


# -- errors serve cannot recover from (audit S12) -----------------------------------


class _StillLooping(BaseException):
    """Raised by the stubbed sleep on the third retry: the loop did not end."""


def _fail_after_three_sleeps(monkeypatch) -> None:
    from sabnyx.commands import serve

    naps: list[float] = []

    def sleep(seconds: float) -> None:
        naps.append(seconds)
        if len(naps) >= 3:
            raise _StillLooping

    monkeypatch.setattr(serve.time, "sleep", sleep)


def test_s12_serve_once_exits_when_the_poll_fails(tmp_vault, monkeypatch):
    from sabnyx.commands import serve

    monkeypatch.setenv("SABNYX_TELEGRAM_ALLOW", "1")
    # Made up, and never sent: get_updates is stubbed. Without a token serve
    # stops at startup and this test would never reach the poll loop.
    monkeypatch.setenv("SABNYX_TELEGRAM_TOKEN", "made-up")

    def down(offset, timeout=30):
        raise RuntimeError("telegram getUpdates failed: ConnectError")

    monkeypatch.setattr(telegram, "get_updates", down)
    _fail_after_three_sleeps(monkeypatch)

    result = CliRunner().invoke(serve.serve_cmd, ["--once"])

    assert not isinstance(result.exception, _StillLooping), "still polling after 3 failed polls"
    assert result.exit_code == 1


def test_s12_missing_token_is_named(monkeypatch):
    monkeypatch.delenv("SABNYX_TELEGRAM_TOKEN", raising=False)
    with pytest.raises(Exception, match="SABNYX_TELEGRAM_TOKEN"):
        telegram.get_updates(None)


def test_s12_serve_without_a_token_exits(tmp_vault, monkeypatch):
    from sabnyx.commands import serve

    monkeypatch.setenv("SABNYX_TELEGRAM_ALLOW", "1")
    monkeypatch.delenv("SABNYX_TELEGRAM_TOKEN", raising=False)
    _fail_after_three_sleeps(monkeypatch)

    result = CliRunner().invoke(serve.serve_cmd, ["--once"])

    assert not isinstance(result.exception, _StillLooping), result.output
    assert result.exit_code != 0


def test_serve_daemon_without_a_token_stops_before_serving(tmp_vault, monkeypatch):
    """The daemon path (no --once), which the systemd unit runs: a missing
    token ends serve at startup with exit 2. With --once a failed poll also
    exits, so only this test fails if the startup check goes."""
    from sabnyx.commands import serve

    monkeypatch.setenv("SABNYX_TELEGRAM_ALLOW", "1")
    monkeypatch.delenv("SABNYX_TELEGRAM_TOKEN", raising=False)
    monkeypatch.setattr(serve, "exit_cleanly_on_sigterm", lambda: None)  # in-process
    _fail_after_three_sleeps(monkeypatch)

    result = CliRunner().invoke(serve.serve_cmd, [])

    assert not isinstance(result.exception, _StillLooping), "the daemon kept polling"
    assert result.exit_code == 2
    assert "SABNYX_TELEGRAM_TOKEN is not set" in result.output
    assert "serving" not in result.output


# -- a token Telegram rejects ---------------------------------------------------------


def _telegram_answers(monkeypatch, status: int) -> None:
    """Every getUpdates gets this HTTP status: a real httpx response at the
    network boundary, so raise_for_status and the redaction run as live."""
    import httpx

    def get(url, params=None, timeout=None):
        return httpx.Response(status, request=httpx.Request("GET", url), json={"ok": False})

    monkeypatch.setattr(telegram.httpx, "get", get)


@pytest.mark.parametrize("status", [401, 404])
def test_serve_daemon_stops_when_telegram_rejects_the_token(tmp_vault, monkeypatch, status):
    from sabnyx.commands import serve

    monkeypatch.setenv("SABNYX_TELEGRAM_ALLOW", "1")
    monkeypatch.setenv("SABNYX_TELEGRAM_TOKEN", "123:made-up-and-rejected")
    monkeypatch.setattr(serve, "exit_cleanly_on_sigterm", lambda: None)  # in-process
    _telegram_answers(monkeypatch, status)
    _fail_after_three_sleeps(monkeypatch)

    result = CliRunner().invoke(serve.serve_cmd, [])

    assert not isinstance(result.exception, _StillLooping), "still polling with a rejected token"
    assert result.exit_code == 2
    assert f"HTTP {status}" in result.output
    assert "made-up-and-rejected" not in result.output  # the token stays redacted


@pytest.mark.parametrize("status", [409, 502])
def test_serve_daemon_keeps_retrying_other_http_errors(tmp_vault, monkeypatch, status):
    """409 (another poller holds the token) and a 5xx can clear by
    themselves: the daemon backs off and retries, as before."""
    from sabnyx.commands import serve

    monkeypatch.setenv("SABNYX_TELEGRAM_ALLOW", "1")
    monkeypatch.setenv("SABNYX_TELEGRAM_TOKEN", "123:made-up")
    monkeypatch.setattr(serve, "exit_cleanly_on_sigterm", lambda: None)
    _telegram_answers(monkeypatch, status)
    _fail_after_three_sleeps(monkeypatch)

    with pytest.raises(_StillLooping):
        CliRunner().invoke(serve.serve_cmd, [])


def test_serve_once_with_a_rejected_token_exits_2(tmp_vault, monkeypatch):
    """A configuration error, like a missing token: 2, not --once's 1."""
    from sabnyx.commands import serve

    monkeypatch.setenv("SABNYX_TELEGRAM_ALLOW", "1")
    monkeypatch.setenv("SABNYX_TELEGRAM_TOKEN", "123:made-up")
    _telegram_answers(monkeypatch, 401)

    result = CliRunner().invoke(serve.serve_cmd, ["--once"])

    assert result.exit_code == 2
    assert "the bot token was rejected" in result.output


def test_serve_url_with_empty_body_does_not_capture_or_call_llm(tmp_vault, monkeypatch):
    from sabnyx import services
    from sabnyx.commands import serve

    sent: list[tuple] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append((chat, text)))
    monkeypatch.setattr(serve, "telegram_fetch", lambda url: "   \n")
    monkeypatch.setattr(
        services.llm,
        "parse_structured",
        lambda **kw: (_ for _ in ()).throw(AssertionError("LLM must not be called on empty body")),
    )

    serve._dispatch_batch([_update(1, "https://example.com/spa")], {"555"})

    assert len(sent) == 1
    assert "no readable text" in sent[0][1]
    assert not list(tmp_vault["SOURCES"].rglob("*.md"))


def test_dispatch_surfaces_safe_provider_error_hint(tmp_vault, monkeypatch):
    import httpx

    from sabnyx.commands import serve

    sent: list[str] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append(text))

    req = httpx.Request("POST", "https://api.moonshot.ai/v1/chat/completions")
    resp = httpx.Response(
        404,
        request=req,
        text='{"error":{"message":"Not found the model kimi-k2.6 sk-secret","type":"resource_not_found_error"}}',
    )

    def boom(env):
        raise httpx.HTTPStatusError("404", request=req, response=resp)

    monkeypatch.setattr(serve, "handle", boom)
    serve._dispatch_batch([_update(1, "hello")], {"555"})

    assert sent == ["sorry, that failed: provider HTTP 404 (resource_not_found_error). (logged)"]
    assert "sk-secret" not in sent[0]


def test_dispatch_surfaces_timeout_and_anthropic_error_hints(tmp_vault, monkeypatch):
    import anthropic
    import httpx

    from sabnyx import llm
    from sabnyx.commands import serve

    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    cases = [
        (
            httpx.ReadTimeout("timed out"),
            "sorry, that failed: LLM request timed out. (logged)",
        ),
        (
            anthropic.APIStatusError(
                "overloaded",
                response=httpx.Response(529, request=req),
                body={"type": "error", "error": {"type": "overloaded_error"}},
            ),
            "sorry, that failed: provider HTTP 529 (overloaded_error). (logged)",
        ),
        (
            llm.StructuredOutputError("hit max_tokens=2048 before emitting content"),
            "sorry, that failed: model hit max_tokens before emitting output. (logged)",
        ),
    ]
    for exc, expected in cases:
        sent: list[str] = []
        monkeypatch.setattr(telegram, "send_message", lambda chat, text, _s=sent: _s.append(text))
        monkeypatch.setattr(serve, "handle", lambda env, _e=exc: (_ for _ in ()).throw(_e))
        serve._dispatch_batch([_update(1, "hello")], {"555"})
        assert sent == [expected]


def test_fetch_failure_surfaces_safe_http_and_content_hints(tmp_vault, monkeypatch):
    import email.message
    import urllib.error

    from sabnyx.commands import serve

    cases: list[tuple[Exception, str]] = [
        (
            urllib.error.HTTPError(
                "https://example.com/a", 403, "Forbidden", email.message.Message(), None
            ),
            "couldn't fetch that URL (HTTP 403).",
        ),
        (
            ValueError("not a text response (application/pdf); sources are text only"),
            "couldn't fetch that URL (not a text response).",
        ),
        (
            TimeoutError("timed out"),
            "couldn't fetch that URL (timed out).",
        ),
    ]
    for cause, expected in cases:
        sent: list[str] = []
        monkeypatch.setattr(telegram, "send_message", lambda chat, text, _s=sent: _s.append(text))

        def boom(url, _c=cause):
            raise RuntimeError(f"could not fetch {url}: {_c}") from _c

        monkeypatch.setattr(serve, "telegram_fetch", boom)
        serve._dispatch_batch([_update(1, "https://example.com/a")], {"555"})
        assert sent == [expected]
