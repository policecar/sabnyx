"""The code repo's commit-msg hook: no chat or session URL in a commit message.

This repository is public and AGENTS.md §9 keeps session URLs out of commit
messages. Claude Code adds a `Claude-Session:` trailer by default; three such
commits reached `main`. `.claude/settings.json` turns the trailer off at the
source, and this hook refuses a message that still carries one.
Real git repositories under tmp_path; the scripts are run as shipped.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / "ops" / "scripts" / "commit-msg.sh"
INSTALLER = ROOT / "ops" / "scripts" / "install-code-hooks.sh"

SESSION = "https://claude.ai/code/session_01AbCdEfGhIjKlMnOpQrStUv"


def _check(tmp_path: Path, message: str) -> subprocess.CompletedProcess[str]:
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text(message, encoding="utf-8")
    return subprocess.run(["bash", str(HOOK), str(msg)], capture_output=True, text=True)


@pytest.mark.parametrize(
    "message",
    [
        f"fix: a thing\n\nClaude-Session: {SESSION}",
        f"fix: a thing\n\nCo-Authored-By: X <x@example.net>\nClaude-Session: {SESSION}\n",
        f"fix: a thing\n\nsee {SESSION}\n",
        "fix: a thing\n\nclaude-session: redacted\n",
        "fix: a thing\n\ndiscussed in https://claude.ai/chat/0a1b2c3d-0000-4000-8000-000000000000\n",
        "fix: a thing\n\nsee https://claude.ai/share/0a1b2c3d-0000-4000-8000-000000000000\n",
        # With -m or -F git keeps lines that start with '#'; only an editor
        # session strips them. The hook cannot tell, so it reads them.
        f"fix: a thing\n\n#42 was discussed in {SESSION}\n",
        # Git cuts at its scissors line only in an editor session. In a -m/-F
        # message the line is ordinary text and what follows is committed.
        "fix: a thing\n\n# ------------------------ >8 ------------------------\n"
        f"Claude-Session: {SESSION}\n",
    ],
    ids=[
        "no-final-newline",
        "trailer",
        "url-in-body",
        "trailer-any-case",
        "chat-url",
        "share-url",
        "hash-line",
        "scissors-without-diff",
    ],
)
def test_hook_refuses_a_session_or_chat_url(tmp_path, message):
    result = _check(tmp_path, message)

    assert result.returncode == 1
    assert "session" in result.stderr
    assert "AGENTS.md" in result.stderr


@pytest.mark.parametrize(
    "message",
    [
        "fix: a thing\n\nCo-Authored-By: Claude <noreply@anthropic.com>\n",
        "docs: explain the Claude session rule\n\nSee https://claude.com/claude-code\n",
        # `git commit -v` appends the diff below a scissors line and discards
        # it afterwards; a diff that mentions such a URL is not the message.
        "fix: a thing\n\n# Please enter the commit message.\n"
        "# ------------------------ >8 ------------------------\n"
        "# Do not modify or remove the line above.\n"
        f'diff --git a/t.py b/t.py\n+SESSION = "{SESSION}"\n',
        # The scissors line starts with core.commentChar, not always '#'.
        "fix: a thing\n\n; Please enter the commit message.\n"
        "; ------------------------ >8 ------------------------\n"
        "; Do not modify or remove the line above.\n"
        f'diff --git a/t.py b/t.py\n+SESSION = "{SESSION}"\n',
        # A diff far longer than a pipe buffer is still recognised as one.
        "fix: a thing\n\n# ------------------------ >8 ------------------------\n"
        "diff --git a/t.py b/t.py\n" + f'+SESSION = "{SESSION}"\n' * 20_000,
    ],
    ids=[
        "co-author-only",
        "prose-and-product-url",
        "verbose-diff",
        "verbose-diff-other-char",
        "verbose-diff-long",
    ],
)
def test_hook_accepts_an_ordinary_message(tmp_path, message):
    result = _check(tmp_path, message)

    assert result.returncode == 0, result.stderr


def _repo_with_scripts(tmp_path: Path) -> Path:
    """A throwaway repository holding a copy of ops/scripts, so the installer
    never touches the hooks of the checkout the tests run from."""
    repo = tmp_path / "repo"
    (repo / "ops" / "scripts").mkdir(parents=True)
    for script in (HOOK, INSTALLER):
        (repo / "ops" / "scripts" / script.name).write_bytes(script.read_bytes())
    # --template=: no hooks from this machine's git template directory.
    subprocess.run(["git", "init", "-q", "--template=", str(repo)], check=True)
    return repo


def _commit(repo: Path, message: str) -> subprocess.CompletedProcess[str]:
    (repo / "file.txt").write_text(message, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "file.txt"], check=True)
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.net"]
    return subprocess.run(
        ["git", "-C", str(repo), *identity, "commit", "-q", "-m", message],
        capture_output=True,
        text=True,
    )


def test_installed_hook_stops_the_commit(tmp_path):
    repo = _repo_with_scripts(tmp_path)
    installed = subprocess.run(
        ["bash", str(repo / "ops" / "scripts" / INSTALLER.name)], capture_output=True, text=True
    )
    assert installed.returncode == 0, installed.stderr

    refused = _commit(repo, f"fix: a thing\n\nClaude-Session: {SESSION}")
    accepted = _commit(repo, "fix: a thing")

    assert refused.returncode != 0
    assert accepted.returncode == 0, accepted.stderr
    log = subprocess.run(
        ["git", "-C", str(repo), "log", "--format=%B"], capture_output=True, text=True
    ).stdout
    assert "Claude-Session" not in log


def test_verbose_commit_with_another_comment_char_is_not_refused_for_its_diff(tmp_path):
    """Real git: `commit -v` with core.commentChar set, on a change whose diff
    mentions a session URL while the message does not."""
    repo = _repo_with_scripts(tmp_path)
    subprocess.run(["bash", str(repo / "ops" / "scripts" / INSTALLER.name)], check=True)
    (repo / "t.py").write_text(f'SESSION = "{SESSION}"\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "t.py"], check=True)

    result = subprocess.run(
        [
            *("git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.net"),
            *("-c", "core.commentChar=;", "commit", "-q", "-v", "--edit", "-m", "add t"),
        ],
        env={**os.environ, "GIT_EDITOR": "true"},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_installer_keeps_a_different_existing_hook(tmp_path):
    """Someone's own commit-msg hook is not silently replaced."""
    repo = _repo_with_scripts(tmp_path)
    own = repo / ".git" / "hooks" / "commit-msg"
    own.parent.mkdir(exist_ok=True)
    own.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    result = subprocess.run(
        ["bash", str(repo / "ops" / "scripts" / INSTALLER.name)], capture_output=True, text=True
    )

    assert result.returncode == 1
    assert "already exists" in result.stderr
    assert own.read_text(encoding="utf-8") == "#!/bin/sh\nexit 0\n"


def test_installer_replaces_its_own_older_hook(tmp_path):
    """The installed hook is a copy, so it goes stale when the script changes;
    installing again must update it without asking for a manual delete."""
    repo = _repo_with_scripts(tmp_path)
    cmd = ["bash", str(repo / "ops" / "scripts" / INSTALLER.name)]
    assert subprocess.run(cmd, capture_output=True).returncode == 0
    source = repo / "ops" / "scripts" / HOOK.name
    source.write_text(source.read_text(encoding="utf-8") + "# a later version\n", encoding="utf-8")

    result = subprocess.run(cmd, capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    installed = (repo / ".git" / "hooks" / "commit-msg").read_text(encoding="utf-8")
    assert installed.endswith("# a later version\n")


def test_installer_can_be_run_again(tmp_path):
    repo = _repo_with_scripts(tmp_path)
    cmd = ["bash", str(repo / "ops" / "scripts" / INSTALLER.name)]

    assert subprocess.run(cmd, capture_output=True).returncode == 0
    assert subprocess.run(cmd, capture_output=True).returncode == 0
    assert os.access(repo / ".git" / "hooks" / "commit-msg", os.X_OK)


def test_committed_claude_settings_turn_the_session_url_off():
    """The tracked settings file is what cloud sessions and other machines
    read; a user-level setting does not reach them."""
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))

    assert settings["attribution"]["sessionUrl"] is False
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "check-ignore", "-q", ".claude/settings.json"]
    )
    assert tracked.returncode == 1, ".claude/settings.json is ignored by .gitignore"
