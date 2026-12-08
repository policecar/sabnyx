"""Stopping a daemon is not a failure.

systemd stops a service with SIGTERM. Python's default action ends the
process "killed by signal"; under `uv run` (the documented ExecStart) that
becomes a non-zero exit code, and systemd logged every restart of
sabnyx-serve as `status=1/FAILURE`. Both daemons now exit 0 on SIGTERM.
Real processes: the signal's default action cannot be seen in-process.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys

import pytest


def _free_port() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return str(s.getsockname()[1])


@pytest.mark.parametrize(
    ("command", "ready"),
    [
        (["serve"], "serving"),
        (["serve-http", "--port", "PORT"], "serving R1 ingress"),
    ],
    ids=["serve", "serve-http"],
)
def test_sigterm_stops_the_daemon_with_exit_code_0(tmp_path, command, ready):
    args = [_free_port() if a == "PORT" else a for a in command]
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "PYTHONUNBUFFERED": "1",
        "SABNYX_DATA_DIR": str(tmp_path / "data"),
        "SABNYX_TELEGRAM_ALLOW": "1",  # no token: serve polls, fails, retries
        "SABNYX_R1_KEYS": "test-key",
    }
    (tmp_path / "data").mkdir()
    proc = subprocess.Popen(
        [sys.executable, "-c", "from sabnyx.cli import main; main()", *args],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        assert proc.stdout is not None
        seen = ""
        while ready not in seen:
            line = proc.stdout.readline()
            assert line, f"daemon exited before it was ready: {seen!r}"
            seen += line

        proc.send_signal(signal.SIGTERM)

        assert proc.wait(timeout=20) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
