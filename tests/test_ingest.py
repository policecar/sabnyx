"""Tests for the LLM boundary, sources layer, and ingest command.

No network: the LLM call site is monkeypatched with a canned changeset,
and all vault/ops paths are redirected to tmp_path.
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from sabnyx import ledger, llm, sources
from sabnyx.schemas import IngestChangeset, ProposedIntake, ProposedObservation

# -- router / roles ---------------------------------------------------------------


def test_role_for_message_overrides():
    assert llm.role_for_message("[fast] summarize this") == "fast"
    assert llm.role_for_message("please [deep] analysis") == "deep"


def test_role_for_message_scoring():
    assert llm.role_for_message("what time is it") == "fast"
    long_reasoning = (
        "why does the architecture of this system create a trade-off between "
        "consistency and availability? compare the approaches and synthesize "
        "a recommendation. " * 6
    )
    assert llm.role_for_message(long_reasoning) == "deep"


def test_role_for_depth():
    assert llm.role_for_depth("shallow") == "fast"
    assert llm.role_for_depth("standard") == "standard"
    assert llm.role_for_depth("standard-plus") == "standard"
    assert llm.role_for_depth("deep") == "deep"


def test_model_for_env_override(monkeypatch):
    monkeypatch.setenv("SABNYX_MODEL_DEEP", "my-custom-model")
    assert llm.model_for("deep") == "my-custom-model"


def test_provider_selection(monkeypatch):
    assert llm.provider() == "anthropic"
    monkeypatch.setenv("SABNYX_LLM_PROVIDER", "openrouter")
    assert llm.provider() == "openrouter"
    monkeypatch.setenv("SABNYX_LLM_PROVIDER", "nonsense")
    with pytest.raises(ValueError, match="unknown SABNYX_LLM_PROVIDER"):
        llm.provider()


def test_extract_json_variants():
    assert llm._extract_json('{"a": 1}') == '{"a": 1}'
    assert llm._extract_json('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert llm._extract_json('Sure! Here it is: {"a": 1} hope that helps') == '{"a": 1}'


# -- sources layer -----------------------------------------------------------------


def test_classify_depth():
    assert sources.classify_depth("short note") == "shallow"
    assert sources.classify_depth("word " * 1000) == "standard"
    assert sources.classify_depth("word " * 3000) == "standard-plus"
    assert sources.classify_depth("word " * 6000) == "deep"
    assert sources.classify_depth("abstract", source_url="https://arxiv.org/abs/1") == "deep"


def test_capture_is_write_once_for_identical_content(tmp_vault):
    p = sources.capture(text="hello world", slug="My Source", actor="pytest")
    assert p.name == "my-source.md"
    assert p.read_text() == "hello world"
    with pytest.raises(FileExistsError, match="already captured"):
        sources.capture(text="hello world", slug="My Source", actor="pytest")
    kinds = [e.kind for e in ledger.replay()]
    assert kinds == ["source.captured"]


def test_capture_slug_collision_with_different_content_disambiguates(tmp_vault):
    # Two different messages sharing a title-derived slug (first-8-words titles
    # collide easily) must both land — the second under a content-hash suffix.
    p1 = sources.capture(text="the same opening phrase then A", slug="The Same", actor="pytest")
    p2 = sources.capture(text="the same opening phrase then B", slug="The Same", actor="pytest")
    assert p1 != p2
    assert p2.name.startswith("the-same-")
    assert p2.read_text() == "the same opening phrase then B"
    # write-once still holds per content: recapturing B is refused
    with pytest.raises(FileExistsError, match="already captured"):
        sources.capture(text="the same opening phrase then B", slug="The Same", actor="pytest")


def test_capture_reuses_identical_content_when_requested(tmp_vault):
    first = sources.capture(text="same", slug="Same", actor="pytest")
    reused = sources.capture(text="same", slug="Same", actor="pytest", reuse_existing=True)
    assert reused == first
    assert [e.kind for e in ledger.replay()] == ["source.captured"]


def test_capture_preserves_distinct_provenance_variants(tmp_vault):
    paths = [
        sources.capture(
            text="same text",
            slug="same title",
            actor=f"actor-{n}",
            source_url=f"https://example.com/{n}",
        )
        for n in range(3)
    ]
    assert len(set(paths)) == 3
    for n, path in enumerate(paths):
        assert f"source-url: https://example.com/{n}" in path.read_text()


def test_capture_records_url_header(tmp_vault):
    p = sources.capture(text="body", slug="x", actor="pytest", source_url="https://example.com/a")
    content = p.read_text()
    assert content.startswith("<!-- source-url: https://example.com/a -->")
    assert content.endswith("body")


# -- ingest end-to-end (faked LLM) ----------------------------------------------------


CANNED = IngestChangeset(
    summary="A test source about markdown-first publishing.",
    intake_files=[
        ProposedIntake(
            type="thought",
            title="Markdown First Publishing",
            description="Publishing markdown as the canonical surface, HTML as projection only.",
            tags=["publishing"],
            body="Agents read markdown natively; serve it raw.",
        )
    ],
    observations=[
        ProposedObservation(
            category="connection",
            title="relates to markdown is the new html",
            body="Overlaps an existing concept.",
            involves=["markdown-is-the-new-html.md"],
        )
    ],
)


def _run_ingest(tmp_vault, monkeypatch, args, input_text="some source text\n"):
    from sabnyx.commands import ingest as ingest_mod

    calls: list[dict] = []

    def fake_parse_structured(**kwargs):
        calls.append(kwargs)
        return CANNED

    monkeypatch.setattr(ingest_mod.llm, "parse_structured", fake_parse_structured)
    runner = CliRunner()
    result = runner.invoke(ingest_mod.ingest_cmd, args, input=input_text)
    return result, calls


def _file_canned_note(body: str) -> None:
    from rich.console import Console

    from sabnyx.writers import write_intake

    note = CANNED.intake_files[0].model_copy(update={"body": body})
    write_intake(note, actor="sabnyx-ingest", source="manual", console=Console(quiet=True))


def test_preview_names_the_suffixed_file_when_the_title_is_taken(tmp_vault, monkeypatch):
    """The preview is what the operator approves: it must show the name the
    writer will use, not the title's plain slug."""
    _file_canned_note("an earlier note under the same title")

    result, _ = _run_ingest(tmp_vault, monkeypatch, ["--stdin", "--title", "T", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "+ intake markdown-first-publishing-2.md (thought)" in result.output


def test_preview_says_when_the_text_is_already_filed(tmp_vault, monkeypatch):
    _file_canned_note(CANNED.intake_files[0].body)

    result, _ = _run_ingest(tmp_vault, monkeypatch, ["--stdin", "--title", "T", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "= intake markdown-first-publishing.md (thought)" in result.output
    assert "same text already filed" in result.output
    assert "+ intake" not in result.output


@pytest.mark.parametrize("repeat", [False, True], ids=["different-text", "same-text"])
def test_preview_accounts_for_earlier_notes_in_the_same_proposal(tmp_vault, monkeypatch, repeat):
    """Two notes of one title in a single proposal: the writer files the
    second under `-2`, or skips it when it repeats the first. The preview is
    drawn before anything is written, so it has to plan the proposal in
    order; looked up one by one, both showed as additions under one name."""
    from sabnyx.commands import ingest as ingest_mod

    first = CANNED.intake_files[0]
    second = first if repeat else first.model_copy(update={"body": "another angle"})
    batch = IngestChangeset(summary="two notes", intake_files=[first, second])
    monkeypatch.setattr(ingest_mod.llm, "parse_structured", lambda **kwargs: batch)

    result = CliRunner().invoke(
        ingest_mod.ingest_cmd, ["--stdin", "--title", "T", "--dry-run"], input="text\n"
    )

    assert result.exit_code == 0, result.output
    assert result.output.count("+ intake markdown-first-publishing.md (thought)") == 1
    if repeat:
        assert "= intake markdown-first-publishing.md (thought)" in result.output
    else:
        assert "+ intake markdown-first-publishing-2.md (thought)" in result.output


def test_preview_says_when_no_filename_is_free(tmp_vault, monkeypatch):
    """With every name from the slug to -99 taken the writer refuses; the
    preview must not present the plain name as an addition."""
    for n in range(1, 100):
        _file_canned_note(f"note number {n}")

    result, _ = _run_ingest(tmp_vault, monkeypatch, ["--stdin", "--title", "T", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "! intake markdown-first-publishing.md (thought)" in result.output
    assert "no free filename" in result.output
    assert "+ intake" not in result.output


def test_ingest_stdin_applies_changeset(tmp_vault, monkeypatch):
    result, calls = _run_ingest(
        tmp_vault,
        monkeypatch,
        ["--stdin", "--title", "Test Source", "--yes"],
        input_text="a tiny source about markdown\n",
    )
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0]["output_format"] is IngestChangeset
    assert calls[0]["role"] == "fast"  # tiny source -> shallow -> fast

    # raw source captured, intake file + observation written and valid
    assert (tmp_vault["SOURCES"] / "test-source.md").exists()
    intake = tmp_vault["INTAKE"] / "markdown-first-publishing.md"
    assert intake.exists()
    text = intake.read_text()
    assert "type: thought" in text
    assert "source-id:sabnyx-sources:test-source.md" in text
    obs = list(tmp_vault["OBSERVATIONS"].glob("*-connection-*.md"))
    assert len(obs) == 1

    # ledger trail: capture -> proposal -> writes -> applied
    kinds = [e.kind for e in ledger.replay()]
    assert kinds == [
        "source.captured",
        "ingest.proposed",
        "intake.created",
        "observation.created",
        "ingest.applied",
    ]

    # gate 3: grep-able knowledge log line
    log = tmp_vault["KNOWLEDGE_LOG"].read_text()
    assert "] ingest | Test Source" in log


def test_ingest_observation_records_producer_ingest(tmp_vault, monkeypatch):
    from sabnyx import observations

    result, _ = _run_ingest(
        tmp_vault,
        monkeypatch,
        ["--stdin", "--title", "Test Source", "--yes"],
        input_text="a tiny source about markdown\n",
    )
    assert result.exit_code == 0, result.output
    (o,) = observations.observations("all")
    assert o.fm.producer == "ingest"
    assert o.fm.source_agent == "sabnyx-ingest"
    (ev,) = [e for e in ledger.replay() if e.kind == "observation.created"]
    assert ev.subject == o.rel
    assert ev.payload["producer"] == "ingest"


def test_ingest_dry_run_writes_nothing(tmp_vault, monkeypatch):
    result, calls = _run_ingest(tmp_vault, monkeypatch, ["--stdin", "--title", "Dry", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert not list(tmp_vault["SOURCES"].glob("*.md"))
    assert not list(tmp_vault["INTAKE"].glob("*.md"))


def test_ingest_declined_retains_and_reuses_capture(tmp_vault, monkeypatch, tmp_path):
    # Declining derived writes must not delete the immutable raw source. A later
    # ingest reuses it rather than being dead-ended by write-once capture.
    src = tmp_path / "declined-input.txt"
    src.write_text("source text\n")
    result, _calls = _run_ingest(
        tmp_vault,
        monkeypatch,
        [str(src), "--title", "Declined"],
        input_text="n\n",  # answer 'n' at the approval prompt
    )
    assert result.exit_code == 0, result.output
    assert (tmp_vault["SOURCES"] / "declined.md").exists()
    assert not list(tmp_vault["INTAKE"].glob("*.md"))
    kinds = [e.kind for e in ledger.replay()]
    assert "ingest.failed" in kinds  # the declined derivation is ledgered
    # and the same content can be re-ingested afterwards
    result2, _ = _run_ingest(tmp_vault, monkeypatch, [str(src), "--title", "Declined", "--yes"])
    assert result2.exit_code == 0, result2.output
    assert (tmp_vault["SOURCES"] / "declined.md").exists()


def test_ingest_extraction_failure_retains_and_reuses_capture(tmp_vault, monkeypatch):
    """An LLM failure retains the immutable artifact, ledgers the failed
    derivation, and a retry reuses the same source."""
    from rich.console import Console

    from sabnyx import services

    def boom(**kwargs):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(services.llm, "parse_structured", boom)
    with pytest.raises(RuntimeError, match="provider exploded"):
        services.ingest_text(
            text="some source text",
            title="Poisoned Slug",
            source_kind="manual",
            source_url=None,
            console=Console(),
        )
    assert (tmp_vault["SOURCES"] / "poisoned-slug.md").exists()
    events = list(ledger.replay())
    kinds = [e.kind for e in events]
    assert kinds == ["source.captured", "ingest.failed"]
    failed = events[-1]
    assert "provider exploded" in failed.payload["reason"]
    assert failed.payload["capture_retained"] is True

    # retry with a working model succeeds — the slug is not dead
    monkeypatch.setattr(services.llm, "parse_structured", lambda **kw: CANNED)
    summary, written = services.ingest_text(
        text="some source text",
        title="Poisoned Slug",
        source_kind="manual",
        source_url=None,
        console=Console(),
    )
    assert (tmp_vault["SOURCES"] / "poisoned-slug.md").exists()
    assert written


def test_chat_ingest_says_when_it_truncates(tmp_vault, monkeypatch):
    """Telegram and the R1 reply with ingest_text's summary: the sender must
    learn that part of the source was not read, as the CLI operator does."""
    from rich.console import Console

    from sabnyx import services

    monkeypatch.setattr(sources, "MAX_SOURCE_CHARS", 50)
    monkeypatch.setattr(services.llm, "parse_structured", lambda **kw: CANNED)

    summary, written = services.ingest_text(
        text="word " * 100,
        title="Long Message",
        source_kind="manual",
        source_url=None,
        console=Console(quiet=True),
    )

    assert written
    stored = (tmp_vault["SOURCES"] / "long-message.md").read_text(encoding="utf-8")
    assert len(stored) == 50  # the cut happened
    assert "source cut to 50 of 500 characters" in summary, summary


def test_chat_ingest_repeat_of_a_cut_source_still_says_so(tmp_vault, monkeypatch):
    from rich.console import Console

    from sabnyx import services

    monkeypatch.setattr(sources, "MAX_SOURCE_CHARS", 50)
    monkeypatch.setattr(services.llm, "parse_structured", lambda **kw: CANNED)

    def ingest():
        return services.ingest_text(
            text="word " * 100,
            title="Long Message",
            source_kind="manual",
            source_url=None,
            console=Console(quiet=True),
        )

    ingest()

    summary, written = ingest()

    assert summary.startswith("already ingested as vault/sources/long-message.md")
    assert summary.endswith("source cut to 50 of 500 characters; the rest was not read.")
    assert written == []


def test_chat_ingest_within_the_limit_says_nothing_about_cutting(tmp_vault, monkeypatch):
    from rich.console import Console

    from sabnyx import services

    monkeypatch.setattr(services.llm, "parse_structured", lambda **kw: CANNED)

    summary, _written = services.ingest_text(
        text="a short message",
        title="Short",
        source_kind="manual",
        source_url=None,
        console=Console(quiet=True),
    )

    assert summary == CANNED.summary


def test_telegram_reply_carries_the_cut_notice(tmp_vault, monkeypatch):
    from sabnyx import services
    from sabnyx.commands import serve

    monkeypatch.setattr(sources, "MAX_SOURCE_CHARS", 50)
    monkeypatch.setattr(services.llm, "parse_structured", lambda **kw: CANNED)

    reply = serve._ingest(
        "word " * 100, title="Long Message", source_kind="manual", source_url=None
    )

    assert "source cut to 50 of 500 characters" in reply


def test_ingest_cli_extraction_failure_retains_capture(tmp_vault, monkeypatch):
    from sabnyx.commands import ingest as ingest_mod

    def boom(**kwargs):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(ingest_mod.llm, "parse_structured", boom)
    result = CliRunner().invoke(
        ingest_mod.ingest_cmd,
        ["--stdin", "--title", "Doomed"],
        input="doomed source text\n",
    )
    assert result.exit_code == 1, result.output
    assert "retained" in result.output
    assert (tmp_vault["SOURCES"] / "doomed.md").exists()
    assert "ingest.failed" in [e.kind for e in ledger.replay()]


def test_ingest_model_reads_exactly_the_captured_text(tmp_vault, monkeypatch):
    """Gate 3: the immutable artifact must match the extraction input — an
    oversized source is truncated once, and the model sees that truncation."""
    from rich.console import Console

    from sabnyx import services

    monkeypatch.setattr(sources, "MAX_SOURCE_CHARS", 50)
    seen: list[str] = []

    def fake_parse_structured(**kwargs):
        seen.append(kwargs["user"])
        return CANNED

    monkeypatch.setattr(services.llm, "parse_structured", fake_parse_structured)
    oversized = "a" * 40 + "b" * 100  # truncates to 40 a's + 10 b's
    services.ingest_text(
        text=oversized,
        title="Big Source",
        source_kind="manual",
        source_url=None,
        console=Console(),
    )
    captured = (tmp_vault["SOURCES"] / "big-source.md").read_text()
    assert captured == oversized[:50]
    assert captured in seen[0]  # model got exactly the truncated text...
    assert "b" * 11 not in seen[0]  # ...never the untruncated overflow


def test_ingest_requires_exactly_one_input(tmp_vault, monkeypatch):
    from sabnyx.commands import ingest as ingest_mod

    runner = CliRunner()
    result = runner.invoke(ingest_mod.ingest_cmd, [])
    assert result.exit_code == 2


def test_ingest_downgrades_urlless_bookmark_to_note(tmp_vault, monkeypatch):
    """The model may classify pasted text as `bookmark` with no URL in sight;
    the writer downgrades it to `note` instead of writing an invalid file."""
    from sabnyx.commands import ingest as ingest_mod

    urlless_bookmark = IngestChangeset(
        summary="pasted text the model took for a bookmark",
        intake_files=[
            ProposedIntake(
                type="bookmark",
                title="Looks Like A Bookmark",
                description="a pasted snippet the model classified as a bookmark, no URL known",
                tags=[],
                body="No URL anywhere in this text.",
            )
        ],
    )
    monkeypatch.setattr(ingest_mod.llm, "parse_structured", lambda **kw: urlless_bookmark)
    result = CliRunner().invoke(
        ingest_mod.ingest_cmd,
        ["--stdin", "--title", "Pasted", "--yes"],
        input="pasted text with no url\n",
    )
    assert result.exit_code == 0, result.output
    assert "downgrade" in result.output
    intake = tmp_vault["INTAKE"] / "looks-like-a-bookmark.md"
    assert intake.exists()
    text = intake.read_text()
    assert "type: note" in text
    assert "type: bookmark" not in text


# -- provenance trust: remote content must not be auto-promotable ------------------


def test_local_ingest_is_trusted_provenance(tmp_vault, monkeypatch):
    from sabnyx import config, services

    result, _ = _run_ingest(tmp_vault, monkeypatch, ["--stdin", "--title", "Local Source", "--yes"])
    assert result.exit_code == 0, result.output
    intake = (tmp_vault["INTAKE"] / "markdown-first-publishing.md").read_text()
    assert "source_agent: sabnyx-ingest" in intake
    # and that agent is in the default trusted set (would auto-promote)
    assert services.ACTOR_INGEST in config.trusted_sources()


def test_url_ingest_is_non_trusted_provenance(tmp_vault, monkeypatch):
    from sabnyx import config, services
    from sabnyx.commands import ingest as ingest_mod

    monkeypatch.setattr(ingest_mod.sources, "fetch_url", lambda url: "remote body text\n")
    result, _ = _run_ingest(tmp_vault, monkeypatch, ["--url", "https://example.com/post", "--yes"])
    assert result.exit_code == 0, result.output

    intake = (tmp_vault["INTAKE"] / "markdown-first-publishing.md").read_text()
    assert "source_agent: sabnyx-ingest-web" in intake
    # the web actor is NOT trusted -> cannot auto-promote unattended
    assert services.ACTOR_INGEST_WEB not in config.trusted_sources()


def test_url_ingest_fetches_and_stores_the_normalized_url(tmp_vault, monkeypatch):
    """`sabnyx ingest --url` and Telegram must agree on what one page is
    called: the URL is normalized before it is fetched and before it is
    written into the source's provenance header."""
    from sabnyx.commands import ingest as ingest_mod

    fetched: list[str] = []

    def fetch(url: str) -> str:
        fetched.append(url)
        return "remote body text\n"

    monkeypatch.setattr(ingest_mod.sources, "fetch_url", fetch)
    result, _ = _run_ingest(
        tmp_vault, monkeypatch, ["--url", "https://Example.net/post?utm_source=feed#top", "--yes"]
    )
    assert result.exit_code == 0, result.output

    assert fetched == ["https://example.net/post"]
    (source,) = tmp_vault["SOURCES"].glob("*.md")
    assert source.read_text().startswith("<!-- source-url: https://example.net/post -->\n")


def test_auto_promote_rejects_web_provenance():
    from sabnyx import services

    base = {
        "type": "bookmark",
        "description": "a sufficiently long description of a remote bookmark source",
        "source": "web",
        "status": "draft",
    }
    trusted = {services.ACTOR_INGEST}
    common = {"trusted": trusted, "atlas_slugs": set(), "source_slug": "x"}

    web = services.auto_promote_decision(
        {**base, "source_agent": services.ACTOR_INGEST_WEB}, "intake", **common
    )
    assert not web.promotable
    assert any("not in trusted" in r for r in web.reasons)

    local = services.auto_promote_decision(
        {**base, "source_agent": services.ACTOR_INGEST}, "intake", **common
    )
    assert local.promotable


def test_walk_vault_md_excludes_sources(tmp_vault):
    from sabnyx import paths as paths_mod
    from sabnyx import util

    (tmp_vault["SOURCES"] / "raw.md").write_text("no frontmatter here")
    (tmp_vault["INTAKE"] / "x.md").write_text("---\ntype: thought\n---\n")
    found = [p for p in tmp_vault["VAULT"].rglob("*.md") if paths_mod.SOURCES not in p.parents]
    # the util walk applies the same exclusion via paths.SOURCES
    walked = util.walk_vault_md(tmp_vault["VAULT"])
    assert all(paths_mod.SOURCES not in p.parents for p in walked)
    assert (tmp_vault["INTAKE"] / "x.md") in found


REMINDER = "waiting for review — sabnyx tend --retriage --threshold 1"


def test_ingest_without_backlog_prints_no_reminder(tmp_vault, monkeypatch):
    monkeypatch.delenv("SABNYX_TRUSTED_SOURCES", raising=False)
    # stdin ingest is trusted provenance, so its own file does not wait
    result, _ = _run_ingest(tmp_vault, monkeypatch, ["--stdin", "--title", "Src", "--yes"])
    assert result.exit_code == 0, result.output
    assert "ingest complete (2 file(s))" in result.output  # note + observation
    assert REMINDER not in result.output


def test_ingest_names_the_review_queue_only_after_a_write(tmp_vault, monkeypatch):
    from test_tend import _good_meta, _make_intake

    monkeypatch.delenv("SABNYX_TRUSTED_SOURCES", raising=False)
    _make_intake(
        tmp_vault["INTAKE"], "from-phone", _good_meta("note", source_agent="sabnyx-telegram")
    )
    result, _ = _run_ingest(tmp_vault, monkeypatch, ["--stdin", "--title", "Src", "--yes"])
    assert result.exit_code == 0, result.output
    assert f"1 {REMINDER}" in result.output

    # same proposal again: nothing new is written, so no reminder
    result, _ = _run_ingest(tmp_vault, monkeypatch, ["--stdin", "--title", "Src 2", "--yes"])
    assert result.exit_code == 0, result.output
    assert "ingest complete (0 file(s))" in result.output
    assert REMINDER not in result.output


# -- binary files and truncation (audit S4) --------------------------------------

PDF_BYTES = (
    b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<< /Length 9 >>\nstream\n\x00\x01\x9c\xff\xfe\x00\x8a\n"
)


def _ingest_stub(monkeypatch) -> list[str]:
    seen: list[str] = []

    def fake(**kwargs):
        seen.append(kwargs["user"])
        return IngestChangeset(summary="nothing extracted")

    monkeypatch.setattr(llm, "parse_structured", fake)
    return seen


def test_s4_ingest_refuses_a_binary_file(tmp_vault, monkeypatch, tmp_path):
    from sabnyx.commands import ingest

    seen = _ingest_stub(monkeypatch)
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(PDF_BYTES * 20)

    result = CliRunner().invoke(ingest.ingest_cmd, [str(pdf), "--yes"])

    captured = list(tmp_vault["SOURCES"].glob("*.md"))
    assert not seen, "PDF bytes were sent to the model"
    assert not captured, f"PDF bytes were stored as a text source: {captured}"
    assert result.exit_code != 0


def test_s4_ingest_says_when_it_truncates(tmp_vault, monkeypatch, tmp_path):
    from sabnyx.commands import ingest

    _ingest_stub(monkeypatch)
    monkeypatch.setattr(sources, "MAX_SOURCE_CHARS", 50)
    long = tmp_path / "long.md"
    long.write_text("word " * 100, encoding="utf-8")

    result = CliRunner().invoke(ingest.ingest_cmd, [str(long), "--yes"])

    assert result.exit_code == 0, result.output
    stored = next(tmp_vault["SOURCES"].glob("*.md")).read_text(encoding="utf-8")
    assert len(stored) == 50  # the cut happened
    assert "truncat" in result.output.lower() or "cut" in result.output.lower(), result.output


def test_ingest_url_fetch_failure_is_a_message_not_a_traceback(tmp_vault, monkeypatch):
    from sabnyx.commands import ingest as ingest_mod

    def refuse(url):
        raise RuntimeError(f"could not fetch {url}: not a text response (application/pdf)")

    monkeypatch.setattr(ingest_mod.sources, "fetch_url", refuse)
    result, calls = _run_ingest(tmp_vault, monkeypatch, ["--url", "https://example.com/a.pdf"])

    assert result.exit_code == 1
    assert "not a text response (application/pdf)" in result.output
    assert not calls
    assert not list(tmp_vault["SOURCES"].glob("*.md"))


def test_ingest_local_html_file_strips_non_text_content(tmp_vault, monkeypatch, tmp_path):
    from sabnyx.commands import ingest

    seen = _ingest_stub(monkeypatch)
    page = tmp_path / "saved-article.html"
    page.write_text(
        "<html><head><title>Saved</title><style>body{}</style></head>"
        "<body><svg><path d='M0 0'/></svg><p>Core claim.</p></body></html>",
        encoding="utf-8",
    )

    result = CliRunner().invoke(ingest.ingest_cmd, [str(page), "--yes"])

    assert result.exit_code == 0, result.output
    stored = (tmp_vault["SOURCES"] / "saved-article.md").read_text(encoding="utf-8")
    assert stored == "# Saved\n\nCore claim."
    assert "M0 0" not in seen[0]
    assert "Core claim." in seen[0]
