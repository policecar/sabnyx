"""Headless orchestration shared by the CLI commands and the wire adapters.

One write path for ingest and ask, so the terminal and the chat interface
can never drift. Input acquisition, gating, and presentation stay with the
caller; this module owns the model calls, the validated writes, the
provenance log, and the ledger trail. Console is injected so callers can
route progress to a terminal or a string buffer.

@decision DEC-01: promote_file is a service function, not a CLI concern
@rationale: `sabnyx tend` and `sabnyx promote` both need the same promote
  logic; extracting it here prevents duplication and keeps CLI code thin.
@decision DEC-02: auto_promote_decision is pure (no IO)
@rationale: Six boolean gates that depend only on passed-in data → fully
  unit-testable with no fixtures, no filesystem, no monkeypatching.
@decision DEC-03: promote_file rolls back only before atlas.promoted is written
@rationale: ADR 0008. A pre-write failure of that append leaves no event, so
  removing the new page restores the pre-call state and a retry works. From
  the first write(2) on, the event may be on disk: nothing is undone, and the
  reweave queue (derived from atlas.promoted) carries the owed work. A Ctrl-C
  stays a KeyboardInterrupt even if the rollback fails, so tend's per-file
  `except Exception` cannot swallow it.
@decision DEC-04: the review queue is defined by frontmatter, not the ledger
@rationale: An intake file needs the operator iff its source_agent is not
  trusted (the same test as Gate 6), or its frontmatter does not load. That
  is readable from the file alone, so review_count() stays cheap enough for
  every /status poll and capture reply; only review_queue() replays the
  ledger, for ordering and the LLM's suggested type.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from datetime import date as date_cls
from pathlib import Path

from pydantic import ValidationError
from rich.console import Console

from . import config, context, fm, ledger, llm, paths, retrieval, sources, spend, util, writers
from . import observations as obs
from .schemas import AskAnswer, IngestChangeset, ModelRole, ProposedIntake, TriageBatch
from .util import extract_wikilinks, slugify

# Channel/provenance actors. The `source_agent` stamped on an intake file IS its
# provenance-trust level for unattended auto-promotion (see config.trusted_sources
# and auto_promote_decision's Gate 6). Only operator-vetted provenance belongs in
# the trusted set: ACTOR_INGEST is for content the operator hands in directly
# (local file / stdin). Content fetched from a remote/untrusted origin must use a
# DISTINCT, non-trusted actor so a prompt-injected `bookmark`/`paper` intake can't
# auto-promote into the authoritative atlas tier unattended.
ACTOR_INGEST = "sabnyx-ingest"  # trusted: operator-supplied local source
ACTOR_INGEST_WEB = "sabnyx-ingest-web"  # NOT trusted: remotely fetched URL content
ACTOR_ASK = "sabnyx-ask"
ACTOR_TEND = "sabnyx-tend"


# -- shared interface helpers ---------------------------------------------------
# Used by every channel (CLI, Telegram serve, R1 serve-http) so the title and
# pulse logic lives once. Channel commands format the results their own way.


def title_from(text: str, n: int = 8) -> str:
    """A short title from the first few words of a captured message."""
    words = text.split()
    return " ".join(words[:n]) if words else "untitled"


def vault_pulse() -> dict[str, int]:
    """A terse vault pulse: counts of intake, atlas, pending observations, and
    intake that needs the operator (review_count).

    Computed without the full health command. Cost: the observation count
    parses every observation file on each poll (observations.load_all), and
    nothing bounds the file count or the poll rate (the ingress cap limits
    LLM calls only; /status is bearer-authenticated, not rate-limited). An
    mtime-keyed cache is the fix if that ever matters.
    """
    return {
        "intake": len(list(paths.INTAKE.glob("*.md"))),
        "atlas": sum(1 for _ in paths.ATLAS.rglob("*.md")),
        "observations": len(obs.observations()),
        "needs_review": review_count(),
    }


# -- review queue -----------------------------------------------------------------
# Intake that tend will never promote unattended: untrusted provenance (Gate 6)
# or frontmatter that does not load. It waits for the operator.

# The operator's review step, named by every reminder.
REVIEW_CMD = "sabnyx tend --retriage --threshold 1"


@dataclass(frozen=True)
class ReviewItem:
    path: Path
    slug: str  # path.stem
    created_at: datetime  # intake_created_at()
    intake_type: str | None  # None when frontmatter is invalid
    description: str | None
    source_agent: str | None
    suggested_type: str | None  # the LLM's atlas_type, from a current decision only
    reason: str | None


def intake_created_at(path: Path, created_ts: dict[str, datetime]) -> datetime:
    """When an intake file was created, timezone-aware. Falls through on a miss:

    1. the ledger's ``intake.created`` ts for this subject (``created_ts``,
       first event wins) — independent of any later frontmatter edit;
    2. frontmatter ``created`` / ``source_date``, when the frontmatter loads;
    3. file mtime, for a file whose frontmatter is missing or invalid —
       ordering only, never treated as knowledge data.
    """
    ts = created_ts.get(str(path.relative_to(paths.DATA_ROOT)))

    if ts is None:
        meta = _intake_meta(path)
        if meta is not None:
            raw = meta.get("created") or meta.get("source_date")
            try:
                if isinstance(raw, str):
                    ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                elif isinstance(raw, datetime):
                    ts = raw
                elif isinstance(raw, date_cls):
                    ts = datetime(raw.year, raw.month, raw.day, tzinfo=UTC)
            except ValueError:
                # A hand-edited or legacy non-ISO `created` falls to mtime;
                # it must not abort the caller.
                ts = None

    if ts is None:
        ts = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    elif ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts


def _intake_meta(path: Path) -> dict | None:
    """The file's frontmatter, or None when it does not load. Never raises:
    a broken file is the operator's to look at, not a reason to fail."""
    try:
        meta, _body, _kind = fm.load(path)
    except Exception:  # noqa: BLE001 — any failure means "operator must look"
        return None
    return meta


def _needs_review(meta: dict | None, trusted: set[str]) -> bool:
    return meta is None or meta.get("source_agent") not in trusted


def review_count() -> int:
    """How many intake files wait for the operator. Frontmatter only, no ledger.

    Parses every intake file per call (each /status poll, each capture reply).
    An mtime-keyed cache is the fix if that ever matters.
    """
    trusted = config.trusted_sources()
    return sum(1 for p in paths.INTAKE.glob("*.md") if _needs_review(_intake_meta(p), trusted))


def review_count_or_zero() -> int:
    """review_count() for a capture reply: the reminder is best effort, so a
    failure yields 0 (no reminder) and never breaks the reply it rides on."""
    try:
        return review_count()
    except Exception:  # noqa: BLE001 — the capture already succeeded
        return 0


def review_reminder() -> str | None:
    """The CLI's line after a capture: the queue size and the command that
    works it off. None when nothing waits (or the count failed)."""
    n = review_count_or_zero()
    return f"{n} waiting for review — {REVIEW_CMD}" if n else None


def review_queue() -> list[ReviewItem]:
    """The intake files that wait for the operator, oldest first (then slug).

    One ledger replay supplies creation times and each subject's latest
    triage.decided. Its suggested type and reason are used only while its
    content_hash matches the file: an edited file has no current suggestion.
    """
    trusted = config.trusted_sources()
    pending: list[tuple[Path, dict | None]] = []
    for p in sorted(paths.INTAKE.glob("*.md")):
        meta = _intake_meta(p)
        if _needs_review(meta, trusted):
            pending.append((p, meta))
    if not pending:
        return []

    created_ts: dict[str, datetime] = {}
    decisions: dict[str, dict] = {}
    for e in ledger.replay():
        if e.kind == "intake.created":
            created_ts.setdefault(e.subject, e.ts)
        elif e.kind == "triage.decided":
            decisions[e.subject] = e.payload

    items: list[ReviewItem] = []
    for p, meta in pending:
        decision = decisions.get(str(p.relative_to(paths.DATA_ROOT)))
        if decision is not None and decision.get("content_hash") != util.file_hash(p):
            decision = None
        items.append(
            ReviewItem(
                path=p,
                slug=p.stem,
                created_at=intake_created_at(p, created_ts),
                intake_type=meta.get("type") if meta else None,
                description=meta.get("description") if meta else None,
                source_agent=meta.get("source_agent") if meta else None,
                suggested_type=decision.get("atlas_type") if decision else None,
                reason=decision.get("reason") if decision else None,
            )
        )
    items.sort(key=lambda i: (i.created_at, i.slug))
    return items


# -- promote (reusable service) -------------------------------------------------


def atlas_page_for(slug: str) -> Path | None:
    """The atlas page named `slug`, case ignored, in any type folder.

    The slug index (context.slug_index) keys pages by lowercased stem
    across the whole atlas, so two pages with one name are one page to
    every consumer and the second is shadowed.
    """
    from .paths import ATLAS

    key = slug.lower()
    return next((p for p in sorted(ATLAS.rglob("*.md")) if p.stem.lower() == key), None)


def promote_file(
    source: Path,
    atlas_type: str,
    *,
    last_verified: str | None = None,
    actor: str = "sabnyx-cli",
) -> Path:
    """Promote an intake file to atlas/<atlas_type>/<slug>.md.

    Contains the core logic extracted from commands/promote.py.
    Callers are responsible for the guards:
      - source must be under INTAKE
      - kind must be "intake"
    This function writes, validates, rolls back on failure, unlinks the
    source, appends the knowledge log, and emits ledger events.

    Returns the destination Path.
    Raises RuntimeError when an atlas page already has the slug, in any
    type folder (never overwrites or shadows the atlas tier), or on
    validation failure (the file this
    call wrote — and only that file — is rolled back). The same rollback
    runs when the atlas.promoted append fails before writing (ADR 0008);
    from that append on, nothing is rolled back and the intake source is
    kept on any failure (see the commit-point comment below).
    """
    from . import fm
    from .paths import ATLAS_TYPE_DIRS, DATA_ROOT

    meta, body, _kind = fm.load(source)

    dest_dir = ATLAS_TYPE_DIRS[atlas_type]
    dest = dest_dir / source.name
    # Refuse a taken slug: a duplicate reaching this point (e.g. an
    # LLM-triaged gate-5 deferral) must never replace a durable atlas file,
    # nor add a second page under the same name in another type folder, and
    # the rollback below may only unlink what THIS call created.
    existing = atlas_page_for(source.stem)
    if existing is not None:
        rel = existing.relative_to(DATA_ROOT)
        if existing == dest:
            raise RuntimeError(f"destination already exists: {rel} — refusing to overwrite")
        raise RuntimeError(
            f"slug {source.stem!r} is taken by {rel} — refusing to create a second page with it"
        )
    today = date_cls.today().isoformat()

    new_meta = {
        "type": atlas_type,
        "description": meta["description"],
        "tags": meta.get("tags", []),
        "status": "final",
        "promoted_from": str(source.relative_to(DATA_ROOT)),
        "promoted_date": today,
        "last_verified": last_verified or today,
        "proof": None,
    }

    # Preserve source provenance as HTML comments in the body (round-trip).
    provenance_lines = []
    if src_url := meta.get("source_url"):
        provenance_lines.append(f"<!-- source-url: {src_url} -->")
    if src_date := meta.get("source_date"):
        provenance_lines.append(f"<!-- source-date: {src_date} -->")
    if meta.get("source"):
        provenance_lines.append(f"<!-- source-kind: {meta['source']} -->")
    provenance = ("\n".join(provenance_lines) + "\n\n") if provenance_lines else ""

    # Add an empty Related marker block for future reweave passes.
    related_block = "\n\n## Related\n\n<!-- BEGIN sabnyx:related -->\n<!-- END sabnyx:related -->\n"
    new_body = provenance + body.rstrip() + related_block

    fm.write(dest, new_meta, new_body)

    # Validate what we wrote, before touching the source
    try:
        fm.load(dest)
    except fm.FrontmatterError as e:
        dest.unlink()
        raise RuntimeError(f"wrote invalid atlas file, rolled back: {e}") from e

    # Ledger BEFORE unlinking the source: the atlas.promoted append is the
    # commit point (DEC-03). Every later step can fail on its own, and none is
    # rolled back:
    #   - reweave.proposed missing: the source is kept, and the reweave queue
    #     still holds this page, because reweave._pending_targets counts
    #     atlas.promoted as pending. The explicit intent is redundant for
    #     recovery; it is kept as the intent-plane record.
    #   - unlink failed: the source stays next to its atlas page, and a
    #     re-promote is refused as a duplicate. Not cleaned up automatically.
    #     tend's pass 1 prints a gate-5 deferral for it on every run; pass 2
    #     sends it to triage at most once per file content (a promote verdict
    #     is ledgered as skipped_atlas_dup), then remembers the decision.
    #   - knowledge-log append failed: runs after the unlink, so the source is
    #     already gone and the promotion stands without its log line. Nothing
    #     reports this; health's Gate 3 reads the page's promoted_from.
    # Far better than the inverse (file moved, no ledger record, lost reweave).
    src_rel = str(source.relative_to(DATA_ROOT))
    dest_rel = str(dest.relative_to(DATA_ROOT))
    try:
        ledger.append_event(
            kind="atlas.promoted",
            actor=actor,
            subject=dest_rel,
            payload={
                "from": src_rel,
                "as": atlas_type,
                "description": meta["description"],
                "source_url": meta.get("source_url"),
            },
        )
    except (ledger.LedgerWriteError, ledger.LedgerWriteInterrupted):
        raise  # the line may be on disk: the promotion stands (ADR 0008)
    except (Exception, KeyboardInterrupt) as ledger_err:
        # No byte reached the ledger (ADR 0008), so remove the page this call
        # wrote: the vault is back to its pre-call state and a retry works.
        try:
            dest.unlink()
        except Exception as undo_err:
            detail = (
                f"{dest_rel}: ledger append failed ({ledger_err!r}) and removing the "
                f"new atlas page failed too ({undo_err!r}); the page is left with no "
                "atlas.promoted event (reconcile lists it as unledgered)"
            )
            if isinstance(ledger_err, KeyboardInterrupt):
                # An interrupt stays an interrupt: tend wraps each promote in
                # `except Exception`, which would swallow a RuntimeError and
                # carry on. The rollback failure rides along as a note.
                ledger_err.add_note(detail)
                raise ledger_err from None
            # undo_err.__context__ is ledger_err: both are in the chain.
            raise RuntimeError(detail) from undo_err
        raise

    # Emit a reweave prompt as a separate event (not an action yet).
    ledger.append_event(
        plane="intent",
        kind="reweave.proposed",
        actor=actor,
        subject=dest_rel,
        payload={
            "description": meta["description"],
            "tags": meta.get("tags", []),
            "prompt": (
                "now that this file exists, what existing atlas files should "
                "link to it or be updated by it? look for contradictions and "
                "bridge links; propose additions to the Related marker block "
                "and write observations for conflicts."
            ),
        },
    )

    # Remove the intake source (the move is now committed on the ledger).
    source.unlink()

    # Provenance log (Gate 3 materia) — through the one shared writer so every
    # operation keeps the same grep contract: `grep "^# \[" knowledge-log.md`.
    writers.append_knowledge_log(
        "promote", source.stem, {"from": src_rel, "to": dest_rel, "type": atlas_type}
    )

    return dest


# -- reconciliation (ledger vs filesystem) -------------------------------------


@dataclass
class Reconciliation:
    """Drift between the ledger's record of promotions and the actual atlas/.

    The ledger is an append-only audit of *agent* actions, not an event-sourced
    mirror of the vault — git is the source of truth, and a manual file edit
    produces no event. This surfaces where the two disagree.
    """

    unledgered: list[str]  # atlas files with no atlas.promoted event (manual/pre-ledger)
    orphaned: list[str]  # atlas.promoted subjects whose file is now missing

    @property
    def clean(self) -> bool:
        return not self.unledgered and not self.orphaned


def reconcile_atlas() -> Reconciliation:
    """Diff `atlas.promoted` ledger subjects against the files under atlas/.

    Read-only: replays the ledger and walks the filesystem, mutating nothing.
    Both sides use DATA_ROOT-relative paths so the comparison is apples-to-apples.

    An `atlas.removed` event (subject = the DATA_ROOT-relative file path) is
    the compensating record for a legitimate deletion (SPEC §10) — it takes
    the file back out of the expected set, in ledger order, so a deliberate
    removal doesn't stay red forever.

    `clean` means only that atlas files and promotion events agree. It does
    not mean every promotion finished: a promotion interrupted after its
    `atlas.promoted` append is clean here, and its owed reweave is found by
    the reweave queue (commands/reweave.py::_pending_targets) instead.
    """
    promoted: set[str] = set()
    for e in ledger.replay():
        if e.kind == "atlas.promoted":
            promoted.add(e.subject)
        elif e.kind == "atlas.removed":
            promoted.discard(e.subject)
    actual: set[str] = {
        str(p.relative_to(paths.DATA_ROOT)) for p in paths.ATLAS.rglob("*.md") if p.is_file()
    }
    return Reconciliation(
        unledgered=sorted(actual - promoted),
        orphaned=sorted(promoted - actual),
    )


@dataclass(frozen=True)
class ObservationReconciliation:
    """Observation files whose lifecycle the ledger does not record.

    Both lists warn, never fail: observations dropped by hand (AGENTS §4)
    legitimately have no `observation.created`, and pre-ledger closures have
    no `observation.resolved`.
    """

    pending_without_created: list[str]  # rels, sorted
    resolved_without_resolved: list[str]  # rels, sorted


def reconcile_observations() -> ObservationReconciliation:
    """Diff observation files against their ledger events, by rel.

    Read-only. A pending file needs an `observation.created` whose subject
    is its rel; a non-pending file needs an `observation.resolved` whose
    subject is its rel (resolve/archive transition in place, so the rel does
    not change). Malformed files are skipped: health reports them. Subjects
    are compared as strings only; no path is built from one.
    """
    created: set[str] = set()
    resolved: set[str] = set()
    for e in ledger.replay():
        if e.kind == "observation.created":
            created.add(e.subject)
        elif e.kind == "observation.resolved":
            resolved.add(e.subject)
    valid, _malformed = obs.load_all()
    return ObservationReconciliation(
        pending_without_created=sorted(
            o.rel for o in valid if o.fm.status == "pending" and o.rel not in created
        ),
        resolved_without_resolved=sorted(
            o.rel for o in valid if o.fm.status != "pending" and o.rel not in resolved
        ),
    )


# -- auto-promote gate (pure, no IO) -------------------------------------------


# Map intake types to their atlas counterpart (deterministic tier).
# Types absent from this map are not auto-promotable.
_AUTO_PROMOTE_TYPE_MAP: dict[str, str] = {
    "bookmark": "reference",
    "paper": "reference",
}

# These types require LLM judgment or are temporal — not auto-promotable.
_LLM_TIER_TYPES = frozenset({"note", "thought"})
_TEMPORAL_TYPES = frozenset({"meeting-extract", "observation"})

_REQUIRED_FIELDS = frozenset({"type", "description", "source", "status"})


@dataclass
class AutoPromoteDecision:
    """Result of the deterministic auto-promote gate check.

    promotable=True means all six gates passed.
    atlas_type is set only when promotable=True.
    reasons records why any gate failed (or a success note).
    """

    promotable: bool
    atlas_type: str | None
    reasons: list[str] = field(default_factory=list)


def auto_promote_decision(
    meta: dict,
    kind: str,
    *,
    trusted: set[str],
    atlas_slugs: set[str],
    source_slug: str,
) -> AutoPromoteDecision:
    """Evaluate an intake file against all six auto-promote gates.

    Pure function — no IO, no filesystem, no ledger.

    Gates (all must pass for promotable=True):
      1. Promotable type: bookmark/paper → reference. note/thought deferred
         to LLM tier. meeting-extract/observation never auto-promoted.
      2. Not temporal (meeting-extract excluded explicitly).
      3. Required fields present: type, description, source, status.
      4. len(description) >= 30.
      5. source_slug not already in atlas_slugs (no duplicate).
      6. meta.get("source_agent") in trusted.

    Gate 6 is also honoured by the LLM triage tier (commands/tend.py's
    "promote" branch): an LLM "promote" verdict for an untrusted
    source_agent is deferred for operator review, never auto-applied.
    """
    intake_type = meta.get("type", "")
    reasons: list[str] = []

    # Gate 1 + 2: promotable type / not temporal
    if kind == "observation":
        return AutoPromoteDecision(
            promotable=False, atlas_type=None, reasons=["observations are never auto-promoted"]
        )
    if intake_type in _TEMPORAL_TYPES:
        return AutoPromoteDecision(
            promotable=False, atlas_type=None, reasons=["temporal type → not auto-promotable"]
        )
    if intake_type in _LLM_TIER_TYPES:
        return AutoPromoteDecision(
            promotable=False, atlas_type=None, reasons=["needs judgment → LLM tier"]
        )
    atlas_type = _AUTO_PROMOTE_TYPE_MAP.get(intake_type)
    if atlas_type is None:
        return AutoPromoteDecision(
            promotable=False,
            atlas_type=None,
            reasons=[f"unknown type {intake_type!r} → not auto-promotable"],
        )

    # Gate 3: required fields present
    missing = [f for f in _REQUIRED_FIELDS if not meta.get(f)]
    if missing:
        reasons.append(f"missing required fields: {', '.join(sorted(missing))}")

    # Gate 4: description length
    desc = meta.get("description", "")
    if len(desc) < 30:
        reasons.append(f"description too short ({len(desc)} < 30 chars)")

    # Gate 5: no duplicate slug
    if source_slug in atlas_slugs:
        reasons.append(f"slug {source_slug!r} already exists in atlas")

    # Gate 6: trusted source_agent
    source_agent = meta.get("source_agent", "")
    if source_agent not in trusted:
        reasons.append(f"source_agent {source_agent!r} not in trusted set")

    if reasons:
        return AutoPromoteDecision(promotable=False, atlas_type=None, reasons=reasons)

    return AutoPromoteDecision(promotable=True, atlas_type=atlas_type, reasons=[])


# -- LLM triage tier -----------------------------------------------------------

TRIAGE_TASK_SYSTEM = """You are the triage agent for this vault. Given a list of intake files
with their metadata and descriptions, propose a routing decision for each.

Rules:
- action "promote": the file has durable value and should be promoted to atlas/.
  Set atlas_type to "concept" (analytical, structural knowledge), "reference"
  (a source, link, or dataset), or "idea" (hypothetical, speculative thought).
- action "keep": the file may have future value but is not ready to promote.
  Leave it in intake/ for manual review.
- action "discard": the file has no lasting value (noise, duplicate, superseded).
  We never delete automatically — this is a note for the operator.
- Be conservative: when uncertain, prefer "keep" over "discard".
- reason: one concise sentence explaining the decision.
Return a TriageBatch with one TriageItem per input file."""


def triage_batch(files: list[Path], *, role: ModelRole = "standard") -> TriageBatch:
    """Run a batched LLM triage pass over `files`.

    Assembles a description of each file's metadata, calls parse_structured
    to get per-item routing decisions, and ledgers the intent. Does not write
    or move any files — the caller applies decisions.
    """
    from . import fm

    lines: list[str] = []
    for p in files:
        try:
            meta, _body, _kind = fm.load(p)
        except Exception as e:
            lines.append(f"- slug: {p.stem}  [INVALID: {e}]")
            continue
        lines.append(
            f"- slug: {p.stem}\n"
            f"  type: {meta.get('type', '?')}\n"
            f"  description: {meta.get('description', '')}\n"
            f"  source_agent: {meta.get('source_agent', '')}\n"
            f"  tags: {', '.join(meta.get('tags', []))}"
        )

    user = "## Intake files to triage\n\n" + "\n".join(lines)

    ledger.append_event(
        plane="intent",
        kind="triage.llm",
        actor=ACTOR_TEND,
        subject="intake/",
        payload={"file_count": len(files), "role": role},
    )

    return llm.parse_structured(
        task_system=TRIAGE_TASK_SYSTEM,
        user=user,
        output_format=TriageBatch,
        role=role,
        actor=ACTOR_TEND,
        purpose="triage:batch",
    )


DEPTH_GUIDANCE = {
    "shallow": "This is a short source. Extract concisely: usually one intake file "
    "with a tight summary. Do not pad.",
    "standard": "Standard-length source. Extract the core claims and anything the "
    "operator would want to find again.",
    "standard-plus": "Dense source. Extract thoroughly: distinct concepts may warrant "
    "separate intake files.",
    "deep": "Long-form source (paper/book-length). Extract section by section: key "
    "points, argument structure, and distinct concepts as separate intake files.",
}

INGEST_TASK_SYSTEM = """You are the intake agent for this vault. Given one raw source and an
index of what the vault already contains, produce an IngestChangeset.

Rules, in addition to the SPEC and ROUTING contract above:

- Propose intake files only. You never write to atlas/; promotion is a separate
  human-gated step. This is a containment boundary, not a suggestion.
- The `description` field is the most load-bearing field in the vault: 30-200
  chars, distinct from the title, answering "what is this and why would I
  search for it?". Dense, specific, no marketing language.
- Check the atlas index before proposing anything. If the source's content is
  already covered by an existing atlas entry, do NOT duplicate it — propose an
  observation (category: connection) naming the existing file instead.
- If the source contradicts a claim suggested by an existing description,
  propose an observation (category: contradiction) with exactly two files in
  `involves`: the existing file and the intake file you propose for the source.
- If the source references an entity the vault clearly lacks, you may note a
  gap observation. Be conservative: observations are cheap but not free.
- Bodies are plain markdown, no frontmatter, no leading H1 (the writer adds
  the title). Terse but not curt; specific over abstract.
- Titles become kebab-case slugs; keep them phrase-like, atemporal, no dates."""

ASK_TASK_SYSTEM = """You are the surfacing agent for this vault: you answer the operator's
questions from the compiled knowledge provided. Produce an AskAnswer.

Rules, in addition to the SPEC and ROUTING contract above:

- Ground the answer in the vault. Cite every claim drawn from a vault file as a
  [[wikilink]] to its slug, inline where the claim is made, and list those
  slugs in `cited`. Only cite slugs that appear in the material provided.
- If the vault does not cover (part of) the question, say so plainly and keep
  any general-knowledge additions clearly marked as such. Never imply vault
  support for an unsupported claim.
- Set `capture` ONLY when answering produced durable, novel insight: a
  synthesis across files, a connection not yet recorded, a decision. A capture
  must add something no existing file's description already covers. Simple
  lookups, restatements of one file, and negative results get capture = null.
- A capture follows intake conventions: type is usually `thought` (synthesis,
  decision) or `note`; description is one dense sentence of STRICTLY 30-200
  characters (never exceed 200), distinct from the title; body terse, specific,
  with [[wikilinks]] to the files it builds on.
- Answer voice: terse but not curt; specific over abstract; no filler."""


# -- ingest -----------------------------------------------------------------------------


@dataclass
class IngestProposal:
    changeset: IngestChangeset
    depth: str
    role: ModelRole


def build_ingest_proposal(
    *,
    text: str,
    title: str,
    source_kind: str,
    source_url: str | None,
    src_rel: str,
    role_override: ModelRole | None = None,
    actor: str = ACTOR_INGEST,
) -> IngestProposal:
    """Classify depth, assemble vault context, run the extraction call,
    ledger the proposal. Writes nothing."""
    depth = sources.classify_depth(text, source_url=source_url)
    role = role_override or llm.role_for_depth(depth)

    user = (
        f"{context.description_index(paths.ATLAS, 'Atlas index (durable knowledge already in the vault)')}\n\n"
        f"{context.description_index(paths.INTAKE, 'Intake queue (already captured, awaiting triage)')}\n\n"
        f"## Extraction depth\n{DEPTH_GUIDANCE[depth]}\n\n"
        f"## Source ({source_kind}"
        + (f", {source_url}" if source_url else "")
        + f": {title})\n\n{text}"
    )
    changeset = llm.parse_structured(
        task_system=INGEST_TASK_SYSTEM,
        user=user,
        output_format=IngestChangeset,
        role=role,
        actor=actor,
        purpose=f"ingest:{slugify(title)}",
    )
    ledger.append_event(
        plane="intent",
        kind="ingest.proposed",
        actor=actor,
        subject=src_rel,
        payload={
            "summary": changeset.summary,
            "intake_count": len(changeset.intake_files),
            "observation_count": len(changeset.observations),
            "depth": depth,
            "role": role,
        },
    )
    return IngestProposal(changeset=changeset, depth=depth, role=role)


def apply_ingest(
    proposal: IngestProposal,
    *,
    title: str,
    source_kind: str,
    source_url: str | None,
    src_rel: str,
    console: Console,
    actor: str = ACTOR_INGEST,
) -> tuple[list[str], list[str]]:
    """Write the proposed intake files + observations, log provenance,
    ledger ingest.applied. Returns (relative paths written, relative paths of
    intake files that already hold a proposed file's text, so it was skipped)."""
    written: list[str] = []
    duplicates: list[str] = []
    # The intake notes that stand for this extraction, by path and text
    # identity: the ones it wrote and the ones already holding a proposed
    # text. ingest_text reads this back to tell a pending note from a file
    # that merely has its name (see `writers.intake_text_hash`).
    notes: dict[str, str | None] = {}
    trailer = f"<!-- source-id:sabnyx-sources:{Path(src_rel).name} -->"
    for pi in proposal.changeset.intake_files:
        intake = writers.write_intake(
            pi,
            actor=actor,
            source=source_kind,
            source_url=source_url,
            trailer=trailer,
            console=console,
        )
        if intake.kind == "written":
            written.append(intake.rel)
        elif intake.kind == "exists":
            duplicates.append(intake.rel)
        if intake.path is not None and intake.kind in ("written", "exists"):
            notes[intake.rel] = writers.intake_text_hash(intake.path)
    outcomes: list[writers.WriteOutcome] = []
    for ob in proposal.changeset.observations:
        out = writers.write_observation(ob, producer="ingest", actor=actor, console=console)
        outcomes.append(out)
        if out.kind in ("written", "reopened"):
            written.append(out.rel)

    writers.append_knowledge_log(
        "ingest",
        title,
        {
            "source": src_rel,
            "url": source_url,
            "depth": proposal.depth,
            "files": ", ".join(written) or "none",
        },
    )
    ledger.append_event(
        kind="ingest.applied",
        actor=actor,
        subject=src_rel,
        payload={"written": written, "notes": notes},
    )
    # One run = one ingest apply (IDD §6): dismissed signals it met are
    # counted once each, after ingest.applied.
    writers.ledger_suppressed(outcomes, actor=actor)
    return written, duplicates


def record_ingest_failure(src_rel: str, *, actor: str, reason: str) -> None:
    """Ledger an ingest that did not produce derived knowledge.

    The raw artifact is retained: ADR 0005 makes sources immutable audit input
    and promises they remain available for re-extraction. Retry paths reuse the
    identical capture instead of deleting and recreating it.
    """
    ledger.append_event(
        kind="ingest.failed",
        actor=actor,
        subject=src_rel,
        payload={"reason": reason[:500], "capture_retained": True},
    )


def ingest_text(
    *,
    text: str,
    title: str,
    source_kind: str,
    source_url: str | None,
    console: Console,
    actor: str = ACTOR_INGEST,
) -> tuple[str, list[str]]:
    """Capture raw text, then build and apply an ingest proposal.

    The whole capture -> propose -> apply pipeline every channel shares. Returns
    ``(summary, written_paths)``; the summary ends with a line naming any
    proposed file that was not filed because an intake file already holds the
    same text, and then one saying so when the source was cut to
    MAX_SOURCE_CHARS. An identical retained source is reused: if an earlier ingest
    of it was applied and a note recorded for it (one it wrote, or one that
    already held a proposed text) is still in intake with that text, nothing
    is extracted again and ``ingest.skipped`` is ledgered; otherwise it is
    extracted (a retry, or a deliberate repeat). If extraction fails, the
    artifact remains intact and an ``ingest.failed`` event records the failed
    derivation.
    """
    # First statement, before sources.capture writes anything: a capped
    # request must leave no artifact behind (see spend.check_ingress_cap).
    spend.check_ingress_cap(actor)
    # The model must read exactly what was captured (Gate 3: the immutable
    # artifact is the audit record of the extraction input). The reply says
    # when the source was cut: the sender cannot see the console.
    cut = ""
    if len(text) > sources.MAX_SOURCE_CHARS:
        cut = (
            f"\n\nsource cut to {sources.MAX_SOURCE_CHARS:,} of {len(text):,} characters; "
            "the rest was not read."
        )
        text = text[: sources.MAX_SOURCE_CHARS]
    src_path = sources.capture(
        text=text,
        slug=title,
        actor=actor,
        source_url=source_url,
        reuse_existing=True,
    )
    src_rel = str(src_path.relative_to(paths.DATA_ROOT))
    # The capture above reuses an identical source so that a failed or declined
    # extraction can be retried (ADR 0005). One that succeeded is not paid for
    # again while a note that stands for it is still in intake: that is a
    # double delivery. Once the note was promoted, rejected or deleted, the
    # same message is a new request and is extracted again.
    #
    # "Stands for it" is what `ingest.applied` recorded: each note the
    # extraction wrote or found already filed, with the hash of its text. A
    # file at that path with another text is a different capture that reused
    # the name; observations are not notes and are not recorded. Only an apply
    # after the source name's latest capture counts: `capture` ledgers
    # `source.captured` when it publishes new bytes, e.g. under a name a
    # removed source left free.
    notes: dict[str, str | None] = {}
    for e in ledger.replay():
        if e.subject != src_rel:
            continue
        if e.kind == "source.captured":
            notes = {}
        elif e.kind == "ingest.applied":
            notes.update(e.payload.get("notes") or {})
    waiting = [
        rel
        for rel, text_hash in notes.items()
        if text_hash and writers.intake_text_hash(paths.DATA_ROOT / rel) == text_hash
    ]
    if waiting:
        ledger.append_event(
            kind="ingest.skipped",
            actor=actor,
            subject=src_rel,
            payload={"reason": "already_applied", "notes": waiting},
        )
        return (
            f"already ingested as {src_rel} (still in intake: {', '.join(waiting)}).{cut}",
            [],
        )
    try:
        proposal = build_ingest_proposal(
            text=text,
            title=title,
            source_kind=source_kind,
            source_url=source_url,
            src_rel=src_rel,
            actor=actor,
        )
    except Exception as e:
        record_ingest_failure(src_rel, actor=actor, reason=f"{type(e).__name__}: {e}")
        raise
    written, duplicates = apply_ingest(
        proposal,
        title=title,
        source_kind=source_kind,
        source_url=source_url,
        src_rel=src_rel,
        console=console,
        actor=actor,
    )
    summary = proposal.changeset.summary
    if duplicates:
        summary += "\n\nnot filed again: same text as " + ", ".join(duplicates)
    return summary + cut, written


# -- ask --------------------------------------------------------------------------------


@dataclass
class AskResult:
    answer: AskAnswer
    role: ModelRole
    capture_dropped: bool = False  # a malformed optional capture was discarded


def _salvage_ask_answer(error: llm.StructuredOutputError) -> AskAnswer:
    """Best-effort floor: the answer is the deliverable, so never lose it to a
    malformed *optional* capture. Re-parse the raw output with `capture` nulled;
    re-raise if the answer itself can't be recovered."""
    raw = error.raw_content
    if raw is None or error.output_format is not AskAnswer:
        raise error
    try:
        data = json.loads(llm._extract_json(raw))
    except (json.JSONDecodeError, ValueError) as exc:
        raise error from exc
    if not isinstance(data, dict):
        raise error
    data["capture"] = None  # drop the only part that failed; keep the answer
    try:
        return AskAnswer.model_validate(data)
    except ValidationError:
        # the answer too is unsalvageable — surface the original, not this retry
        raise error from None


def _clean_citations(
    cited: list[str], answer_text: str, index: dict[str, Path] | None = None
) -> list[str]:
    """Make `cited` trustworthy regardless of how the model filled it.

    Models (especially smaller ones) sometimes return blank citation slots or
    cite inline but leave `cited` empty. Drop blanks, dedupe order-preserving,
    and fall back to the [[wikilinks]] actually present in the answer prose —
    filtered against the vault ``index`` (lowercased slugs) when given, so a
    hallucinated inline link never lands in an ask.answered payload."""
    candidates = [c.strip() for c in cited if c and c.strip()]
    if not candidates:
        candidates = extract_wikilinks(answer_text)
        if index is not None:
            candidates = [c for c in candidates if c.strip().lower() in index]
    seen: set[str] = set()
    cleaned: list[str] = []
    for c in candidates:
        key = c.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(c)
    return cleaned


def answer_question(
    *, question: str, role_override: ModelRole | None = None, actor: str = ACTOR_ASK
) -> AskResult:
    """Assemble context, answer the question grounded in the vault, ledger
    the projection. Writes nothing (capture is a separate step)."""
    # First statement — see spend.check_ingress_cap and ingest_text above.
    spend.check_ingress_cap(actor)
    role = role_override or llm.role_for_message(question)
    index = context.slug_index(paths.ATLAS)
    user = (
        "## Atlas (durable knowledge; excerpts)\n"
        f"{retrieval.get_retriever().retrieve(question, index)}\n\n"
        f"{context.description_index(paths.INTAKE, 'Intake queue (drafts, not yet authoritative)')}\n\n"
        f"## Question\n{question}"
    )
    purpose = f"ask:{slugify(question)[:60]}"
    capture_dropped = False
    try:
        answer = llm.parse_structured(
            task_system=ASK_TASK_SYSTEM,
            user=user,
            output_format=AskAnswer,
            role=role,
            actor=actor,
            purpose=purpose,
        )
    except llm.StructuredOutputError as e:
        # The repair re-ask at the LLM boundary already failed; fall back to
        # salvaging the answer without its optional capture.
        answer = _salvage_ask_answer(e)
        capture_dropped = True
    answer.cited = _clean_citations(answer.cited, answer.answer, index)
    ledger.append_event(
        plane="projection",
        kind="ask.answered",
        actor=actor,
        subject=purpose,
        payload={
            "question_hash": ledger.content_hash({"q": question}),
            "cited": answer.cited,
            "capture_proposed": answer.capture is not None,
        },
    )
    return AskResult(answer=answer, role=role, capture_dropped=capture_dropped)


def capture_answer(
    pi: ProposedIntake, *, question: str, console: Console, actor: str = ACTOR_ASK
) -> writers.WriteOutcome:
    """File a durable answer back into intake/ — Karpathy's 'good answers
    become pages'. Returns write_intake's outcome: `written`, `exists` (an
    intake file already holds this text; nothing filed) or `invalid`."""
    out = writers.write_intake(
        pi,
        actor=actor,
        source="manual",
        trailer=f"<!-- source-id:sabnyx-ask:{date_cls.today().isoformat()} -->",
        console=console,
    )
    if out.kind == "written":
        writers.append_knowledge_log(
            "ask-capture", pi.title, {"question": question[:200], "file": out.rel}
        )
    return out
