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


@pytest.mark.xfail(
    strict=True,
    reason="audit S9: promote checks the name only in the target type's folder, not atlas-wide",
)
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
