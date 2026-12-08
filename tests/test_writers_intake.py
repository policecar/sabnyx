"""write_intake when the title's filename is already taken.

A taken name is not a reason to lose an extraction: a capture whose text
differs from the file holding the name is written under the first free `-N`;
one that repeats it is skipped, ledgered as `intake.skipped`, and reported to
the caller, so no channel can answer "filed" or stay silent about it.
Real files under tmp_vault; the ledger is read back with ledger.replay().
"""

from __future__ import annotations

import pytest
from rich.console import Console

from sabnyx import ledger, paths, services
from sabnyx.adapters import telegram
from sabnyx.schemas import AskAnswer, IngestChangeset, ProposedIntake
from sabnyx.writers import write_intake

QUIET = Console(quiet=True)
DESCRIPTION = "Notes from a meeting, long enough to satisfy the schema's minimum."


def _pi(body: str, title: str = "Meeting notes") -> ProposedIntake:
    return ProposedIntake(type="note", title=title, description=DESCRIPTION, tags=[], body=body)


def _write(body: str, trailer: str | None = None):
    return write_intake(
        _pi(body), actor="sabnyx-ingest", source="manual", trailer=trailer, console=QUIET
    )


def _intake_names(tmp_vault) -> list[str]:
    return sorted(p.name for p in tmp_vault["INTAKE"].glob("*.md"))


def _events(kind: str) -> list:
    return [e for e in ledger.replay() if e.kind == kind]


def test_same_title_different_text_takes_the_next_free_name(tmp_vault):
    first = _write("monday: budget")
    second = _write("tuesday: hiring")
    third = _write("wednesday: roadmap")

    assert _intake_names(tmp_vault) == [
        "meeting-notes-2.md",
        "meeting-notes-3.md",
        "meeting-notes.md",
    ]
    assert "tuesday: hiring" in (tmp_vault["INTAKE"] / "meeting-notes-2.md").read_text()
    assert "monday: budget" in (tmp_vault["INTAKE"] / "meeting-notes.md").read_text()
    assert [o.kind for o in (first, second, third)] == ["written"] * 3
    assert [e.subject for e in _events("intake.created")] == [o.rel for o in (first, second, third)]
    assert _events("intake.skipped") == []


def test_same_title_same_text_is_skipped_and_ledgered(tmp_vault):
    """The provenance trailer names the source, so it differs between two
    captures of the same text; it is not part of the comparison."""
    first = _write("monday: budget", trailer="<!-- source-id:sabnyx-sources:a.md -->")
    again = _write("  monday: budget\n", trailer="<!-- source-id:sabnyx-sources:b.md -->")

    assert _intake_names(tmp_vault) == ["meeting-notes.md"]
    assert again.kind == "exists"
    assert again.rel == first.rel
    assert len(_events("intake.created")) == 1
    (skipped,) = _events("intake.skipped")
    assert skipped.subject == first.rel
    assert skipped.payload == {"reason": "duplicate", "slug": "meeting-notes"}


def test_a_repeat_of_a_suffixed_file_is_skipped_too(tmp_vault):
    _write("monday: budget")
    second = _write("tuesday: hiring")
    again = _write("tuesday: hiring")

    assert _intake_names(tmp_vault) == ["meeting-notes-2.md", "meeting-notes.md"]
    assert (again.kind, again.rel) == ("exists", second.rel)


# -- the channels say what happened ---------------------------------------------------


def _update(uid: int, text: str) -> dict:
    return {
        "update_id": uid,
        "message": {
            "message_id": uid,
            "date": 1_700_000_000,
            "text": text,
            "chat": {"id": 999},
            "from": {"id": 555, "username": "op"},
        },
    }


def _telegram(monkeypatch, bodies: list[str], texts: list[str]) -> list[str]:
    """Send `texts` as trusted Telegram messages; the model extracts
    'Meeting notes' with the next of `bodies` for each."""
    from sabnyx import llm
    from sabnyx.commands import serve

    queue = iter(bodies)

    def fake(**kwargs):
        assert kwargs["output_format"] is IngestChangeset
        return IngestChangeset(summary="meeting captured.", intake_files=[_pi(next(queue))])

    monkeypatch.setattr(llm, "parse_structured", fake)
    sent: list[str] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append(text))
    serve._dispatch_batch([_update(i, t) for i, t in enumerate(texts, 1)], {"555"})
    return sent


def test_a_repeat_is_skipped_even_when_an_earlier_name_is_free(tmp_vault):
    """Promotion moves intake files away, leaving gaps in the suffixes. The
    repeat check must look at every taken name, not stop at the first gap."""
    _write("monday: budget")
    _write("tuesday: hiring")
    third = _write("wednesday: roadmap")
    (tmp_vault["INTAKE"] / "meeting-notes-2.md").unlink()

    again = _write("wednesday: roadmap")

    assert again.kind == "exists"
    assert again.rel == third.rel
    assert _intake_names(tmp_vault) == ["meeting-notes-3.md", "meeting-notes.md"]


def test_telegram_files_a_second_capture_with_the_same_title(tmp_vault, monkeypatch):
    sent = _telegram(
        monkeypatch,
        ["monday: budget", "tuesday: hiring"],
        ["remember monday we set the budget", "remember tuesday we talked hiring"],
    )

    assert _intake_names(tmp_vault) == ["meeting-notes-2.md", "meeting-notes.md"]
    assert "filed 1: vault/intake/meeting-notes-2.md" in sent[1]


def test_telegram_says_when_a_capture_repeats_a_filed_one(tmp_vault, monkeypatch):
    sent = _telegram(
        monkeypatch,
        ["monday: budget", "monday: budget"],
        ["remember monday we set the budget", "remember on monday the budget was set"],
    )

    assert _intake_names(tmp_vault) == ["meeting-notes.md"]
    assert "filed 1: vault/intake/meeting-notes.md" in sent[0]
    assert "filed 1" not in sent[1]
    assert "already covered" not in sent[1]
    assert "not filed again: same text as vault/intake/meeting-notes.md" in sent[1]
    assert len(_events("intake.skipped")) == 1


def test_telegram_ask_says_when_the_capture_is_already_filed(tmp_vault, monkeypatch):
    from sabnyx import llm
    from sabnyx.commands import serve

    answer = AskAnswer(answer="Budget was set monday.", cited=[], capture=_pi("monday: budget"))
    monkeypatch.setattr(llm, "parse_structured", lambda **kw: answer)
    sent: list[str] = []
    monkeypatch.setattr(telegram, "send_message", lambda chat, text: sent.append(text))
    serve._dispatch_batch([_update(1, "what about monday?"), _update(2, "and monday?")], {"555"})

    assert _intake_names(tmp_vault) == ["meeting-notes.md"]
    assert "(captured to vault/intake/meeting-notes.md)" in sent[0]
    assert "captured to" not in sent[1]
    assert "(already captured as vault/intake/meeting-notes.md)" in sent[1]
    assert paths.KNOWLEDGE_LOG.read_text().count("ask-capture") == 1


def test_capture_answer_files_a_different_answer_under_the_same_title(tmp_vault):
    first = services.capture_answer(_pi("monday: budget"), question="q1?", console=QUIET)
    second = services.capture_answer(_pi("tuesday: hiring"), question="q2?", console=QUIET)

    assert (first.kind, second.kind) == ("written", "written")
    assert _intake_names(tmp_vault) == ["meeting-notes-2.md", "meeting-notes.md"]
    assert paths.KNOWLEDGE_LOG.read_text().count("ask-capture") == 2


@pytest.mark.parametrize(
    "body",
    ["a\r\nb", "a\rb", "a\x0cb", "a b", "a\x85b", "", "  \n"],
    ids=["crlf", "cr", "form-feed", "line-separator", "nel", "empty", "whitespace"],
)
def test_a_repeat_is_recognised_whatever_line_breaks_the_body_has(tmp_vault, body):
    """The file side of the comparison goes through read_text and splitlines,
    which rewrite CRLF, form feeds (PDF text) and Unicode line separators.
    The proposed side must be normalised the same way, or every repeat of
    such a body is filed again as `-2`, `-3`, ..."""
    first = _write(body)
    again = _write(body)

    assert first.kind == "written"
    assert again.kind == "exists"
    assert _intake_names(tmp_vault) == ["meeting-notes.md"]


def test_a_suffixed_capture_does_not_pass_the_duplicate_slug_gate(tmp_vault, monkeypatch):
    """Gate 5 (no atlas page under this slug yet) compared the file stem, so
    `some-article-2` was auto-promoted beside atlas/some-article.md: a second
    page for one title, past the gate meant to stop it. The gate checks the
    title's slug; the capture stays in intake for the operator."""
    from click.testing import CliRunner

    from sabnyx.commands import tend as tend_mod

    monkeypatch.setenv("SABNYX_TRUSTED_SOURCES", "sabnyx-ingest")

    def capture(body: str):
        return write_intake(
            ProposedIntake(
                type="bookmark", title="Some Article", description=DESCRIPTION, tags=[], body=body
            ),
            actor="sabnyx-ingest",
            source="web",
            source_url="https://example.com/a",
            console=QUIET,
        )

    def tend() -> None:
        result = CliRunner().invoke(
            tend_mod.tend_cmd, ["--no-reweave", "--no-health"], catch_exceptions=False
        )
        assert result.exit_code == 0, result.output

    def atlas() -> list[str]:
        return sorted(p.name for p in tmp_vault["ATLAS"].rglob("*.md"))

    capture("first read")
    tend()
    assert atlas() == ["some-article.md"]

    capture("second read")  # the name is free again in intake; the stem is blocked
    third = capture("third read")
    assert third.rel == "vault/intake/some-article-2.md"
    tend()

    assert atlas() == ["some-article.md"]
    assert _intake_names(tmp_vault) == ["some-article-2.md", "some-article.md"]


def test_intake_destination_says_what_a_write_would_do(tmp_vault):
    """Previews (ingest --dry-run, the approval prompts) ask the writer where
    a proposal would land, so the operator approves the name that is written:
    a suffixed one, or none when the text is already filed."""
    from sabnyx.writers import intake_destination

    intake = tmp_vault["INTAKE"]
    assert intake_destination(_pi("monday: budget")) == (intake / "meeting-notes.md", False)

    _write("monday: budget")

    assert intake_destination(_pi("tuesday: hiring")) == (intake / "meeting-notes-2.md", False)
    assert intake_destination(_pi("monday: budget")) == (intake / "meeting-notes.md", True)
    assert _intake_names(tmp_vault) == ["meeting-notes.md"]  # asking writes nothing
    assert _events("intake.skipped") == []


def _capture_article(body: str):
    return write_intake(
        ProposedIntake(
            type="bookmark", title="Shared title", description=DESCRIPTION, tags=[], body=body
        ),
        actor="sabnyx-ingest",
        source="web",
        source_url="https://example.com/a",
        console=QUIET,
    )


def _tend(monkeypatch) -> None:
    from click.testing import CliRunner

    from sabnyx.commands import tend as tend_mod

    monkeypatch.setenv("SABNYX_TRUSTED_SOURCES", "sabnyx-ingest")
    result = CliRunner().invoke(
        tend_mod.tend_cmd, ["--no-reweave", "--no-health"], catch_exceptions=False
    )
    assert result.exit_code == 0, result.output


def _atlas_names(tmp_vault) -> list[str]:
    return sorted(p.name for p in tmp_vault["ATLAS"].rglob("*.md"))


def test_two_captures_of_a_title_in_one_run_give_one_atlas_page(tmp_vault, monkeypatch):
    """Both captures are in intake when tend runs. `shared-title-2.md` sorts
    before `shared-title.md`, so the suffixed one was promoted first (its
    title was not in atlas yet) and the plain one after it (its stem was not
    in atlas either): two atlas pages for one title. Whichever goes first,
    the other must be held."""
    _capture_article("first read")
    _capture_article("second read")
    assert _intake_names(tmp_vault) == ["shared-title-2.md", "shared-title.md"]

    _tend(monkeypatch)

    assert len(_atlas_names(tmp_vault)) == 1
    assert len(_intake_names(tmp_vault)) == 1


def test_a_capture_is_held_when_its_title_is_in_atlas_under_a_suffix(tmp_vault, monkeypatch):
    """A suffixed capture can reach atlas on its own (the plain one was
    discarded or is still waiting). A later capture of the title then gets
    the plain name back, and its stem is not in atlas: the page it would
    duplicate is `shared-title-2.md`."""
    _capture_article("first read")
    second = _capture_article("second read")
    (tmp_vault["INTAKE"] / "shared-title.md").unlink()  # the operator discarded it
    _tend(monkeypatch)
    assert _atlas_names(tmp_vault) == ["shared-title-2.md"]
    assert second.rel == "vault/intake/shared-title-2.md"

    third = _capture_article("third read")
    assert third.rel == "vault/intake/shared-title.md"
    _tend(monkeypatch)

    assert _atlas_names(tmp_vault) == ["shared-title-2.md"]
    assert _intake_names(tmp_vault) == ["shared-title.md"]


def test_intake_destination_plans_a_proposal_in_order(tmp_vault):
    """With one `planned` dict passed along, each lookup sees the names and
    texts the earlier ones were given, as the writes will when they happen."""
    from sabnyx.writers import intake_destination

    intake = tmp_vault["INTAKE"]
    planned: dict = {}

    assert intake_destination(_pi("one"), planned) == (intake / "meeting-notes.md", False)
    assert intake_destination(_pi("two"), planned) == (intake / "meeting-notes-2.md", False)
    assert intake_destination(_pi("one"), planned) == (intake / "meeting-notes.md", True)
    assert _intake_names(tmp_vault) == []  # still nothing written
