"""sabnyx — CLI entrypoint."""

from __future__ import annotations

import click

from . import __version__
from .commands.ask import ask_cmd
from .commands.entities import entities_cmd
from .commands.health import health_cmd
from .commands.ingest import ingest_cmd
from .commands.lint import lint_cmd
from .commands.new import new_cmd
from .commands.observations import observations_cmd
from .commands.promote import promote_cmd
from .commands.reconcile import reconcile_cmd
from .commands.reweave import reweave_cmd
from .commands.scan import scan_cmd
from .commands.serve import serve_cmd
from .commands.serve_http import serve_http_cmd
from .commands.tend import tend_cmd
from .commands.triage import triage_cmd
from .commands.verify import verify_cmd
from .commands.where import where_cmd


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, prog_name="sabnyx")
def main() -> None:
    """sabnyx — a personal knowledge vault with a three-tier pipeline."""
    # Load .env / moonshot from the repo root (gitignored) so provider
    # credentials are available without an exported environment. Real env
    # vars always win — load_local_env never overrides what is already set.
    from .config import load_local_env

    load_local_env()


main.add_command(new_cmd)
main.add_command(ingest_cmd)
main.add_command(ask_cmd)
main.add_command(lint_cmd)
main.add_command(tend_cmd)
main.add_command(triage_cmd)
main.add_command(promote_cmd)
main.add_command(reconcile_cmd)
main.add_command(reweave_cmd)
main.add_command(scan_cmd)
main.add_command(entities_cmd)
main.add_command(health_cmd)
main.add_command(observations_cmd)
main.add_command(serve_cmd)
main.add_command(serve_http_cmd)
main.add_command(verify_cmd)
main.add_command(where_cmd)


if __name__ == "__main__":
    main()
