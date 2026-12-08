"""Tests for ops/scripts/sabnyx-sync-tend.sh: the server heartbeat.

Runs the real script as a subprocess against real git repos (a bare "hub"
and a vault clone) with a fake `uv` on PATH that stands in for
`uv run sabnyx tend --yes`. No bash logic is mocked — only the one real
external dependency (the `tend` CLI call) is stubbed, exactly at the
boundary the script itself treats as opaque.

Covers the three outcomes of the commit-gating block (SPEC in the script's
header comment):
  - ledger-only diff, fresh HEAD  -> leave staged, exit 0, no commit/push
  - non-ledger diff               -> commit + push regardless of HEAD age
  - ledger-only diff, stale HEAD  -> commit + push anyway (bounds staleness)

...plus the hardening added on review: honouring SABNYX_DATA_DIR (the same
variable sabnyx.paths reads), a flock(1) lock against overlapping runs, a
push-rejected retry, and never leaving the clone mid-rebase on failure.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from sabnyx.paths import DATA_ROOT, EVENTS_JSONL, ROOT

SCRIPT = ROOT / "ops" / "scripts" / "sabnyx-sync-tend.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("git") is None,
    reason="requires bash and git on PATH",
)

GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@x"]


def _git(*args, cwd: Path, env: dict | None = None) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", *GIT_ID, *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"git {args} failed: {result.stdout}{result.stderr}"
    return result


def _write_fake_uv(shim_dir: Path, flag_file: Path, calls_file: Path) -> None:
    """A fake `uv` that simulates `uv run sabnyx tend --yes`.

    Always appends one ledger line (tend.completed) to the vault's
    ops/events.jsonl; additionally edits vault/atlas/x.md when *flag_file*
    exists, so tests can opt into a "real" (non-ledger) change. Each call
    also appends a line to *calls_file* (outside the vault), so a test can
    prove tend never ran.
    """
    shim_dir.mkdir(parents=True, exist_ok=True)
    uv = shim_dir / "uv"
    uv.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        ': "${SABNYX_DATA_DIR:?}"\n'
        f'echo called >> "{calls_file}"\n'
        'echo \'{"kind":"tend.completed"}\' >> "$SABNYX_DATA_DIR/ops/events.jsonl"\n'
        f'if [ -f "{flag_file}" ]; then\n'
        '  printf "\\nupdated\\n" >> "$SABNYX_DATA_DIR/vault/atlas/x.md"\n'
        "fi\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)


def _write_fake_uv_with_race(shim_dir: Path, hub: Path, *, conflicting: bool) -> None:
    """A fake `uv` that also simulates a competing writer racing the hub.

    Like `_write_fake_uv`, it appends the ledger line and makes a non-ledger
    change (so the commit-gate always trips) -- but it ALSO clones the hub
    into a throwaway directory and pushes a second, independent commit
    straight to it, from inside the `tend` step. That lands the competing
    commit on the hub strictly *after* the script's own initial
    `git pull --rebase --autostash` (already past by the time `tend` runs)
    and *before* the script's own push -- the only way to deterministically
    force `push_with_retry` to see a rejected push without real concurrency.

    When *conflicting* is True, the race commit and the local change rewrite
    the same line of vault/atlas/x.md, so the retry's own
    `git pull --rebase` also fails (push-side conflict). Otherwise the race
    commit touches a different file, so the retry's rebase is clean.
    """
    shim_dir.mkdir(parents=True, exist_ok=True)
    uv = shim_dir / "uv"
    if conflicting:
        local_edit = 'printf "local-change\\n" > "$SABNYX_DATA_DIR/vault/atlas/x.md"\n'
        race_edit = 'printf "race-change\\n" > "$RACE_DIR/vault/atlas/x.md"\n'
    else:
        local_edit = 'printf "local-change\\n" > "$SABNYX_DATA_DIR/vault/atlas/x.md"\n'
        race_edit = 'printf "race\\n" > "$RACE_DIR/race-only.md"\n'
    race_dir = shim_dir.parent / "race-clone"
    uv.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        ': "${SABNYX_DATA_DIR:?}"\n'
        'echo \'{"kind":"tend.completed"}\' >> "$SABNYX_DATA_DIR/ops/events.jsonl"\n'
        + local_edit
        + f'RACE_DIR="{race_dir}"\n'
        'rm -rf "$RACE_DIR"\n'
        f'git -c user.name=t -c user.email=t@x clone -q "{hub}" "$RACE_DIR" >/dev/null 2>&1\n'
        + race_edit
        + 'git -C "$RACE_DIR" -c user.name=t -c user.email=t@x add -A\n'
        'git -C "$RACE_DIR" -c user.name=t -c user.email=t@x commit -q -m "race commit" '
        ">/dev/null\n"
        'git -C "$RACE_DIR" -c user.name=t -c user.email=t@x push -q origin main\n'
        'rm -rf "$RACE_DIR"\n',
        encoding="utf-8",
    )
    uv.chmod(0o755)


def _setup(
    tmp_path: Path,
    *,
    committer_date: str | None = None,
    race: bool | None = None,
) -> dict:
    """Build a bare hub, a vault clone with one commit, a fake code dir, and
    a PATH shim exposing a fake `uv`. Returns the pieces + a ready env dict.

    *race* selects the fake `uv`: None (default) is the plain shim gated by
    `flag_file`; True/False installs `_write_fake_uv_with_race` instead,
    with a conflicting/clean competing commit respectively (see its
    docstring).
    """
    hub = tmp_path / "hub"
    vault = tmp_path / "vault"
    code = tmp_path / "code"
    shim_dir = tmp_path / "bin"
    flag_file = tmp_path / "touch_atlas"
    tend_calls = tmp_path / "tend_calls"
    home = tmp_path / "home"
    code.mkdir()
    home.mkdir()

    subprocess.run(["git", "init", "-q", "-b", "main", "--bare", str(hub)], check=True)
    _git("clone", "-q", str(hub), str(vault), cwd=tmp_path)

    (vault / "ops").mkdir(parents=True)
    (vault / "ops" / "events.jsonl").write_text("", encoding="utf-8")
    (vault / "vault" / "atlas").mkdir(parents=True)
    (vault / "vault" / "atlas" / "x.md").write_text("# x\n", encoding="utf-8")

    commit_env = {**os.environ}
    if committer_date is not None:
        commit_env["GIT_AUTHOR_DATE"] = committer_date
        commit_env["GIT_COMMITTER_DATE"] = committer_date

    _git("add", "-A", cwd=vault)
    _git("commit", "-q", "-m", "initial", cwd=vault, env=commit_env)
    _git("push", "-q", "-u", "origin", "main", cwd=vault)

    if race is None:
        _write_fake_uv(shim_dir, flag_file, tend_calls)
    else:
        _write_fake_uv_with_race(shim_dir, hub, conflicting=race)

    run_env = {
        **os.environ,
        "PATH": f"{shim_dir}:{os.environ['PATH']}",
        "HOME": str(home),
        "SABNYX_CODE_DIR": str(code),
        "SABNYX_DATA_DIR": str(vault),
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@x",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@x",
    }
    return {
        "hub": hub,
        "vault": vault,
        "code": code,
        "flag_file": flag_file,
        "tend_calls": tend_calls,
        "env": run_env,
    }


def _run_script(env: dict, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
    )


def _hub_log(hub: Path) -> str:
    result = subprocess.run(
        ["git", "-C", str(hub), "log", "--oneline", "--all"],
        capture_output=True,
        text=True,
    )
    return result.stdout + result.stderr


def test_ledger_only_change_leaves_staged_without_committing(tmp_path):
    ctx = _setup(tmp_path)
    vault, hub = ctx["vault"], ctx["hub"]
    head_before = _git("rev-parse", "HEAD", cwd=vault).stdout.strip()

    result = _run_script(ctx["env"])

    assert result.returncode == 0, (
        f"stdout={result.stdout!r} stderr={result.stderr!r}\nhub log:\n{_hub_log(hub)}"
    )
    head_after = _git("rev-parse", "HEAD", cwd=vault).stdout.strip()
    assert head_after == head_before, f"HEAD moved; hub log:\n{_hub_log(hub)}"

    status = subprocess.run(
        ["git", "status", "--short"], cwd=vault, capture_output=True, text=True
    ).stdout
    assert "M  ops/events.jsonl" in status, f"unexpected status: {status!r}"

    # nothing was pushed
    hub_head = subprocess.run(
        ["git", "-C", str(hub), "rev-parse", "main"], capture_output=True, text=True
    ).stdout.strip()
    assert hub_head == head_before, f"hub advanced unexpectedly; hub log:\n{_hub_log(hub)}"


def test_non_ledger_change_commits_and_pushes(tmp_path):
    ctx = _setup(tmp_path)
    vault, hub, flag_file = ctx["vault"], ctx["hub"], ctx["flag_file"]
    flag_file.write_text("touch", encoding="utf-8")
    head_before = _git("rev-parse", "HEAD", cwd=vault).stdout.strip()

    result = _run_script(ctx["env"])

    assert result.returncode == 0, (
        f"stdout={result.stdout!r} stderr={result.stderr!r}\nhub log:\n{_hub_log(hub)}"
    )
    head_after = _git("rev-parse", "HEAD", cwd=vault).stdout.strip()
    assert head_after != head_before, f"no new commit; hub log:\n{_hub_log(hub)}"

    message = _git("log", "-1", "--format=%s", cwd=vault).stdout.strip()
    assert message.startswith("tend "), f"unexpected message {message!r}"

    hub_head = subprocess.run(
        ["git", "-C", str(hub), "rev-parse", "main"], capture_output=True, text=True
    ).stdout.strip()
    assert hub_head == head_after, f"hub did not receive the push; hub log:\n{_hub_log(hub)}"


def test_stale_head_commits_ledger_only_change(tmp_path):
    # Backdate the initial commit by 2 days so the >24h staleness bound fires.
    stale_date = "2026-10-19T00:00:00+00:00"
    ctx = _setup(tmp_path, committer_date=stale_date)
    vault, hub = ctx["vault"], ctx["hub"]
    head_before = _git("rev-parse", "HEAD", cwd=vault).stdout.strip()

    result = _run_script(ctx["env"])

    assert result.returncode == 0, (
        f"stdout={result.stdout!r} stderr={result.stderr!r}\nhub log:\n{_hub_log(hub)}"
    )
    head_after = _git("rev-parse", "HEAD", cwd=vault).stdout.strip()
    assert head_after != head_before, f"no new commit despite stale HEAD; hub log:\n{_hub_log(hub)}"

    message = _git("log", "-1", "--format=%s", cwd=vault).stdout.strip()
    assert message.startswith("tend "), f"unexpected message {message!r}"

    hub_head = subprocess.run(
        ["git", "-C", str(hub), "rev-parse", "main"], capture_output=True, text=True
    ).stdout.strip()
    assert hub_head == head_after, f"hub did not receive the push; hub log:\n{_hub_log(hub)}"


def test_ledger_exclude_path_matches_paths_py():
    """The `:(exclude)…` pathspec for the ledger must track sabnyx.paths.

    Computed from EVENTS_JSONL relative to DATA_ROOT rather than hardcoded,
    so if the ledger ever moves (e.g. under a differently-named ops dir)
    this test fails instead of the script silently committing it every run.
    """
    relpath = EVENTS_JSONL.relative_to(DATA_ROOT).as_posix()
    script_text = SCRIPT.read_text(encoding="utf-8")
    assert f":(exclude){relpath}" in script_text, (
        f"script's ledger exclude pathspec must match sabnyx.paths "
        f"(EVENTS_JSONL relative to DATA_ROOT = {relpath!r}); script:\n{script_text}"
    )


@pytest.mark.skipif(
    shutil.which("flock") is None,
    reason="flock(1) not available on this platform (e.g. macOS); exercised on Linux CI",
)
def test_lock_blocks_concurrent_run(tmp_path):
    """Holding the lock file (as a concurrent run would) makes the script
    exit 0 immediately, with no commit -- an overlapping timer tick is not
    an error."""
    import fcntl

    ctx = _setup(tmp_path)
    vault, hub = ctx["vault"], ctx["hub"]
    head_before = _git("rev-parse", "HEAD", cwd=vault).stdout.strip()

    lock_path = vault / ".sync-tend.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        result = _run_script(ctx["env"])

        assert result.returncode == 0, (
            f"stdout={result.stdout!r} stderr={result.stderr!r}\nhub log:\n{_hub_log(hub)}"
        )
        assert "another run holds" in result.stderr, result.stderr

        head_after = _git("rev-parse", "HEAD", cwd=vault).stdout.strip()
        assert head_after == head_before, (
            f"lock holder's run must not commit; hub log:\n{_hub_log(hub)}"
        )
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def test_push_retry_recovers_from_a_concurrent_hub_update(tmp_path):
    """A competing writer lands on the hub (on an unrelated file) strictly
    between the script's own initial pull and its own push -- injected via
    the fake `uv` shim mid-`tend`, since a push landed *before* the script
    starts is already absorbed by the script's existing initial
    `git pull --rebase --autostash` and never reaches the new retry code.
    The retry's rebase is clean; both commits end up on the hub and the
    local clone is left exactly in sync with it.
    """
    ctx = _setup(tmp_path, race=False)
    vault, hub = ctx["vault"], ctx["hub"]
    head_before = _git("rev-parse", "HEAD", cwd=vault).stdout.strip()

    result = _run_script(ctx["env"])

    assert result.returncode == 0, (
        f"stdout={result.stdout!r} stderr={result.stderr!r}\nhub log:\n{_hub_log(hub)}"
    )
    log = _hub_log(hub)
    assert "race commit" in log, f"hub missing the competing commit:\n{log}"
    assert "tend " in log, f"hub missing the tend commit:\n{log}"

    status = subprocess.run(
        ["git", "status", "-sb"], cwd=vault, capture_output=True, text=True
    ).stdout
    assert "[ahead" not in status, f"local clone left ahead of the hub: {status!r}"

    head_after = _git("rev-parse", "HEAD", cwd=vault).stdout.strip()
    assert head_after != head_before
    hub_head = subprocess.run(
        ["git", "-C", str(hub), "rev-parse", "main"], capture_output=True, text=True
    ).stdout.strip()
    assert head_after == hub_head, f"local HEAD != hub HEAD; hub log:\n{log}"


def test_push_retry_gives_up_cleanly_on_a_conflicting_hub_update(tmp_path):
    """When the competing commit (injected the same way, mid-`tend`) touches
    the exact same line the local change does, the retry's own
    `git pull --rebase` also conflicts. The script must exit non-zero
    (so the systemd unit fails visibly) and must NOT leave the clone
    mid-rebase."""
    ctx = _setup(tmp_path, race=True)
    vault, hub = ctx["vault"], ctx["hub"]
    head_before = _git("rev-parse", "HEAD", cwd=vault).stdout.strip()

    result = _run_script(ctx["env"])

    assert result.returncode != 0, (
        f"stdout={result.stdout!r} stderr={result.stderr!r}\nhub log:\n{_hub_log(hub)}"
    )
    assert "push rejected and the rebase-retry failed" in result.stderr, result.stderr

    head_after = _git("rev-parse", "HEAD", cwd=vault).stdout.strip()
    assert head_after != head_before, "the local tend commit should still exist locally"

    status = subprocess.run(
        ["git", "status", "--short"], cwd=vault, capture_output=True, text=True
    ).stdout
    assert "rebase in progress" not in status.lower(), status
    assert not (vault / ".git" / "rebase-merge").exists()
    assert not (vault / ".git" / "rebase-apply").exists()


def test_pull_rebase_conflict_aborts_cleanly(tmp_path):
    """A committed local change that conflicts with a competing hub commit
    makes the script's *initial* `git pull --rebase --autostash` fail. The
    script must abort that rebase and exit non-zero rather than leaving the
    clone wedged mid-rebase for the next run to trip over."""
    ctx = _setup(tmp_path)
    vault, hub = ctx["vault"], ctx["hub"]

    # A committed local change, one commit ahead of the hub.
    (vault / "vault" / "atlas" / "x.md").write_text("local-change\n", encoding="utf-8")
    _git("add", "-A", cwd=vault)
    _git("commit", "-q", "-m", "local edit", cwd=vault)

    # A competing push to the hub that touches the exact same line.
    competitor = tmp_path / "competitor"
    _git("clone", "-q", str(hub), str(competitor), cwd=tmp_path)
    (competitor / "vault" / "atlas" / "x.md").write_text("competing-change\n", encoding="utf-8")
    _git("add", "-A", cwd=competitor)
    _git("commit", "-q", "-m", "competing edit", cwd=competitor)
    _git("push", "-q", "origin", "main", cwd=competitor)

    result = _run_script(ctx["env"])

    assert result.returncode != 0, (
        f"stdout={result.stdout!r} stderr={result.stderr!r}\nhub log:\n{_hub_log(hub)}"
    )
    assert "pull/rebase failed" in result.stderr, result.stderr

    status = subprocess.run(
        ["git", "status", "--short"], cwd=vault, capture_output=True, text=True
    ).stdout
    assert "rebase in progress" not in status.lower(), status
    assert not (vault / ".git" / "rebase-merge").exists()
    assert not (vault / ".git" / "rebase-apply").exists()


ATLAS_X = "---\ntype: concept\nstatus: final\ndescription: a synthetic concept used to exercise the heartbeat sync\n---\n\n{claim}\n"


def _unmerged_paths(vault: Path) -> set[str]:
    """Paths with unmerged index stages -- Git's own record of an open
    conflict, independent of any (localized) warning text."""
    out = _git("ls-files", "--unmerged", cwd=vault).stdout
    return {line.split("\t", 1)[1] for line in out.splitlines()}


def _autostash_conflict(tmp_path: Path) -> dict:
    """Heartbeat clone with an uncommitted edit to the same line a peer has
    already pushed: `git pull --rebase --autostash` fast-forwards, then
    re-applying the autostash conflicts -- and git still exits 0."""
    ctx = _setup(tmp_path)
    vault, hub = ctx["vault"], ctx["hub"]
    x = vault / "vault" / "atlas" / "x.md"
    x.write_text(ATLAS_X.format(claim="base claim"), encoding="utf-8")
    _git("commit", "-q", "-am", "base claim", cwd=vault)
    _git("push", "-q", "origin", "main", cwd=vault)

    peer = tmp_path / "peer"
    _git("clone", "-q", str(hub), str(peer), cwd=tmp_path)
    (peer / "vault" / "atlas" / "x.md").write_text(
        ATLAS_X.format(claim="remote claim"), encoding="utf-8"
    )
    _git("commit", "-q", "-am", "remote claim", cwd=peer)
    _git("push", "-q", "origin", "main", cwd=peer)

    x.write_text(ATLAS_X.format(claim="local uncommitted claim"), encoding="utf-8")
    ctx["peer_head"] = _git("rev-parse", "HEAD", cwd=peer).stdout.strip()
    return ctx


def _assert_conflict_held_not_published(ctx: dict, result: subprocess.CompletedProcess) -> None:
    vault, hub = ctx["vault"], ctx["hub"]
    detail = f"stdout={result.stdout!r} stderr={result.stderr!r}\nhub log:\n{_hub_log(hub)}"
    assert result.returncode != 0, detail
    assert "unresolved conflict" in result.stderr, detail
    assert "rebase aborted" not in result.stderr, detail  # it was never a rebase failure

    # The conflict and the local change are preserved for the operator.
    assert _unmerged_paths(vault) == {"vault/atlas/x.md"}, detail
    assert "autostash" in _git("stash", "list", cwd=vault).stdout, detail
    assert "<<<<<<<" in (vault / "vault" / "atlas" / "x.md").read_text(encoding="utf-8")

    # Nothing ran, nothing was committed, nothing reached the hub.
    assert not ctx["tend_calls"].exists(), "tend ran on top of an unresolved conflict"
    assert _git("rev-parse", "HEAD", cwd=vault).stdout.strip() == ctx["peer_head"], detail
    assert _git("rev-parse", "main", cwd=hub).stdout.strip() == ctx["peer_head"], detail
    hub_x = _git("show", "main:vault/atlas/x.md", cwd=hub).stdout
    assert hub_x == ATLAS_X.format(claim="remote claim"), hub_x


def test_autostash_conflict_is_not_published_as_a_resolution(tmp_path):
    """`git pull --rebase --autostash` exits 0 when re-applying the autostash
    conflicts. Without a guard, `git add -A` staged the conflict markers as
    a resolution and the script pushed them into the hub's atlas and exited
    0 (audit R01). The script must stop before tend, leave the conflict and
    the stash in place, and fail visibly."""
    ctx = _autostash_conflict(tmp_path)

    result = _run_script(ctx["env"])

    _assert_conflict_held_not_published(ctx, result)


def test_unresolved_conflict_still_blocks_the_next_tick(tmp_path):
    """The timer fires again 15 min later with the conflict still open. That
    run must also refuse with the same accurate diagnostic -- not attempt a
    pull and then misreport the failure as an aborted rebase."""
    ctx = _autostash_conflict(tmp_path)
    _run_script(ctx["env"])

    result = _run_script(ctx["env"])

    _assert_conflict_held_not_published(ctx, result)
    assert len(_git("stash", "list", cwd=ctx["vault"]).stdout.splitlines()) == 1


def test_operator_resolution_lets_the_next_tick_sync(tmp_path):
    """The documented recovery works: fix the markers, `git add`, and the
    next tick runs tend and publishes the operator's resolution. The stash
    is still the operator's to drop -- the script never touches it."""
    ctx = _autostash_conflict(tmp_path)
    vault, hub = ctx["vault"], ctx["hub"]
    _run_script(ctx["env"])
    resolved = ATLAS_X.format(claim="remote claim, refined locally")
    (vault / "vault" / "atlas" / "x.md").write_text(resolved, encoding="utf-8")
    _git("add", "vault/atlas/x.md", cwd=vault)

    result = _run_script(ctx["env"])

    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert ctx["tend_calls"].exists()
    assert _git("show", "main:vault/atlas/x.md", cwd=hub).stdout == resolved
    assert "autostash" in _git("stash", "list", cwd=vault).stdout


def test_nonconflicting_autostash_still_syncs(tmp_path):
    """The guard must key on unmerged entries, not on "an autostash happened":
    an uncommitted local edit to a file the hub didn't touch is re-applied
    cleanly, tend runs, and both changes are published."""
    ctx = _setup(tmp_path)
    vault, hub = ctx["vault"], ctx["hub"]
    peer = tmp_path / "peer"
    _git("clone", "-q", str(hub), str(peer), cwd=tmp_path)
    (peer / "vault" / "atlas" / "y.md").write_text("# y\n", encoding="utf-8")
    _git("add", "-A", cwd=peer)
    _git("commit", "-q", "-m", "peer adds y", cwd=peer)
    _git("push", "-q", "origin", "main", cwd=peer)
    (vault / "vault" / "atlas" / "x.md").write_text("# x\n\nlocal edit\n", encoding="utf-8")

    result = _run_script(ctx["env"])

    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert ctx["tend_calls"].exists()
    assert _unmerged_paths(vault) == set()
    assert _git("stash", "list", cwd=vault).stdout == ""
    hub_head = _git("rev-parse", "main", cwd=hub).stdout.strip()
    assert hub_head == _git("rev-parse", "HEAD", cwd=vault).stdout.strip()
    assert _git("show", "main:vault/atlas/x.md", cwd=hub).stdout == "# x\n\nlocal edit\n"
    assert _git("show", "main:vault/atlas/y.md", cwd=hub).stdout == "# y\n"


def test_lock_file_never_staged_by_add(tmp_path):
    """The lock file lives at the vault repo root; `git add -A` must never
    pick it up, even if it happens to exist when the gate runs. It stays an
    untracked on-disk file (`?? .sync-tend.lock`) -- that's fine, it just
    must never be staged or committed."""
    ctx = _setup(tmp_path)
    vault, hub = ctx["vault"], ctx["hub"]
    ctx["flag_file"].write_text("touch", encoding="utf-8")
    (vault / ".sync-tend.lock").write_text("", encoding="utf-8")

    result = _run_script(ctx["env"])

    assert result.returncode == 0, (
        f"stdout={result.stdout!r} stderr={result.stderr!r}\nhub log:\n{_hub_log(hub)}"
    )
    status = subprocess.run(
        ["git", "status", "--short"], cwd=vault, capture_output=True, text=True
    ).stdout
    assert "?? .sync-tend.lock" in status, f"expected it untracked, got: {status!r}"
    assert "A  .sync-tend.lock" not in status, f"lock file was staged: {status!r}"

    tracked = subprocess.run(["git", "ls-files"], cwd=vault, capture_output=True, text=True).stdout
    assert ".sync-tend.lock" not in tracked.splitlines(), "lock file must never be committed"


def test_orphaned_atomic_write_tmp_file_never_staged_by_add():
    """fm.write's atomic rename (os.open -> os.replace) can leave a stray
    `.<name>.<pid>.tmp` sibling if the process is SIGKILLed between the two
    -- the vault repo has no .gitignore, so the heartbeat's `git add -A`
    must exclude `*.tmp` explicitly or the next tend run commits it.

    Asserted directly against the script's own pathspec (not a git add -A
    subprocess): default pathspec magic's `*` matches across `/`, so one
    `':(exclude)*.tmp')` entry must cover a nested path like
    vault/intake/.x.md.123.tmp, not just the vault root. Confirmed with a
    standalone probe (see implementer's report) that this pathspec form
    excludes a nested .tmp from `git add -A`; this test pins the script
    text to that same pathspec so a future edit can't drop it unnoticed.
    """
    script_text = SCRIPT.read_text(encoding="utf-8")
    add_line = next(line for line in script_text.splitlines() if "git add -A -- ." in line)
    assert ":(exclude)*.tmp" in add_line, (
        f"heartbeat's git add must exclude *.tmp (orphaned atomic-write temp "
        f"files), got: {add_line!r}"
    )


def test_orphaned_atomic_write_tmp_file_not_staged_end_to_end(tmp_path):
    """Functional version of the above: run the real script against a vault
    that already has a stray nested .tmp file sitting where fm.write's
    atomic rename would leave one on a crash, and confirm it stays
    untracked after the script's `git add -A` step."""
    ctx = _setup(tmp_path)
    vault, hub = ctx["vault"], ctx["hub"]
    ctx["flag_file"].write_text("touch", encoding="utf-8")

    intake = vault / "vault" / "intake"
    intake.mkdir(parents=True, exist_ok=True)
    stray_tmp = intake / ".x.md.12345.tmp"
    stray_tmp.write_text("---\ntype: concept\n---\n\npartial\n", encoding="utf-8")

    result = _run_script(ctx["env"])

    assert result.returncode == 0, (
        f"stdout={result.stdout!r} stderr={result.stderr!r}\nhub log:\n{_hub_log(hub)}"
    )
    status = subprocess.run(
        ["git", "status", "--short", "--untracked-files=all"],
        cwd=vault,
        capture_output=True,
        text=True,
    ).stdout
    assert "?? vault/intake/.x.md.12345.tmp" in status, f"expected untracked, got: {status!r}"
    staged_lines = [line for line in status.splitlines() if not line.startswith("??")]
    assert not any(".x.md.12345.tmp" in line for line in staged_lines), (
        f"stray .tmp was staged: {status!r}"
    )

    tracked = subprocess.run(["git", "ls-files"], cwd=vault, capture_output=True, text=True).stdout
    assert ".x.md.12345.tmp" not in tracked, "stray .tmp must never be committed"


def test_script_is_executable_and_strict():
    assert SCRIPT.is_file()
    assert os.access(SCRIPT, os.X_OK), "script must be chmod +x (0755)"

    lines = SCRIPT.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "#!/usr/bin/env bash"

    # The first non-comment, non-blank line must be `set -euo pipefail` --
    # guards against someone editing in comments/logic ahead of strict mode.
    first_code_line = next(
        line for line in lines[1:] if line.strip() and not line.strip().startswith("#")
    )
    assert first_code_line == "set -euo pipefail"


def test_tilde_in_data_dir_is_expanded_like_paths_py(tmp_path):
    """`SABNYX_DATA_DIR=~/...` works for the Python CLI (paths.py expanduser);
    the script must accept the same spelling — review #22 round 2, finding 2."""
    ctx = _setup(tmp_path)
    vault, hub, flag_file = ctx["vault"], ctx["hub"], ctx["flag_file"]
    flag_file.write_text("touch", encoding="utf-8")
    env = {**ctx["env"], "HOME": str(tmp_path), "SABNYX_DATA_DIR": "~/vault"}

    result = _run_script(env)

    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "data dir not found" not in result.stderr
    head = _git("rev-parse", "HEAD", cwd=vault).stdout.strip()
    hub_head = _git("rev-parse", "main", cwd=hub).stdout.strip()
    assert hub_head == head, f"hub did not receive the push; hub log:\n{_hub_log(hub)}"


def test_default_data_dir_is_passed_on_to_tend(tmp_path):
    """With SABNYX_DATA_DIR unset the script falls back to ~/sabnyx-vault, and
    tend must be told the same directory. The default was assigned but not
    exported, so tend resolved its own root (.env, else the code checkout):
    the script synced one tree while tend wrote, uncommitted, into another.
    The fake `uv` fails on an unset SABNYX_DATA_DIR, as tend's own fallback
    would silently not."""
    ctx = _setup(tmp_path)
    vault, flag_file, tend_calls = ctx["vault"], ctx["flag_file"], ctx["tend_calls"]
    flag_file.write_text("touch", encoding="utf-8")
    (tmp_path / "sabnyx-vault").symlink_to(vault, target_is_directory=True)
    env = {**ctx["env"], "HOME": str(tmp_path)}
    del env["SABNYX_DATA_DIR"]

    result = _run_script(env)

    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert tend_calls.read_text(encoding="utf-8").count("called") == 1
    assert "updated" in (vault / "vault" / "atlas" / "x.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("var", ["SABNYX_DATA_DIR", "SABNYX_CODE_DIR"])
def test_relative_directory_is_refused(tmp_path, var):
    """A relative directory names different places for the script (its start
    directory, and after its own `cd`s the vault) and for tend (the code
    checkout), so the script refuses it before touching anything. Started
    where the relative path does exist, so only the new check can stop it."""
    ctx = _setup(tmp_path)
    vault, flag_file, tend_calls = ctx["vault"], ctx["flag_file"], ctx["tend_calls"]
    flag_file.write_text("touch", encoding="utf-8")
    head_before = _git("rev-parse", "HEAD", cwd=vault).stdout.strip()
    absolute = Path(ctx["env"][var])
    env = {**ctx["env"], var: absolute.name}

    result = _run_script(env, cwd=absolute.parent)

    assert result.returncode == 1, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert f"{var} must be an absolute path" in result.stderr
    assert not tend_calls.exists() or "called" not in tend_calls.read_text(encoding="utf-8")
    assert _git("rev-parse", "HEAD", cwd=vault).stdout.strip() == head_before


SAME_REPO_REFUSAL = "must be its own git repository, separate from the code checkout"


def _code_checkout_with_hub(ctx: dict, tmp_path: Path) -> Path:
    """Turn the fake code dir into a real clone of its own bare hub, laid out
    like the single-repo (non-split) mode, with a `data/` subdirectory shaped
    the same way. Without the guard the script can pull, commit and push it.
    Returns the code hub."""
    code, code_hub = ctx["code"], tmp_path / "code-hub"
    subprocess.run(["git", "init", "-q", "-b", "main", "--bare", str(code_hub)], check=True)
    _git("clone", "-q", str(code_hub), str(code), cwd=tmp_path)
    for base in (code, code / "data"):
        (base / "ops").mkdir(parents=True)
        (base / "ops" / "events.jsonl").write_text("", encoding="utf-8")
        (base / "vault" / "atlas").mkdir(parents=True)
        (base / "vault" / "atlas" / "x.md").write_text("# x\n", encoding="utf-8")
    (code / "src").mkdir()
    (code / "src" / "app.py").write_text("", encoding="utf-8")
    (code / ".gitignore").write_text("/nested-vault/\n", encoding="utf-8")
    _git("add", "-A", cwd=code)
    _git("commit", "-q", "-m", "code", cwd=code)
    _git("push", "-q", "-u", "origin", "main", cwd=code)
    ctx["flag_file"].write_text("touch", encoding="utf-8")  # a real change to commit
    return code_hub


def _assert_code_checkout_untouched(
    ctx: dict, code_hub: Path, result: subprocess.CompletedProcess, data_dir: str, code_dir: str
) -> None:
    code = ctx["code"]
    detail = f"stdout={result.stdout!r} stderr={result.stderr!r}\ncode hub:\n{_hub_log(code_hub)}"
    assert result.returncode == 1, detail
    assert SAME_REPO_REFUSAL in result.stderr, detail
    assert data_dir in result.stderr, detail
    assert code_dir in result.stderr, detail
    assert not ctx["tend_calls"].exists(), "tend ran against the code checkout"
    # No local commit (HEAD still equals the hub) and nothing pushed (one commit).
    code_head = _git("rev-parse", "HEAD", cwd=code).stdout.strip()
    assert _git("rev-parse", "main", cwd=code_hub).stdout.strip() == code_head, detail
    assert len(_git("log", "--oneline", "main", cwd=code_hub).stdout.splitlines()) == 1, detail
    assert _git("status", "--porcelain", cwd=code).stdout == "", "the code checkout was modified"
    assert not list(code.rglob(".sync-tend.lock")), "a lock file was created in the code checkout"


def test_data_dir_equal_to_code_dir_is_refused(tmp_path):
    """With both variables naming one checkout (the single-repo layout paths.py
    falls back to), the timer would `git add -A`, commit and push the code
    repository every 15 minutes -- the thing the split layout exists to
    prevent. The script must refuse before it locks, pulls, runs tend or
    stages anything."""
    ctx = _setup(tmp_path)
    code_hub = _code_checkout_with_hub(ctx, tmp_path)
    code = str(ctx["code"])
    env = {**ctx["env"], "SABNYX_DATA_DIR": code}

    result = _run_script(env)

    _assert_code_checkout_untouched(ctx, code_hub, result, code, code)


@pytest.mark.parametrize("linked", ["SABNYX_DATA_DIR", "SABNYX_CODE_DIR"])
def test_data_dir_equal_to_code_dir_through_a_symlink_is_refused(tmp_path, linked):
    """Two different strings can name one directory. A comparison of path
    strings would let a symlinked spelling through, and the timer would then
    commit and push the code checkout just the same; the check must compare
    the directories themselves."""
    ctx = _setup(tmp_path)
    code_hub = _code_checkout_with_hub(ctx, tmp_path)
    link = tmp_path / "link"
    link.symlink_to(ctx["code"], target_is_directory=True)
    env = {**ctx["env"], "SABNYX_DATA_DIR": str(ctx["code"]), "SABNYX_CODE_DIR": str(ctx["code"])}
    env[linked] = str(link)

    result = _run_script(env)

    _assert_code_checkout_untouched(
        ctx, code_hub, result, env["SABNYX_DATA_DIR"], env["SABNYX_CODE_DIR"]
    )


@pytest.mark.parametrize("code_subdir", ["", "src"], ids=["code-root", "code-subdir"])
def test_data_dir_inside_the_code_repo_without_its_own_repo_is_refused(tmp_path, code_subdir):
    """A data dir that is a plain subdirectory of the code checkout has no
    repository of its own: every git command the script runs there acts on
    the enclosing code repository, so the timer would commit and push the
    code repo. Refused whichever directory of that checkout the code dir
    names (its root, or a subdirectory)."""
    ctx = _setup(tmp_path)
    code_hub = _code_checkout_with_hub(ctx, tmp_path)
    data_dir = str(ctx["code"] / "data")
    code_dir = str(ctx["code"] / code_subdir) if code_subdir else str(ctx["code"])
    env = {**ctx["env"], "SABNYX_DATA_DIR": data_dir, "SABNYX_CODE_DIR": code_dir}

    result = _run_script(env)

    _assert_code_checkout_untouched(ctx, code_hub, result, data_dir, code_dir)


def _linked_code_worktree(ctx: dict, tmp_path: Path, branch: str) -> Path:
    """Add a linked worktree of the code checkout on a new *branch*, pushed to
    the code hub with an upstream, so that without the guard the script can
    pull, commit and push it like any clone."""
    worktree = tmp_path / f"code-{branch}"
    _git("worktree", "add", "-q", "-b", branch, str(worktree), cwd=ctx["code"])
    _git("push", "-q", "-u", "origin", branch, cwd=worktree)
    return worktree


def _all_refs(repo: Path) -> str:
    return _git("for-each-ref", "--format=%(refname) %(objectname)", cwd=repo).stdout


@pytest.mark.parametrize(
    ("data_branch", "code_branch"),
    [("data", None), (None, "code"), ("data", "code")],
    ids=["data-linked", "code-linked", "both-linked"],
)
def test_data_dir_in_a_worktree_of_the_code_repo_is_refused(tmp_path, data_branch, code_branch):
    """Linked worktrees of one repository have different toplevels but share
    its object store, refs and remotes: a data dir that is a worktree of the
    code repository (or a code dir that is one, or both being two worktrees
    of it) is the code repository all the same, and the timer would commit
    and push a branch of the code repo. Worktrees are this project's own
    convention, so the layout is realistic. Refused before the lock, pull,
    tend or any staging; no branch moves, locally or on the code hub."""
    ctx = _setup(tmp_path)
    code_hub = _code_checkout_with_hub(ctx, tmp_path)
    primary = ctx["code"]
    data = _linked_code_worktree(ctx, tmp_path, data_branch) if data_branch else primary
    code = _linked_code_worktree(ctx, tmp_path, code_branch) if code_branch else primary
    refs_before, hub_refs_before = _all_refs(primary), _all_refs(code_hub)
    env = {**ctx["env"], "SABNYX_DATA_DIR": str(data), "SABNYX_CODE_DIR": str(code)}

    result = _run_script(env)

    _assert_code_checkout_untouched(ctx, code_hub, result, str(data), str(code))
    detail = f"stderr={result.stderr!r}\ncode hub:\n{_hub_log(code_hub)}"
    assert _all_refs(primary) == refs_before, detail
    assert _all_refs(code_hub) == hub_refs_before, detail
    for checkout in {primary, data, code}:
        assert _git("status", "--porcelain", cwd=checkout).stdout == "", checkout
    assert not list(tmp_path.rglob(".sync-tend.lock")), "a lock file was created"


def test_data_dir_as_its_own_repo_nested_in_the_code_checkout_still_syncs(tmp_path):
    """A vault clone kept inside the code checkout (gitignored there, with its
    own .git) is a separate repository, so the refusal above must not catch
    it: the timer commits and pushes the vault, and the code repo is left
    alone."""
    ctx = _setup(tmp_path)
    code_hub = _code_checkout_with_hub(ctx, tmp_path)
    hub, code = ctx["hub"], ctx["code"]
    nested = code / "nested-vault"
    _git("clone", "-q", str(hub), str(nested), cwd=tmp_path)
    env = {**ctx["env"], "SABNYX_DATA_DIR": str(nested)}

    result = _run_script(env)

    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    head = _git("rev-parse", "HEAD", cwd=nested).stdout.strip()
    assert _git("rev-parse", "main", cwd=hub).stdout.strip() == head
    assert _git("log", "-1", "--format=%s", cwd=hub).stdout.startswith("tend ")
    assert len(_git("log", "--oneline", "main", cwd=code_hub).stdout.splitlines()) == 1
    assert _git("status", "--porcelain", cwd=code).stdout == ""


def test_syncs_the_checked_out_branch_not_a_hardcoded_main(tmp_path):
    """A clone on a branch other than `main` must pull from and push to *that*
    branch; previously `push origin main` could exit 0 while the new commit
    never reached the hub — review #22 round 2, finding 1."""
    ctx = _setup(tmp_path)
    vault, hub, flag_file = ctx["vault"], ctx["hub"], ctx["flag_file"]
    _git("checkout", "-q", "-b", "work", cwd=vault)
    _git("push", "-q", "-u", "origin", "work", cwd=vault)
    flag_file.write_text("touch", encoding="utf-8")
    main_before = _git("rev-parse", "main", cwd=hub).stdout.strip()

    result = _run_script(ctx["env"])

    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    head = _git("rev-parse", "HEAD", cwd=vault).stdout.strip()
    assert _git("rev-parse", "work", cwd=hub).stdout.strip() == head, (
        f"hub 'work' did not receive the commit; hub log:\n{_hub_log(hub)}"
    )
    assert _git("rev-parse", "main", cwd=hub).stdout.strip() == main_before, (
        f"hub 'main' moved although the clone was on 'work'; hub log:\n{_hub_log(hub)}"
    )
    status = _git("status", "-sb", cwd=vault).stdout.splitlines()[0]
    assert "[ahead" not in status, status


def test_detached_head_is_refused(tmp_path):
    ctx = _setup(tmp_path)
    vault, hub = ctx["vault"], ctx["hub"]
    _git("checkout", "-q", "--detach", cwd=vault)
    hub_before = _hub_log(hub)

    result = _run_script(ctx["env"])

    assert result.returncode == 1, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "detached HEAD" in result.stderr
    assert _hub_log(hub) == hub_before


def test_tilde_in_code_dir_is_expanded_too(tmp_path):
    """Same as the data-dir case, for the sibling variable — review #22 round 3."""
    ctx = _setup(tmp_path)
    (tmp_path / "home-code").mkdir()
    env = {**ctx["env"], "HOME": str(tmp_path), "SABNYX_CODE_DIR": "~/home-code"}

    result = _run_script(env)

    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "code dir not found" not in result.stderr


_unenterable_dir_needs_non_root = pytest.mark.skipif(
    os.geteuid() == 0, reason="chmod 000 does not stop root from entering a directory"
)


@_unenterable_dir_needs_non_root
def test_unenterable_code_dir_stops_before_tend(tmp_path):
    """The code dir exists (so the `-d` check passes) but cannot be entered
    when tend is due. `cd ... && uv run sabnyx tend` let `set -e` ignore the
    failed `cd`: tend was skipped, the script went on to commit and push
    whatever was in the vault, and exited 0 -- a heartbeat reporting success
    without ever running tend. It must stop, say why, and publish nothing."""
    ctx = _setup(tmp_path)
    vault, hub, code = ctx["vault"], ctx["hub"], ctx["code"]
    hub_before = _git("rev-parse", "main", cwd=hub).stdout.strip()
    # An uncommitted vault edit: what a run that skipped tend would publish.
    (vault / "vault" / "atlas" / "x.md").write_text("# x\n\nlocal edit\n", encoding="utf-8")
    code.chmod(0o000)
    try:
        result = _run_script(ctx["env"])
    finally:
        code.chmod(0o755)

    detail = f"stdout={result.stdout!r} stderr={result.stderr!r}\nhub log:\n{_hub_log(hub)}"
    assert result.returncode == 1, detail
    assert f"sabnyx-sync-tend: cannot enter code dir {code}" in result.stderr, detail
    assert not ctx["tend_calls"].exists(), detail
    assert _git("rev-parse", "main", cwd=hub).stdout.strip() == hub_before, detail


def _write_fake_uv_that_locks_out_the_vault(shim_dir: Path) -> None:
    """A fake `uv` whose tend step leaves the data dir unenterable, so the
    script's `cd` back into the vault after tend fails."""
    uv = shim_dir / "uv"
    uv.write_text(
        '#!/usr/bin/env bash\nset -euo pipefail\nchmod 000 "${SABNYX_DATA_DIR:?}"\n',
        encoding="utf-8",
    )
    uv.chmod(0o755)


@_unenterable_dir_needs_non_root
def test_unenterable_data_dir_after_tend_never_commits_the_code_repo(tmp_path):
    """After tend the script `cd`s back into the vault to stage, commit and
    push. With `cd ... && git add`, a failed `cd` left the script in the
    code checkout, and the following `git commit` and `git push` ran there:
    staged work in the code repository was committed and pushed by a cron
    job -- what the script's header says must never happen. It must stop
    before any git command runs outside the vault."""
    ctx = _setup(tmp_path)
    vault, code = ctx["vault"], ctx["code"]
    code_hub = tmp_path / "code-hub"
    subprocess.run(["git", "init", "-q", "-b", "main", "--bare", str(code_hub)], check=True)
    _git("init", "-q", "-b", "main", cwd=code)
    (code / "README.md").write_text("code\n", encoding="utf-8")
    _git("add", "-A", cwd=code)
    _git("commit", "-q", "-m", "code initial", cwd=code)
    _git("remote", "add", "origin", str(code_hub), cwd=code)
    _git("push", "-q", "-u", "origin", "main", cwd=code)
    (code / "README.md").write_text("code\n\nwork in progress\n", encoding="utf-8")
    _git("add", "README.md", cwd=code)
    code_head = _git("rev-parse", "HEAD", cwd=code).stdout.strip()
    _write_fake_uv_that_locks_out_the_vault(tmp_path / "bin")
    try:
        result = _run_script(ctx["env"])
    finally:
        vault.chmod(0o755)

    detail = f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert result.returncode == 1, detail
    assert f"sabnyx-sync-tend: cannot enter data dir {vault}" in result.stderr, detail
    assert _git("rev-parse", "HEAD", cwd=code).stdout.strip() == code_head, (
        f"a commit landed in the code repo: {detail}"
    )
    assert _git("rev-parse", "main", cwd=code_hub).stdout.strip() == code_head, detail
    assert "M  README.md" in _git("status", "--short", cwd=code).stdout, detail
