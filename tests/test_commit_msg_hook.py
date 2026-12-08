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
HOOK = ROOT / "ops" / "scripts" / "no-session-url.sh"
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
        # Git cuts at its scissors line only with -v or commit.verbose.
        # Otherwise the line is ordinary text and what follows is committed.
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


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.net"]
    return subprocess.run(
        ["git", "-C", str(repo), *identity, *args], capture_output=True, text=True
    )


def _repo_with_remote(tmp_path: Path) -> tuple[Path, Path]:
    repo = _repo_with_scripts(tmp_path)
    subprocess.run(["bash", str(repo / "ops" / "scripts" / INSTALLER.name)], check=True)
    hub = tmp_path / "hub.git"
    subprocess.run(["git", "init", "-q", "--bare", "--template=", str(hub)], check=True)
    _git(repo, "remote", "add", "origin", str(hub))
    assert _commit(repo, "first").returncode == 0
    assert _git(repo, "push", "-q", "origin", "HEAD:refs/heads/main").returncode == 0
    return repo, hub


def _reused_verbose_message(tmp_path: Path) -> Path:
    """What `.git/COMMIT_EDITMSG` holds after a `commit -v` session: the
    message, then git's scissors line and the diff. Committed again with
    `commit -F`, git keeps all of it."""
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text(
        "fix: a thing\n\n"
        "# ------------------------ >8 ------------------------\n"
        "# Do not modify or remove the line above.\n"
        f'diff --git a/t.py b/t.py\n+SESSION = "{SESSION}"\n',
        encoding="utf-8",
    )
    return msg


def test_pre_push_refuses_a_commit_whose_stored_message_has_a_session_url(tmp_path):
    """The commit-msg hook cannot see git's flags and lets this message
    through; the stored message is checked before it is published."""
    repo, hub = _repo_with_remote(tmp_path)
    (repo / "file.txt").write_text("second", encoding="utf-8")
    _git(repo, "add", "file.txt")
    committed = _git(repo, "commit", "-q", "-F", str(_reused_verbose_message(tmp_path)))
    assert committed.returncode == 0, committed.stderr
    assert SESSION in _git(repo, "log", "-1", "--format=%B").stdout
    before = _git(repo, "--git-dir", str(hub), "rev-parse", "main").stdout

    pushed = _git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")

    assert pushed.returncode != 0
    assert "pre-push" in pushed.stderr
    assert "AGENTS.md" in pushed.stderr
    assert _git(repo, "--git-dir", str(hub), "rev-parse", "main").stdout == before


def test_pre_push_refuses_a_new_branch_carrying_such_a_commit(tmp_path):
    repo, hub = _repo_with_remote(tmp_path)
    (repo / "file.txt").write_text("second", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "--no-verify", "-m", f"fix: x\n\nClaude-Session: {SESSION}")
    assert _commit(repo, "fix: a clean commit on top").returncode == 0

    pushed = _git(repo, "push", "-q", "origin", "HEAD:refs/heads/feature")

    assert pushed.returncode != 0
    assert "feature" not in _git(repo, "--git-dir", str(hub), "branch").stdout


def test_pre_push_does_not_reject_history_the_remote_already_has(tmp_path):
    """A commit already on the remote cannot be reworded any more; only what
    the push adds is checked. Pushing to the remote's URL instead of its name
    (or to a remote never fetched) has no tracking refs of its own."""
    repo, hub = _repo_with_remote(tmp_path)
    (repo / "file.txt").write_text("old", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "--no-verify", "-m", f"fix: x\n\nsee {SESSION}")
    seeded = _git(repo, "push", "-q", "--no-verify", "origin", "HEAD:refs/heads/main")
    assert seeded.returncode == 0, seeded.stderr
    assert _commit(repo, "fix: an ordinary change").returncode == 0

    by_url = _git(repo, "push", "-q", str(hub), "HEAD:refs/heads/main")

    assert by_url.returncode == 0, by_url.stderr


def test_pre_push_by_url_skips_what_the_destination_has_with_no_tracking_refs(tmp_path):
    """Pushing by URL creates no remote-tracking refs. The destination's own
    tip, which git hands to the hook, marks what is already published there."""
    repo = _repo_with_scripts(tmp_path)
    hub = tmp_path / "hub.git"
    subprocess.run(["git", "init", "-q", "--bare", "--template=", str(hub)], check=True)
    assert _commit(repo, f"fix: x\n\nsee {SESSION}").returncode == 0  # before the hooks
    assert _git(repo, "push", "-q", str(hub), "HEAD:refs/heads/main").returncode == 0
    subprocess.run(["bash", str(repo / "ops" / "scripts" / INSTALLER.name)], check=True)
    assert _git(repo, "for-each-ref", "refs/remotes").stdout == ""
    assert _commit(repo, "fix: an ordinary change").returncode == 0

    pushed = _git(repo, "push", "-q", str(hub), "HEAD:refs/heads/main")

    assert pushed.returncode == 0, pushed.stderr


@pytest.mark.parametrize("setup", ["separate-remote", "pushurl", "set-url"])
def test_pre_push_checks_a_commit_only_a_private_repository_has(tmp_path, setup):
    """Tracking refs record what was fetched under a remote's name, not what
    the push destination has: the commit is on a private repository only, and
    pushing it to the public one is refused.
      separate-remote: it is on another remote's tracking refs;
      pushurl: the remote fetches from the private one, pushes to the public;
      set-url: the remote was re-pointed from the private to the public one."""
    repo, public = _repo_with_remote(tmp_path)  # origin is the public repository
    private = tmp_path / "private.git"
    subprocess.run(["git", "init", "-q", "--bare", "--template=", str(private)], check=True)
    seed_to = "private" if setup == "separate-remote" else "mirror"
    _git(repo, "remote", "add", seed_to, str(private))
    (repo / "file.txt").write_text("second", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "--no-verify", "-m", f"fix: x\n\nClaude-Session: {SESSION}")
    seeded = _git(repo, "push", "-q", "--no-verify", seed_to, "HEAD:refs/heads/main")
    assert seeded.returncode == 0, seeded.stderr
    head = _git(repo, "rev-parse", "HEAD").stdout
    assert _git(repo, "rev-parse", f"refs/remotes/{seed_to}/main").stdout == head
    push_to = {"separate-remote": "origin", "pushurl": "mirror", "set-url": "mirror"}[setup]
    if setup == "pushurl":
        _git(repo, "config", "remote.mirror.pushurl", str(public))
    elif setup == "set-url":
        _git(repo, "remote", "set-url", "mirror", str(public))
    before = _git(repo, "--git-dir", str(public), "for-each-ref").stdout

    pushed = _git(repo, "push", "-q", push_to, "HEAD:refs/heads/main")

    assert pushed.returncode != 0
    assert "pre-push" in pushed.stderr
    assert _git(repo, "--git-dir", str(public), "for-each-ref").stdout == before


@pytest.mark.parametrize("destination", ["origin", "url", "never-fetched"])
def test_pre_push_new_branch_skips_what_the_destination_has(tmp_path, destination):
    """A new branch has no tip on the destination; the refs it lists mark the
    history it already has, whether it is pushed to by name, by URL, or under
    a name never fetched (no tracking refs)."""
    repo, hub = _repo_with_remote(tmp_path)
    (repo / "file.txt").write_text("old", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "--no-verify", "-m", f"fix: x\n\nsee {SESSION}")
    seeded = _git(repo, "push", "-q", "--no-verify", "origin", "HEAD:refs/heads/main")
    assert seeded.returncode == 0, seeded.stderr
    assert _commit(repo, "fix: an ordinary change").returncode == 0
    target = {"origin": "origin", "url": str(hub), "never-fetched": "fresh"}[destination]
    if destination == "never-fetched":
        _git(repo, "remote", "add", "fresh", str(hub))

    pushed = _git(repo, "push", "-q", target, "HEAD:refs/heads/feature")

    assert pushed.returncode == 0, pushed.stderr


def test_pre_push_checks_every_commit_when_the_destination_cannot_be_listed(tmp_path):
    """No evidence of what the destination has: nothing is skipped, not even
    what origin's tracking refs show. Git runs the hook with the push URL as
    its second argument; here that URL leads nowhere."""
    repo, _hub = _repo_with_remote(tmp_path)
    (repo / "file.txt").write_text("old", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "--no-verify", "-m", f"fix: x\n\nsee {SESSION}")
    seeded = _git(repo, "push", "-q", "--no-verify", "origin", "HEAD:refs/heads/main")
    assert seeded.returncode == 0, seeded.stderr
    assert _commit(repo, "fix: an ordinary change").returncode == 0
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    hook = _git(repo, "rev-parse", "--git-path", "hooks/pre-push").stdout.strip()

    result = subprocess.run(
        [str(repo / hook), "origin", str(tmp_path / "missing.git")],
        cwd=repo,
        input=f"refs/heads/feature {head} refs/heads/feature {'0' * 40}\n",
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "could not list" in result.stderr
    assert "fix: x" in result.stderr


def test_pre_push_lists_each_offending_commit_once(tmp_path):
    repo, _hub = _repo_with_remote(tmp_path)
    for n in (1, 2):
        (repo / "file.txt").write_text(str(n), encoding="utf-8")
        _git(repo, "add", "file.txt")
        _git(repo, "commit", "-q", "--no-verify", "-m", f"fix: x{n}\n\nClaude-Session: {SESSION}")
    _git(repo, "branch", "other")

    pushed = _git(repo, "push", "origin", "HEAD:refs/heads/main", "other")

    assert pushed.returncode != 0
    listed = [line for line in pushed.stderr.splitlines() if "fix: x" in line]
    assert sorted(line.split()[-1] for line in listed) == ["x1", "x2"]


def test_pre_push_allows_clean_commits_a_new_branch_and_a_deletion(tmp_path):
    repo, hub = _repo_with_remote(tmp_path)
    assert _commit(repo, "fix: an ordinary change").returncode == 0

    assert _git(repo, "push", "-q", "origin", "HEAD:refs/heads/main").returncode == 0
    assert _git(repo, "push", "-q", "origin", "HEAD:refs/heads/feature").returncode == 0
    deleted = _git(repo, "push", "-q", "origin", ":refs/heads/feature")
    assert deleted.returncode == 0, deleted.stderr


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


def test_installer_changes_nothing_when_a_foreign_pre_push_hook_exists(tmp_path):
    repo = _repo_with_scripts(tmp_path)
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "pre-push").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    result = subprocess.run(
        ["bash", str(repo / "ops" / "scripts" / INSTALLER.name)], capture_output=True, text=True
    )

    assert result.returncode == 1
    assert not (hooks / "commit-msg").exists()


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
    assert os.access(repo / ".git" / "hooks" / "pre-push", os.X_OK)


def test_committed_claude_settings_turn_the_session_url_off():
    """The tracked settings file is what cloud sessions and other machines
    read; a user-level setting does not reach them."""
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))

    assert settings["attribution"]["sessionUrl"] is False
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "check-ignore", "-q", ".claude/settings.json"]
    )
    assert tracked.returncode == 1, ".claude/settings.json is ignored by .gitignore"
