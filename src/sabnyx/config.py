"""Local credential loading for the operator's machine.

The operator keeps provider config and secrets (including ``MOONSHOT_API_KEY``)
in a gitignored ``.env`` file at the repo root.

``load_local_env()`` reads it into the process environment but never overrides
a variable that is already set, so a real environment variable (or CI secret)
always wins over an on-disk file. This is what lets ``sabnyx`` run zero-config
for a single user without a secrets manager, while staying safe to run in an
environment that injects its own credentials.
"""

from __future__ import annotations

import math
import os
from pathlib import Path

from ._dotenv import LOCAL_ENV_FILES, parse_dotenv  # re-exported for callers
from .paths import ROOT

# Default trusted source agents for deterministic auto-promote.
_DEFAULT_TRUSTED_SOURCES = {"sabnyx-ingest"}

# Default retrieval implementation behind the Retriever seam (retrieval.py).
_DEFAULT_RETRIEVER = "grep"

# Defaults for the ingress rolling-window LLM spend cap (spend.py).
_DEFAULT_INGRESS_MAX_CALLS = 60
_DEFAULT_INGRESS_WINDOW_MINUTES = 60


def retriever_name() -> str:
    """Return the retriever implementation name behind the Retriever seam.

    Reads ``SABNYX_RETRIEVER`` from the environment; defaults to ``grep``.
    Pure and side-effect-free beyond reading ``os.environ``.
    """
    return os.environ.get("SABNYX_RETRIEVER", "").strip() or _DEFAULT_RETRIEVER


def trusted_sources() -> set[str]:
    """Return the set of source_agent values trusted for auto-promotion.

    Reads ``SABNYX_TRUSTED_SOURCES`` (comma-separated) from the environment.
    If the variable is absent or empty, returns the default ``{"sabnyx-ingest"}``.

    Trust here means "provenance the operator has vetted", NOT "a channel that
    wrote the file". Only operator-supplied local input (``sabnyx-ingest``)
    is trusted by default. Remotely fetched or third-party content is stamped
    with distinct, non-trusted actors (``sabnyx-ingest-web`` for URL ingestion,
    ``sabnyx-telegram``, ``sabnyx-r1``) so prompt-injected content cannot
    auto-promote unattended into the authoritative atlas tier. Add an actor here
    only if you genuinely trust everything that channel produces.

    Pure and side-effect-free beyond reading ``os.environ``.
    """
    raw = os.environ.get("SABNYX_TRUSTED_SOURCES", "").strip()
    if not raw:
        return set(_DEFAULT_TRUSTED_SOURCES)
    return {s.strip() for s in raw.split(",") if s.strip()}


def _int_env(name: str, default: int, *, minimum: int | None = None) -> int:
    """Read an integer env var, failing loud on a bad value instead of
    silently falling back to `default`.

    `retriever_name`/`trusted_sources` above fall back silently because a
    bad value there just picks a different (still-working) retriever or
    trust set. An ingress spend cap is the opposite: a typo'd or
    out-of-range value here would silently remove the only bound on
    externally-triggered LLM spend, which must fail at startup, not drift
    unnoticed into "disabled." Absent/empty still returns `default` —
    only a *present and invalid* value raises.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        suffix = f" >= {minimum}" if minimum is not None else ""
        raise ValueError(f"{name}={raw!r}: must be an integer{suffix}") from None
    if minimum is not None and value < minimum:
        raise ValueError(f"{name}={raw!r}: must be an integer >= {minimum}")
    return value


def _float_env(name: str, default: float, *, positive: bool = False) -> float:
    """Read a finite float env var, failing loud on an invalid value."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        suffix = " > 0" if positive else ""
        raise ValueError(f"{name}={raw!r}: must be a finite number{suffix}") from None
    if not math.isfinite(value) or (positive and value <= 0):
        suffix = " > 0" if positive else ""
        raise ValueError(f"{name}={raw!r}: must be a finite number{suffix}")
    return value


def ingress_max_calls() -> int:
    """Rolling-window LLM call ceiling for ingress actors (spend.py).

    Reads ``SABNYX_INGRESS_MAX_CALLS`` from the environment; defaults to 60.
    A value ``<= 0`` disables the cap (by design — this is the documented
    escape hatch, unlike an invalid value). Raises ``ValueError`` if the
    variable is set to something that isn't an integer.
    """
    return _int_env("SABNYX_INGRESS_MAX_CALLS", _DEFAULT_INGRESS_MAX_CALLS)


def ingress_window_minutes() -> int:
    """Rolling-window size (minutes) for the ingress LLM spend cap.

    Reads ``SABNYX_INGRESS_WINDOW_MINUTES`` from the environment; defaults
    to 60. Raises ``ValueError`` if set to something that isn't an integer
    ``>= 1`` — unlike ``ingress_max_calls``, 0 has no "disabled" meaning
    here: a zero-minute window makes `cutoff == now`, so no past call is
    ever "in window" and the cap silently never trips. Disabling the cap on
    purpose is `SABNYX_INGRESS_MAX_CALLS<=0`; a zero window is just a typo.
    """
    return _int_env("SABNYX_INGRESS_WINDOW_MINUTES", _DEFAULT_INGRESS_WINDOW_MINUTES, minimum=1)


def load_local_env(root: Path | None = None) -> list[str]:
    """Load LOCAL_ENV_FILES from ``root`` into ``os.environ`` via setdefault.

    Returns the names of variables newly set (handy for diagnostics). A
    variable already in the environment is left untouched — explicit always
    beats on-disk.
    """
    root = root or ROOT
    loaded: list[str] = []
    for name in LOCAL_ENV_FILES:
        p = root / name
        if not p.is_file():
            continue
        for key, value in parse_dotenv(p.read_text(encoding="utf-8")).items():
            if key not in os.environ:
                os.environ[key] = value
                loaded.append(key)
    return loaded
