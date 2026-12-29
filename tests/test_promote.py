"""`sabnyx promote`: one atlas page per slug, whatever its type folder."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from click.testing import CliRunner

from sabnyx import fm

DESCRIPTION = "a long enough description that satisfies the 30 char limit here"


def _intake_meta() -> dict:
    return {
        "type": "note",
        "description": DESCRIPTION,
        "source": "web",
        "status": "draft",
        "created": datetime.now(UTC).isoformat(),
        "source_agent": "sabnyx-ingest",
    }


def _atlas(dir_: Path, slug: str, type_: str = "concept") -> Path:
    p = dir_ / f"{slug}.md"
    fm.write(
        p,
        {
            "type": type_,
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


def test_s9_promote_refuses_a_slug_that_exists_elsewhere_in_the_atlas(tmp_vault):
    from sabnyx import context
    from sabnyx.commands import promote as promote_mod

    _atlas(tmp_vault["ATLAS_REFERENCES"], "x", type_="reference")
    src = tmp_vault["INTAKE"] / "x.md"
    fm.write(src, _intake_meta(), "# x\n\ncontent\n")

    result = CliRunner().invoke(promote_mod.promote_cmd, [str(src), "--as", "concept"])

    both = sorted(p.parent.name for p in tmp_vault["ATLAS"].rglob("x.md"))
    index = context.slug_index(tmp_vault["ATLAS"])
    assert both == ["references"], (
        f"two atlas pages now share the slug 'x' ({both}); the LLM context index keeps only "
        f"{index['x'].parent.name}/x.md"
    )
    assert result.exit_code != 0


def test_promote_names_the_page_that_has_the_slug(tmp_vault):
    from sabnyx.commands import promote as promote_mod

    _atlas(tmp_vault["ATLAS_REFERENCES"], "x", type_="reference")
    src = tmp_vault["INTAKE"] / "x.md"
    fm.write(src, _intake_meta(), "# x\n\ncontent\n")

    result = CliRunner().invoke(promote_mod.promote_cmd, [str(src), "--as", "concept"])

    assert result.exit_code == 1
    assert "target exists: vault/atlas/references/x.md" in result.output
    assert src.exists()


def test_promote_file_refuses_a_slug_taken_in_another_folder_case_ignored(tmp_vault):
    """The service guard, for tend's callers too: the index lowercases stems."""
    from sabnyx import ledger, services

    existing = _atlas(tmp_vault["ATLAS_REFERENCES"], "X", type_="reference")
    original = existing.read_text(encoding="utf-8")
    src = tmp_vault["INTAKE"] / "x.md"
    fm.write(src, _intake_meta(), "# x\n\ncontent\n")

    with pytest.raises(RuntimeError, match="is taken by vault/atlas/references/X.md"):
        services.promote_file(src, "concept", actor="test-actor")

    assert not (tmp_vault["ATLAS_CONCEPTS"] / "x.md").exists()
    assert existing.read_text(encoding="utf-8") == original
    assert src.exists()
    assert "atlas.promoted" not in [e.kind for e in ledger.replay()]
