"""`sabnyx where` — print the path of the vault this sabnyx works on.

For scripts that hand the vault to another tool: recipes/heartbeat.sh gives
it to halbor. The path comes from the same resolution every command uses
(`SABNYX_DATA_DIR` from the environment or `.env`, else the code checkout),
so a script never works it out on its own and cannot disagree with `tend`.

Read-only: nothing is written, created or ledgered. CLI only; no chat or HTTP
route calls it (the path names the machine's folder layout).
"""

from __future__ import annotations

import click

from .. import paths


@click.command("where")
def where_cmd() -> None:
    """Print the vault path, on one line and nothing else."""
    click.echo(str(paths.VAULT))
