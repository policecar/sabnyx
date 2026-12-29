"""`sabnyx where`: the vault path every command resolves, and nothing else."""

from __future__ import annotations

from click.testing import CliRunner

from sabnyx.cli import main


def test_where_prints_the_vault_path_only(tmp_vault):
    before = sorted(tmp_vault["DATA_ROOT"].rglob("*"))

    result = CliRunner().invoke(main, ["where"])

    assert result.exit_code == 0, result.output
    assert result.output == f"{tmp_vault['VAULT']}\n"
    assert sorted(tmp_vault["DATA_ROOT"].rglob("*")) == before  # read-only
