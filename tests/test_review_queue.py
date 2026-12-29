"""The operator review queue: services.review_queue / review_count, and the
creation time it orders by (services.intake_created_at)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from test_tend import _good_meta, _make_intake

from sabnyx import ledger, services, util


@pytest.fixture
def intake(tmp_vault, monkeypatch):
    monkeypatch.delenv("SABNYX_TRUSTED_SOURCES", raising=False)  # default: sabnyx-ingest
    return tmp_vault["INTAKE"]


def _note(intake_dir, slug, agent="sabnyx-telegram", created: datetime | None = None):
    meta = _good_meta("note", source_agent=agent)
    if created is not None:
        meta["created"] = created.isoformat()
    return _make_intake(intake_dir, slug, meta)


def _ledger_created(tmp_vault, path, ts: datetime) -> None:
    ledger.append_event(
        kind="intake.created",
        actor="sabnyx-telegram",
        subject=str(path.relative_to(tmp_vault["DATA_ROOT"])),
        payload={"type": "note", "description": "x", "slug": path.stem},
        ts=ts,
    )


def _decided(tmp_vault, path, *, atlas_type: str, reason: str) -> None:
    ledger.append_event(
        plane="projection",
        kind="triage.decided",
        actor="sabnyx-tend",
        subject=str(path.relative_to(tmp_vault["DATA_ROOT"])),
        payload={
            "slug": path.stem,
            "action": "promote",
            "reason": reason,
            "decision": "deferred_untrusted",
            "content_hash": util.file_hash(path),
            "atlas_type": atlas_type,
        },
    )


def test_membership_follows_provenance_and_broken_files_count(intake, monkeypatch):
    phone = _note(intake, "from-phone")
    _note(intake, "from-laptop", agent="sabnyx-ingest")
    bad_yaml = intake / "bad-yaml.md"
    bad_yaml.write_text("---\ntype: [unclosed\n---\nbody\n")
    bare = intake / "no-frontmatter.md"
    bare.write_text("just text\n")

    queue = services.review_queue()
    assert {i.path for i in queue} == {phone, bad_yaml, bare}
    assert services.review_count() == 3
    broken = next(i for i in queue if i.path == bad_yaml)
    assert (broken.intake_type, broken.description, broken.source_agent) == (None, None, None)

    monkeypatch.setenv("SABNYX_TRUSTED_SOURCES", "sabnyx-ingest,sabnyx-telegram")
    assert {i.path for i in services.review_queue()} == {bad_yaml, bare}
    assert services.review_count() == 2


def test_count_never_reads_the_ledger(intake, monkeypatch):
    _note(intake, "from-phone")

    def boom():
        raise AssertionError("review_count replayed the ledger")

    monkeypatch.setattr(ledger, "replay", boom)
    assert services.review_count() == 1


def test_count_or_zero_swallows_failure(intake, monkeypatch):
    _note(intake, "from-phone")
    monkeypatch.setattr(services, "review_count", lambda: 1 / 0)
    assert services.review_count_or_zero() == 0


def test_oldest_first_ledger_wins_frontmatter_falls_back_slug_breaks_ties(tmp_vault, intake):
    now = datetime.now(UTC)
    # Ledgered 10 days ago; frontmatter claims "now" — the ledger wins.
    old = _note(intake, "zz-oldest", created=now)
    _ledger_created(tmp_vault, old, now - timedelta(days=10))
    # Unledgered: frontmatter `created` 5 days ago is used.
    mid = _note(intake, "mid", created=now - timedelta(days=5))
    # Two ledgered at the same instant: slug order.
    tie_ts = now - timedelta(days=2)
    b = _note(intake, "tie-b")
    a = _note(intake, "tie-a")
    _ledger_created(tmp_vault, b, tie_ts)
    _ledger_created(tmp_vault, a, tie_ts)

    assert [i.slug for i in services.review_queue()] == ["zz-oldest", "mid", "tie-a", "tie-b"]
    assert services.intake_created_at(mid, {}) == now - timedelta(days=5)


def test_suggestion_is_the_latest_decision_and_only_while_the_file_is_unchanged(tmp_vault, intake):
    p = _note(intake, "from-phone")
    _decided(tmp_vault, p, atlas_type="concept", reason="first look")
    _decided(tmp_vault, p, atlas_type="idea", reason="speculative")

    (item,) = services.review_queue()
    assert (item.suggested_type, item.reason) == ("idea", "speculative")

    p.write_text(p.read_text() + "\nedited after triage\n")
    (item,) = services.review_queue()
    assert (item.suggested_type, item.reason) == (None, None)


def test_empty_intake_is_an_empty_queue(intake):
    assert services.review_queue() == []
    assert services.review_count() == 0
