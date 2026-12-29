"""`sabnyx new` — create an intake file with a valid frontmatter skeleton."""

from __future__ import annotations

import sys
from typing import get_args

import click
from pydantic import ValidationError
from rich.console import Console

from .. import fm, ledger, services, writers
from ..paths import DATA_ROOT, INTAKE, ensure_tree
from ..schemas import IntakeFrontmatter, ObservationCategory, ProposedObservation
from ..util import slugify


@click.command("new")
@click.option(
    "--type",
    "type_",
    type=click.Choice(["bookmark", "paper", "note", "thought", "observation"]),
    required=True,
    help="Content type. 'observation' routes to vault/intake/.observations/.",
)
@click.option("--title", prompt=True, help="Short title (becomes the slug).")
@click.option("--description", prompt=True, help="30-200 chars: what is this and why.")
@click.option("--source-url", default=None, help="Required for bookmark/paper.")
@click.option(
    "--source-date",
    default=None,
    help="ISO date of the source itself (e.g. paper publication date).",
)
@click.option("--tags", default="", help="Comma-separated tags.")
@click.option(
    "--category",
    type=click.Choice(get_args(ObservationCategory)),
    default=None,
    help="For type=observation only.",
)
@click.pass_context
def new_cmd(
    ctx: click.Context,
    type_: str,
    title: str,
    description: str,
    source_url: str | None,
    source_date: str | None,
    tags: str,
    category: ObservationCategory | None,
) -> None:
    """Create an intake file with a valid frontmatter skeleton."""
    ensure_tree()
    slug = slugify(title)
    tag_list = [t.strip() for t in tags.split(",") if t.strip()]

    if type_ == "observation":
        if not category:
            click.echo("--category is required for observation", err=True)
            sys.exit(2)
        _new_observation(title, description, category)
        return

    # source_url-required-for-bookmark/paper is enforced by the
    # IntakeFrontmatter schema (Gate 2), via the pre-write validation below.
    path = INTAKE / f"{slug}.md"
    meta: dict = {
        "type": type_,
        "description": description,
        "source": "manual",
        "tags": tag_list,
        "status": "draft",
        "created": ledger.now().isoformat(),
        "source_agent": "sabnyx-cli",
    }
    if source_url:
        meta["source_url"] = source_url
    if source_date:
        meta["source_date"] = source_date
    body = f"# {title}\n\n"

    # Validate the frontmatter BEFORE touching disk: an invalid dict (short
    # description, urlless bookmark, ...) must never write-then-delete.
    try:
        IntakeFrontmatter.model_validate(meta)
    except ValidationError as e:
        errors = "; ".join(
            f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors()
        )
        click.echo(f"invalid frontmatter, nothing written: {errors}", err=True)
        sys.exit(3)

    # Runs after the frontmatter check above, so a request that is BOTH
    # invalid AND targets an existing path exits 3 ("invalid frontmatter"),
    # not 1 ("refusing to overwrite"). Intentional precedence -- validation
    # must never depend on what's already on disk -- but callers relying on
    # exit code 1 to detect collisions should validate first.
    if path.exists():
        click.echo(f"refusing to overwrite: {path}", err=True)
        sys.exit(1)

    fm.write(path, meta, body)

    # validate what we just wrote (belt + suspenders)
    try:
        fm.load(path)
    except fm.FrontmatterError as e:
        click.echo(f"WROTE INVALID FILE, deleting: {e}", err=True)
        path.unlink()
        sys.exit(3)

    ledger.append_event(
        kind="intake.created",
        actor="sabnyx-cli",
        subject=str(path.relative_to(DATA_ROOT)),
        payload={
            "type": meta["type"],
            "description": description,
            "category": category,
            "slug": slug,
        },
    )
    # Provenance log (Gate 3): manual creation is an ingestion too.
    writers.append_knowledge_log(
        "new", title, {"file": str(path.relative_to(DATA_ROOT)), "type": meta["type"]}
    )
    click.echo(str(path))
    # stderr: stdout stays the bare path, for `$(sabnyx new ...)`.
    if reminder := services.review_reminder():
        click.echo(reminder, err=True)


def _new_observation(title: str, description: str, category: ObservationCategory) -> None:
    """`new --type observation` through the shared writer (D2): one filename
    and metadata path for every producer. Exit codes keep their meaning and
    precedence (validation never depends on disk): invalid → 3, a name
    already taken → 1. The writer's console is quiet; this command keeps its
    own messages, and prints the path on success as before.
    """
    out = writers.write_observation(
        ProposedObservation(category=category, title=title, body=description, involves=[]),
        producer="manual",
        actor="sabnyx-cli",
        console=Console(quiet=True),
    )
    if out.kind == "invalid":
        click.echo(f"invalid frontmatter, nothing written: {out.error}", err=True)
        sys.exit(3)
    if out.kind == "exists":
        click.echo(f"refusing to overwrite: {out.path}", err=True)
        sys.exit(1)
    if out.kind in ("already_pending", "suppressed"):
        # Unreachable until `new --involves/--target` (B6) gives these
        # observations an identity; mapped so a later change can't fall
        # through to a silent success.
        click.echo(f"already tracked ({out.kind}): {out.path}", err=True)
        sys.exit(1)
    # Provenance log (Gate 3): manual creation is an ingestion too.
    writers.append_knowledge_log("new", title, {"file": out.rel, "type": "observation"})
    click.echo(str(out.path))
