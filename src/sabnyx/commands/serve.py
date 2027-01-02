"""`sabnyx serve` — drive the vault from Telegram (plan §Phase 6).

A long-poll loop that turns the second NormalizedEnvelope source into
vault actions. The envelope abstraction finally earns its keep: this
handler is channel-agnostic — it acts on envelopes, not on Telegram
payloads.

Trusted-sender model (the operator's choice): only SABNYX_TELEGRAM_ALLOW
user IDs are honored, and their captures auto-apply into intake/ (still
disposable, still triaged before atlas). Everything else is logged to the
ledger as wire.rejected and ignored — no reply, so the bot is not a spam
target.

Message routing (predictable, no LLM):
    /start | /help                             -> greeting (no capture)
    /ask <q>  | /q <q> | text ending in '?'   -> ask
    /status | /health                          -> health summary
    a bare http(s):// URL                      -> ingest the URL
    /remember <text> | /capture <text> | other -> ingest the text (capture)
"""

from __future__ import annotations

import io
import json
import re
import time
import urllib.error
from typing import Any

import click
import httpx
from rich.console import Console
from rich.markup import escape

from .. import ledger, llm, services, sources, spend
from ..adapters import telegram
from ..config import ingress_max_calls, ingress_window_minutes
from ..paths import ensure_tree
from ..schemas import NormalizedEnvelope
from ..spend import SpendCapExceeded
from ..util import VaultLocked, exit_cleanly_on_sigterm, vault_lock

ACTOR = "sabnyx-telegram"
_URL_RE = re.compile(r"^https?://\S+$")
# Matches /start or /help with an optional @botname suffix and/or a trailing argument.
# Examples: /start, /help, /start@your-bot, /start somedeeplink, /help@your-bot
_GREET_RE = re.compile(r"^/(start|help)(@\S+)?(\s.*)?$", re.IGNORECASE)
# Allowlist for provider error codes surfaced in chat (e.g. "resource_not_found_error").
_SAFE_ERROR_CODE_RE = re.compile(r"^[a-z0-9_.-]{1,48}$")


def _extract_error_type(body: Any) -> str | None:
    """Return a short machine error code/type from a provider JSON body, or None."""
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return None
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            code = err.get("type") or err.get("code")
            if isinstance(code, str) and _SAFE_ERROR_CODE_RE.fullmatch(code):
                return code
    return None


def _fetch_error_hint(exc: BaseException) -> str:
    """Safe, short reason for a URL fetch failure (never echoes raw paths/IPs)."""
    cause = exc.__cause__ or exc
    if isinstance(cause, urllib.error.HTTPError):
        return f"HTTP {cause.code}"
    if isinstance(cause, TimeoutError) or (
        isinstance(cause, urllib.error.URLError) and isinstance(cause.reason, TimeoutError)
    ):
        return "timed out"
    if isinstance(cause, ValueError):
        msg = str(cause)
        if msg.startswith("not a text response"):
            return "not a text response"
        if "body is binary" in msg:
            return "binary content"
        if msg.startswith("could not resolve host"):
            return "DNS lookup failed"
        if "internal/reserved" in msg or "non-http(s)" in msg:
            return "blocked URL"
    return ""


def _handler_error_hint(exc: BaseException) -> str:
    """Safe, short reason for a handler/LLM failure (never echoes paths/secrets)."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        err_type = _extract_error_type(exc.response.text)
        return f"provider HTTP {status} ({err_type})" if err_type else f"provider HTTP {status}"
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "LLM request timed out"
    if isinstance(exc, httpx.HTTPError):
        return "LLM connection error"
    if isinstance(exc, llm.StructuredOutputError):
        if "hit max_tokens=" in str(exc):
            return "model hit max_tokens before emitting output"
        return "model output failed validation"
    if isinstance(exc, llm.LLMBudgetError):
        return "LLM call budget exceeded"
    # Check Anthropic SDK errors lazily so non-Anthropic runs pay no import cost.
    if type(exc).__module__.startswith("anthropic"):
        import anthropic

        if isinstance(exc, anthropic.APIStatusError):
            err_type = _extract_error_type(exc.body)
            status = exc.status_code
            return f"provider HTTP {status} ({err_type})" if err_type else f"provider HTTP {status}"
        if isinstance(exc, anthropic.APITimeoutError):
            return "LLM request timed out"
        if isinstance(exc, anthropic.APIConnectionError):
            return "LLM connection error"
    return ""


_GREETING = (
    "👋 sabnyx — your vault over Telegram.\n"
    "• send a URL or text to capture it\n"
    "• /ask <question> — answer grounded in your vault\n"
    "• /status — vault health\n"
    "(/start and /help just show this.)"
)


def _quiet() -> Console:
    """A throwaway console whose output is discarded.

    Built per message, not shared at module scope: the writers want a console
    but we don't want their output. A fresh StringIO each call avoids unbounded
    growth over the server's lifetime (mirrors serve_http's _quiet)."""
    return Console(file=io.StringIO())


def classify(text: str) -> tuple[str, str]:
    """Map a message to (action, argument). Pure; no side effects."""
    t = text.strip()
    low = t.lower()
    parts = t.split(maxsplit=1)
    arg = parts[1].strip() if len(parts) > 1 else ""
    if _GREET_RE.match(t):
        return "greet", ""
    if low.startswith(("/ask", "/q ")) or low == "/q":
        return "ask", arg
    if low.startswith(("/status", "/health")):
        return "status", ""
    if low.startswith(("/remember", "/capture")):
        return "ingest_text", arg
    if _URL_RE.match(t):
        return "ingest_url", t
    if t.endswith("?"):
        return "ask", t
    return "ingest_text", t


def handle(env: NormalizedEnvelope) -> str:
    """Act on one trusted envelope; return the reply text. Writes are
    auto-applied (trusted sender). All paths reuse services.py — the same
    write path the CLI uses."""
    text = env.payload.get("text", "")
    action, arg = classify(text)

    # First thing for any LLM-using action, before the URL fetch, the
    # ledger write below, and vault_lock: a capped sender must get an
    # instant reply, never drive an outbound fetch or wait up to 120s on
    # the writer lock just to be refused. services.py's own gate (DEC-01 in
    # spend.py) still runs for a request that passes this one — a second,
    # intentional replay, not a bug.
    if action in ("ask", "ingest_url", "ingest_text"):
        try:
            spend.check_ingress_cap(ACTOR)
        except SpendCapExceeded as e:
            return str(e)

    ledger.append_event(
        plane="event",
        kind="wire.received",
        actor=ACTOR,
        subject=f"telegram:{env.source_id}",
        payload={"action": action, "actor": env.actor_raw, "kind": env.kind},
    )

    if action == "greet":
        return _GREETING

    if action == "status":
        return _status()

    if action == "ask":
        if not arg:
            return "ask what? send a question, or '/ask <question>'."
        try:
            result = services.answer_question(question=arg, actor=ACTOR)  # writes nothing
        except SpendCapExceeded as e:
            return str(e)
        reply = result.answer.answer
        if result.answer.cited:
            reply += "\n\ncited: " + ", ".join(f"[[{s}]]" for s in result.answer.cited)
        if result.answer.capture is not None:
            try:
                with vault_lock():
                    out = services.capture_answer(
                        result.answer.capture, question=arg, console=_quiet(), actor=ACTOR
                    )
            except VaultLocked:
                # The answer itself is still good — don't discard it over a
                # busy lock, just note the (non-critical) capture was skipped.
                reply += "\n\n(vault busy — not captured; try again shortly)"
            else:
                if out.kind == "written":
                    reply = _with_review_reminder(reply + f"\n\n(captured to {out.rel})")
                elif out.kind == "exists":
                    reply += f"\n\n(already captured as {out.rel})"
        return reply

    # ingest_url / ingest_text
    if action == "ingest_url":
        try:
            arg = sources.normalize_url(arg)
            body = telegram_fetch(arg)
        except Exception as e:  # noqa: BLE001 — generic reply; detail to the ledger only
            # Exception text can carry paths/provider detail — never echo it to
            # the chat (mirrors serve_http's generic-500 hardening).
            ledger.append_event(
                plane="event",
                kind="wire.errored",
                actor=ACTOR,
                subject=f"telegram:{env.source_id}",
                payload={"error": str(e), "action": "ingest_url"},
            )
            hint = _fetch_error_hint(e)
            return f"couldn't fetch that URL ({hint})." if hint else "couldn't fetch that URL."
        if not body.strip():
            return "that URL had no readable text."
        title, source_kind, source_url = arg, "web", arg
    else:
        if not arg:
            return "nothing to remember — send some text after /remember."
        body, title, source_kind, source_url = arg, services.title_from(arg), "manual", None

    return _ingest(body, title=title, source_kind=source_kind, source_url=source_url)


def telegram_fetch(url: str) -> str:
    """Indirection point so tests can stub URL fetching."""
    return sources.fetch_url(url)


def _ingest(text: str, *, title: str, source_kind: str, source_url: str | None) -> str:
    try:
        with vault_lock():
            head, written = services.ingest_text(
                text=text,
                title=title,
                source_kind=source_kind,
                source_url=source_url,
                console=_quiet(),
                actor=ACTOR,
            )
    except FileExistsError:
        return f"already captured something titled '{title}'."
    except VaultLocked as e:
        return str(e)
    except SpendCapExceeded as e:
        return str(e)
    if written:
        return _with_review_reminder(f"{head}\n\nfiled {len(written)}: " + ", ".join(written))
    return f"{head}\n\n(nothing new filed)"


def _with_review_reminder(reply: str) -> str:
    """End a reply that filed into intake with the review queue size: the
    reminder arrives exactly when the queue grows. Best effort, after the
    write and outside vault_lock."""
    n = services.review_count_or_zero()
    return f"{reply}\n({n} waiting for review)" if n else reply


def _status() -> str:
    """A terse health pulse, computed without the full health command."""
    p = services.vault_pulse()
    review = f" ({p['needs_review']} need you)" if p["needs_review"] else ""
    return (
        f"intake: {p['intake']}{review}  atlas: {p['atlas']}  "
        f"pending observations: {p['observations']}"
    )


def _dispatch_batch(updates: list[dict], trusted: set[str]) -> int:
    """Handle one batch of raw updates; return the next offset."""
    next_offset = 0
    for update in updates:
        next_offset = max(next_offset, int(update.get("update_id", 0)) + 1)
        env = telegram.envelope_for_update(update)
        if env is None:
            continue
        chat_id = env.payload.get("chat_id")
        # Fail closed: an empty allowlist rejects everyone (serve_cmd refuses
        # to start open, but the dispatch primitive must not trust-by-default
        # either — same posture as r1.check_bearer).
        if not trusted or env.actor_raw not in trusted:
            ledger.append_event(
                plane="event",
                kind="wire.rejected",
                actor=ACTOR,
                subject=f"telegram:{env.source_id}",
                payload={"actor": env.actor_raw, "reason": "not in allowlist"},
            )
            continue
        try:
            reply = handle(env)
        except Exception as e:  # noqa: BLE001 — never let one message kill the loop
            # Safe classified hint only — raw exception text (paths, keys, etc.)
            # goes to the ledger, never to the chat.
            hint = _handler_error_hint(e)
            reply = (
                f"sorry, that failed: {hint}. (logged)" if hint else "sorry, that failed. (logged)"
            )
            ledger.append_event(
                plane="event",
                kind="wire.errored",
                actor=ACTOR,
                subject=f"telegram:{env.source_id}",
                payload={"error": str(e)},
            )
        if chat_id is not None:
            try:
                telegram.send_message(chat_id, reply)
            except Exception as e:  # noqa: BLE001 — a failed send must not stall the offset
                # If this raised out of the batch, next_offset would never be
                # returned and the whole batch (LLM calls included) would be
                # re-fetched and re-run on the next poll. Ledger and move on.
                ledger.append_event(
                    plane="event",
                    kind="wire.errored",
                    actor=ACTOR,
                    subject=f"telegram:{env.source_id}",
                    payload={"error": str(e), "action": "send"},
                )
    return next_offset


def _acknowledge(offset: int | None, console: Console) -> None:
    """Confirm a handled batch to Telegram before a `--once` run exits.

    Telegram treats an update as confirmed only when getUpdates is next
    called with a higher offset. The daemon does that on its next poll; a
    `--once` run has no next poll, so without this call the following poller
    is handed the same updates and replies (and runs the LLM) a second time.
    Updates this call itself returns are not confirmed by it, so dropping
    them here loses nothing: the next poller receives them.
    """
    try:
        telegram.get_updates(offset, timeout=0)
    except Exception as e:  # noqa: BLE001 — same failure surface as the poll above
        console.print(
            f"[red]batch handled but not acknowledged:[/red] {escape(str(e))}; "
            "the next poll will receive these updates again"
        )
        raise SystemExit(1) from e


@click.command("serve")
@click.option("--once", is_flag=True, help="Drain the current backlog and exit (cron/testing).")
@click.option("--timeout", default=30, help="Long-poll timeout in seconds.")
def serve_cmd(once: bool, timeout: int) -> None:
    """Run the Telegram interface: long-poll, route, act, reply."""
    console = Console()
    ensure_tree()

    # Fail fast on a bad ingress cap setting at startup, not at the first
    # request — a typo'd SABNYX_INGRESS_MAX_CALLS/_WINDOW_MINUTES should
    # kill the process, not silently drift into "cap disabled."
    ingress_max_calls()
    ingress_window_minutes()

    trusted = telegram.allowlist()
    if not trusted:
        console.print(
            "[yellow]warning:[/yellow] SABNYX_TELEGRAM_ALLOW is empty — "
            "every sender would be trusted. Refusing to run open."
        )
        raise SystemExit(2)
    # A missing token is not transient: stop before "serving", so a unit
    # without one fails at once instead of polling and retrying forever.
    try:
        telegram.token()
    except ValueError as e:
        console.print(f"[red]{e}[/red]; serve cannot poll Telegram without it.")
        raise SystemExit(2) from e

    if not once:  # a --once run is not a daemon (and tests run it in-process)
        exit_cleanly_on_sigterm()
    console.print(f"[green]serving[/green] (trusted senders: {len(trusted)}). ctrl-c to stop.")
    offset: int | None = None
    while True:
        try:
            updates = telegram.get_updates(offset, timeout=timeout)
        except telegram.TokenRejected as e:
            # Like a missing token (exit 2 above): no retry fixes it.
            console.print(f"[red]{escape(str(e))}[/red]")
            raise SystemExit(2) from e
        except Exception as e:  # noqa: BLE001 — transient network; back off and retry
            if once:  # one pass, no retry: a cron run must end and say why
                console.print(f"[red]poll error:[/red] {escape(str(e))}")
                raise SystemExit(1) from e
            console.print(f"[dim]poll error: {e}; retrying in 5s[/dim]")
            time.sleep(5)
            continue
        if updates:
            offset = _dispatch_batch(updates, trusted)
        if once:
            if updates:
                _acknowledge(offset, console)
            break
