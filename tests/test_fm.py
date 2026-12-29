"""fm.load: a file it cannot decode is a per-file frontmatter error."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from sabnyx import fm, ledger, llm
from sabnyx.schemas import ReweaveChangeset

DESCRIPTION = "a long enough description that satisfies the 30 char limit here"
LATIN1_PAGE = "---\ntype: concept\ndescription: caf\xe9\n---\nbody\n".encode("latin-1")


def _atlas(dir_: Path, slug: str) -> Path:
    p = dir_ / f"{slug}.md"
    fm.write(
        p,
        {
            "type": "concept",
            "description": DESCRIPTION,
            "tags": [],
            "status": "final",
            "promoted_from": None,
            "promoted_date": "2026-06-12",
            "last_verified": "2026-06-12",
            "proof": None,
        },
        f"# {slug}\n\nbody\n",
    )
    return p


def test_load_raises_frontmatter_error_for_non_utf8(tmp_vault):
    page = tmp_vault["ATLAS_CONCEPTS"] / "latin1.md"
    page.write_bytes(LATIN1_PAGE)

    with pytest.raises(fm.FrontmatterError) as info:
        fm.load(page)

    assert info.value.path == page
    assert info.value.kind == "atlas"
    assert info.value.errors == ["not valid UTF-8: invalid continuation byte at byte 34"]


def test_load_lets_a_missing_file_raise_oserror(tmp_vault):
    with pytest.raises(FileNotFoundError):
        fm.load(tmp_vault["ATLAS_CONCEPTS"] / "absent.md")


@pytest.mark.parametrize("command", ["health", "triage", "entities-list", "tend-reweave"])
def test_s3_non_utf8_page_is_reported_not_a_crash(tmp_vault, monkeypatch, command):
    """A page saved as Latin-1 is a per-file problem: the command must report
    or skip it and finish, as it does for malformed YAML."""
    from sabnyx.commands import entities, health, tend, triage

    _atlas(tmp_vault["ATLAS_CONCEPTS"], "good-page")
    if command == "triage":
        (tmp_vault["INTAKE"] / "latin1.md").write_bytes(LATIN1_PAGE)
    else:
        (tmp_vault["ATLAS_CONCEPTS"] / "latin1.md").write_bytes(LATIN1_PAGE)

    if command == "health":
        result = CliRunner().invoke(health.health_cmd, [])
    elif command == "triage":
        result = CliRunner().invoke(triage.triage_cmd, [])
    elif command == "entities-list":
        result = CliRunner().invoke(entities.entities_cmd, ["list"])
    else:
        ledger.append_event(
            plane="intent",
            kind="reweave.proposed",
            actor="sabnyx-cli",
            subject="vault/atlas/concepts/latin1.md",
            payload={},
        )
        monkeypatch.setattr(
            llm, "parse_structured", lambda **kw: ReweaveChangeset(summary="nothing to add")
        )
        result = CliRunner().invoke(tend.tend_cmd, ["--yes", "--no-health"])

    assert not isinstance(result.exception, UnicodeDecodeError), repr(result.exception)
