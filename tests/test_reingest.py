"""A source that was already ingested is not extracted a second time.

Sources are kept and reused so that a failed or declined extraction can be
retried (ADR 0005). The daemon channels used that reuse for every repeat: a
message delivered twice paid for a second extraction, and any change in the
model's wording filed a near-duplicate note. `ingest_text` now stops when the
ledger shows an earlier `ingest.applied` for the identical source and a note
it filed is still in intake.
Real files under tmp_vault; only the model call is replaced.
"""

from __future__ import annotations

import pytest
from rich.console import Console

from sabnyx import ledger, services, sources
from sabnyx.schemas import IngestChangeset, ProposedIntake

DESCRIPTION = "Notes from a meeting, long enough to satisfy the schema's minimum."


def _model(monkeypatch) -> list[dict]:
    """Each call extracts a differently worded note, as a real model may."""
    calls: list[dict] = []

    def fake(**kwargs):
        calls.append(kwargs)
        note = ProposedIntake(
            type="note",
            title=f"Budget notes {len(calls)}",
            description=DESCRIPTION,
            tags=[],
            body=f"wording {len(calls)}",
        )
        return IngestChangeset(summary="budget captured.", intake_files=[note])

    monkeypatch.setattr(services.llm, "parse_structured", fake)
    return calls


def _ingest(text: str = "monday we set the budget", url: str | None = None, title: str = "Budget"):
    return services.ingest_text(
        text=text,
        title=url or title,
        source_kind="web" if url else "manual",
        source_url=url,
        console=Console(quiet=True),
    )


def _kinds() -> list[str]:
    return [e.kind for e in ledger.replay()]


def test_identical_source_is_not_extracted_twice(tmp_vault, monkeypatch):
    calls = _model(monkeypatch)
    _summary, written = _ingest()

    summary, written_again = _ingest()

    assert len(calls) == 1
    assert written_again == []
    assert "already ingested" in summary
    assert written[0] in summary  # the reply names what the first run filed
    assert [p.name for p in tmp_vault["INTAKE"].glob("*.md")] == ["budget-notes-1.md"]
    assert _kinds().count("ingest.applied") == 1
    skipped = [e for e in ledger.replay() if e.kind == "ingest.skipped"]
    assert [e.payload["reason"] for e in skipped] == ["already_applied"]
    assert skipped[0].subject == "vault/sources/budget.md"


def test_changed_content_is_ingested_again(tmp_vault, monkeypatch):
    """Same URL, different page text: a new source, so a new extraction."""
    calls = _model(monkeypatch)
    _ingest("page, first version", url="https://example.net/page")

    _summary, written = _ingest("page, second version", url="https://example.net/page")

    assert len(calls) == 2
    assert written == ["vault/intake/budget-notes-2.md"]
    assert "ingest.skipped" not in _kinds()


def test_a_repeat_is_filed_again_once_the_earlier_note_has_left_intake(tmp_vault, monkeypatch):
    """A repeat is stopped only while what the earlier ingest filed is still
    waiting in intake. After that note was promoted, rejected or deleted, the
    same message sent again is a new request (a weekly reminder, a note the
    operator wants back), not a double delivery."""
    calls = _model(monkeypatch)
    _ingest()
    (tmp_vault["INTAKE"] / "budget-notes-1.md").unlink()

    summary, written = _ingest()

    assert len(calls) == 2
    assert "already ingested" not in summary
    assert written == ["vault/intake/budget-notes-2.md"]
    assert "ingest.skipped" not in _kinds()

    summary, written = _ingest()  # and that note now stops the next repeat

    assert len(calls) == 2
    assert written == []
    assert "still in intake: vault/intake/budget-notes-2.md" in summary


def _model_returning(monkeypatch, *changesets: IngestChangeset) -> list[dict]:
    """The model answers call n with changesets[n] (the last one from then on)."""
    calls: list[dict] = []

    def fake(**kwargs):
        calls.append(kwargs)
        return changesets[min(len(calls), len(changesets)) - 1]

    monkeypatch.setattr(services.llm, "parse_structured", fake)
    return calls


def _note(body: str, title: str = "Budget notes") -> ProposedIntake:
    return ProposedIntake(type="note", title=title, description=DESCRIPTION, tags=[], body=body)


def test_an_observation_left_on_disk_does_not_stop_a_repeat(tmp_vault, monkeypatch):
    """An ingest writes notes and observations, and an observation file stays
    on disk after it is resolved. Only a pending intake note means "this
    source is still waiting"; a resolved observation named in the earlier
    apply must not block the source for ever."""
    from sabnyx import writers
    from sabnyx.schemas import ProposedObservation

    seen = ProposedObservation(
        category="connection", title="budget relates to hiring", body="Overlap.", involves=[]
    )
    first = IngestChangeset(summary="s", intake_files=[_note("one")], observations=[seen])
    again = IngestChangeset(summary="s", intake_files=[_note("two")])
    calls = _model_returning(monkeypatch, first, again)
    _summary, written = _ingest()
    note, observation = (tmp_vault["DATA_ROOT"] / rel for rel in written)
    assert observation.parent == tmp_vault["OBSERVATIONS"]
    note.unlink()
    writers.transition_observation(observation, kind="done", reason="seen", actor="operator")
    assert observation.is_file()

    summary, written = _ingest()

    assert len(calls) == 2
    assert "already ingested" not in summary
    assert written == ["vault/intake/budget-notes.md"]


def test_another_capture_under_the_freed_note_name_does_not_stop_a_repeat(tmp_vault, monkeypatch):
    """Intake names are reused: once a note is gone, the next capture of that
    title takes its file name. A file at the old path is then some other
    note, not this source's pending one."""
    from sabnyx.writers import write_intake

    calls = _model_returning(
        monkeypatch,
        IngestChangeset(summary="s", intake_files=[_note("from the source")]),
        IngestChangeset(summary="s", intake_files=[_note("from the source, again")]),
    )
    _ingest()
    (tmp_vault["INTAKE"] / "budget-notes.md").unlink()
    unrelated = write_intake(
        _note("an unrelated capture with the same title"),
        actor="sabnyx-ingest",
        source="manual",
        console=Console(quiet=True),
    )
    assert unrelated.rel == "vault/intake/budget-notes.md"

    summary, written = _ingest()

    assert len(calls) == 2
    assert "already ingested" not in summary
    assert written == ["vault/intake/budget-notes-2.md"]


def test_a_source_whose_note_was_already_filed_by_another_is_not_paid_for_twice(
    tmp_vault, monkeypatch
):
    """Source B extracts the very text source A already filed, so B's apply
    writes nothing new. The pending note still stands for B: a repeat of B
    is stopped and names it, until that note leaves intake."""
    calls = _model_returning(
        monkeypatch, IngestChangeset(summary="s", intake_files=[_note("the shared finding")])
    )
    _ingest("source a")
    _summary, written = _ingest("source b", title="Other")
    assert written == []  # B's note is A's
    assert len(calls) == 2

    summary, written = _ingest("source b", title="Other")

    assert len(calls) == 2
    assert written == []
    assert "still in intake: vault/intake/budget-notes.md" in summary

    (tmp_vault["INTAKE"] / "budget-notes.md").unlink()
    _summary, written = _ingest("source b", title="Other")

    assert len(calls) == 3
    assert written == ["vault/intake/budget-notes.md"]


def test_a_triaged_note_still_stops_a_repeat(tmp_vault, monkeypatch):
    """Triage rewrites a pending note's frontmatter. That is still the note
    this source produced; only its text identifies it."""
    from sabnyx import fm

    calls = _model(monkeypatch)
    _ingest()
    note = tmp_vault["INTAKE"] / "budget-notes-1.md"
    note.write_text(
        fm.patch_frontmatter(note.read_text(encoding="utf-8"), {"status": "reviewed"}),
        encoding="utf-8",
    )

    summary, written = _ingest()

    assert len(calls) == 1
    assert written == []
    assert "still in intake: vault/intake/budget-notes-1.md" in summary


def test_an_apply_recorded_without_note_identities_does_not_stop_a_repeat(tmp_vault, monkeypatch):
    """`ingest.applied` events written before notes were recorded carry only
    `written` paths. A path alone does not say whose note it is, so such an
    event stops nothing: the source is extracted, as it was before."""
    calls = _model(monkeypatch)
    source = sources.capture(
        text="monday we set the budget", slug="Budget", actor="sabnyx-ingest", reuse_existing=True
    )
    (tmp_vault["INTAKE"] / "budget-notes-0.md").write_text("---\n---\n# old\n", encoding="utf-8")
    ledger.append_event(
        kind="ingest.applied",
        actor="sabnyx-ingest",
        subject=str(source.relative_to(tmp_vault["DATA_ROOT"])),
        payload={"written": ["vault/intake/budget-notes-0.md"]},
    )

    summary, _written = _ingest()

    assert len(calls) == 1
    assert "already ingested" not in summary


def test_new_text_under_a_freed_source_name_is_extracted(tmp_vault, monkeypatch):
    """The earlier ingest is found by the source's file name. If that file
    was removed and a different text takes the name, the old `ingest.applied`
    is about other bytes: only an apply after the latest capture counts."""
    calls = _model(monkeypatch)
    _ingest("monday we set the budget")
    (tmp_vault["SOURCES"] / "budget.md").unlink()

    summary, written = _ingest("tuesday we cut the budget")

    assert len(calls) == 2
    assert "already ingested" not in summary
    assert written == ["vault/intake/budget-notes-2.md"]
    assert "ingest.skipped" not in _kinds()

    _ingest("tuesday we cut the budget")  # and the new text is itself not repeated
    assert len(calls) == 2


def test_failed_extraction_can_still_be_retried(tmp_vault, monkeypatch):
    """ADR 0005: the retained source of a failed extraction is reused, not
    refused. Only a successful earlier ingest stops a repeat."""

    def boom(**kwargs):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(services.llm, "parse_structured", boom)
    with pytest.raises(RuntimeError):
        _ingest()
    calls = _model(monkeypatch)

    _summary, written = _ingest()

    assert len(calls) == 1
    assert written == ["vault/intake/budget-notes-1.md"]
    assert _kinds().count("ingest.failed") == 1
    assert "ingest.skipped" not in _kinds()


@pytest.mark.parametrize(
    ("url", "normal"),
    [
        ("HTTPS://Example.NET/Page?b=2&a=1", "https://example.net/Page?b=2&a=1"),
        ("https://example.net", "https://example.net/"),
        ("https://example.net:443/x", "https://example.net/x"),
        ("http://example.net:80/x", "http://example.net/x"),
        ("http://example.net:8080/x", "http://example.net:8080/x"),
        ("https://example.net/x#section", "https://example.net/x"),
        ("https://example.net/x/", "https://example.net/x/"),
        (
            "https://example.net/x?utm_source=n&id=7&fbclid=abc&UTM_Medium=m",
            "https://example.net/x?id=7",
        ),
        ("https://example.net/x?utm_source=n", "https://example.net/x"),
        ("https://example.net/x?q=a%20b+c", "https://example.net/x?q=a%20b+c"),
        ("https://user@Example.net/x", "https://user@example.net/x"),
        ("https://[2001:DB8::1]:443/x", "https://[2001:db8::1]/x"),
    ],
)
def test_normalize_url(url, normal):
    assert sources.normalize_url(url) == normal
    assert sources.normalize_url(normal) == normal


def test_telegram_url_variants_are_one_source(tmp_vault, monkeypatch):
    """The same page sent with a tracking parameter and a fragment is fetched
    and stored under one URL, so the second message is recognised."""
    from sabnyx.adapters import telegram
    from sabnyx.commands import serve

    calls = _model(monkeypatch)
    fetched: list[str] = []

    def fetch(url: str) -> str:
        fetched.append(url)
        return "the page"

    monkeypatch.setattr(serve, "telegram_fetch", fetch)
    sent: list[str] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append(text))
    urls = ["https://Example.net/post?utm_source=feed", "https://example.net/post#top"]
    updates = [
        {
            "update_id": i,
            "message": {
                "message_id": i,
                "date": 1_700_000_000,
                "text": url,
                "chat": {"id": 999},
                "from": {"id": 555, "username": "op"},
            },
        }
        for i, url in enumerate(urls, 1)
    ]

    serve._dispatch_batch(updates, {"555"})

    assert fetched == ["https://example.net/post"] * 2
    assert len(calls) == 1
    assert "already ingested" in sent[1]
    assert len(list(tmp_vault["SOURCES"].glob("*.md"))) == 1
