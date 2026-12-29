"""recipes/heartbeat.sh: tend, then project the face from the same vault.

The real script runs with `uv` replaced by a stub that logs its arguments;
nothing is installed, run or projected.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from sabnyx.paths import ROOT


def _layout(tmp_path: Path, where_answer: str) -> dict[str, Path]:
    """Split layout (code checkout and data dir apart) and a stub `uv` that
    logs each call and answers `uv run sabnyx where` with `where_answer`
    (empty: the call fails)."""
    layout = {
        "code": tmp_path / "sabnyx",
        "data": tmp_path / "sabnyx-vault",
        "halbor": tmp_path / "halbor",
        "shim": tmp_path / "bin",
        "calls": tmp_path / "uv-calls.txt",
    }
    for d in (layout["code"], layout["data"] / "vault" / "atlas", layout["halbor"], layout["shim"]):
        d.mkdir(parents=True)
    (layout["halbor"] / "pyproject.toml").write_text("[project]\nname='halbor'\n", encoding="utf-8")
    answer = f'echo "{where_answer}"' if where_answer else "exit 1"
    uv = layout["shim"] / "uv"
    # Stands in for `uv run sabnyx tend`, `uv run sabnyx where` and
    # `uv run halbor project`.
    uv.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$*" >> "{layout["calls"]}"\n'
        f'if [ "$*" = "run sabnyx where" ]; then {answer}; fi\n',
        encoding="utf-8",
    )
    uv.chmod(0o755)
    return layout


def _run(layout: dict[str, Path], tmp_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(ROOT / "recipes" / "heartbeat.sh")],
        env={
            "PATH": f"{layout['shim']}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "SABNYX_REPO": str(layout["code"]),
            "HALBOR_REPO": str(layout["halbor"]),
            "SABNYX_DATA_DIR": str(layout["data"]),
        },
        capture_output=True,
        text=True,
    )


def test_s11_heartbeat_projects_the_vault_tend_ran_on(tmp_path):
    """Split layout (code checkout and data dir apart): the face must be
    projected from the vault that `tend` just maintained, as sabnyx names it."""
    layout = _layout(tmp_path, where_answer=str(tmp_path / "sabnyx-vault" / "vault"))

    result = _run(layout, tmp_path)

    assert result.returncode == 0, result.stderr
    lines = layout["calls"].read_text(encoding="utf-8").splitlines()
    data = layout["data"]
    halbor = [line for line in lines if line.startswith("run halbor")]
    assert halbor == [f"run halbor project --vault {data / 'vault'}"], halbor
    assert lines == [
        "run sabnyx tend --yes",
        "run sabnyx where",
        f"run halbor project --vault {data / 'vault'}",
    ]


@pytest.mark.parametrize("answer", ["", "/no/such/vault"], ids=["where-fails", "not-a-folder"])
def test_heartbeat_skips_the_face_when_the_vault_path_is_unknown(tmp_path, answer):
    """Downstream only: no path from sabnyx means no projection, and the
    heartbeat still succeeds."""
    layout = _layout(tmp_path, where_answer=answer)

    result = _run(layout, tmp_path)

    assert result.returncode == 0, result.stderr
    lines = layout["calls"].read_text(encoding="utf-8").splitlines()
    assert lines == ["run sabnyx tend --yes", "run sabnyx where"]
    assert "face not projected" in result.stderr
