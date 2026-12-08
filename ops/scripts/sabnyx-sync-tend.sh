#!/usr/bin/env bash
# sabnyx heartbeat: pull the vault, run tend, commit + push any vault changes.
# Invoked every 15 min by the systemd user unit sabnyx-tend.service.
# Commit rule: content change (beyond the ledger) OR the last commit is >24h old.
# Edit here, not on the server — the server runs this file via `git pull`.
set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"

SABNYX_CODE_DIR="${SABNYX_CODE_DIR:-$HOME/sabnyx}"
SABNYX_CODE_DIR="${SABNYX_CODE_DIR/#\~/$HOME}"   # ~ expansion, same as paths.py (systemd EnvironmentFile does none)
# Same variable src/sabnyx/paths.py reads (SABNYX_DATA_DIR); the systemd unit's
# EnvironmentFile=%h/sabnyx/.env supplies it for timer runs. Unlike paths.py this
# script does NOT fall back to the code repo when it is unset: it assumes the
# split layout from docs/deployment.md and fails loudly otherwise (a cron job
# must never `git add -A && commit && push` the code checkout).
SABNYX_DATA_DIR="${SABNYX_DATA_DIR:-$HOME/sabnyx-vault}"
# paths.py applies expanduser(); mirror it so `~/...` in the env file works here too.
SABNYX_DATA_DIR="${SABNYX_DATA_DIR/#\~/$HOME}"
# Export it: when the variable was not already in the environment, the default
# above is only a shell variable, and `sabnyx tend` below would resolve its own
# root (.env, else the code checkout) — a different tree from the one this
# script pulls, locks and commits. A real env var beats .env in paths.py, so
# tend then works on the directory this script syncs.
export SABNYX_DATA_DIR

# Both must be absolute. A relative path names a different place for each
# reader: this script's start directory, the vault after the `cd` below, and
# (for the data dir) the code checkout inside tend.
for var in SABNYX_CODE_DIR SABNYX_DATA_DIR; do
  case "${!var}" in
    /*) ;;
    *) echo "sabnyx-sync-tend: $var must be an absolute path (or ~/...), got: ${!var}" >&2; exit 1 ;;
  esac
done

[ -d "$SABNYX_CODE_DIR" ] || { echo "sabnyx code dir not found: $SABNYX_CODE_DIR" >&2; exit 1; }
[ -d "$SABNYX_DATA_DIR" ] || { echo "sabnyx data dir not found: $SABNYX_DATA_DIR" >&2; exit 1; }

# Refuse a data dir in the code checkout's own repository: the same directory,
# the same one through a symlink, a plain subdirectory without a .git (git
# then acts on the code repo), or a linked worktree of it. Compared by the
# repository's common git dir, which all its worktrees share, and by inode
# (-ef), not by path string; outside a repo, by the directory itself. A vault
# with its own .git nested in the checkout is fine. git prints the common dir
# relative to the -C dir in some cases (`.git`), so anchor it there.
data_repo=$(git -C "$SABNYX_DATA_DIR" rev-parse --git-common-dir 2>/dev/null) || data_repo=.
code_repo=$(git -C "$SABNYX_CODE_DIR" rev-parse --git-common-dir 2>/dev/null) || code_repo=.
case $data_repo in /*) ;; *) data_repo=$SABNYX_DATA_DIR/$data_repo ;; esac
case $code_repo in /*) ;; *) code_repo=$SABNYX_CODE_DIR/$code_repo ;; esac
if [ "$data_repo" -ef "$code_repo" ]; then
  echo "sabnyx-sync-tend: SABNYX_DATA_DIR ($SABNYX_DATA_DIR) is in the code checkout's repository (SABNYX_CODE_DIR=$SABNYX_CODE_DIR); the data dir must be its own git repository, separate from the code checkout — refusing to sync" >&2
  exit 1
fi

# Guard against an overlapping timer tick (or a manual run colliding with the
# timer): exit 0 on contention, not 1 — an overlap is expected, not an error.
LOCK="$SABNYX_DATA_DIR/.sync-tend.lock"
if command -v flock >/dev/null 2>&1; then
  exec 9>"$LOCK"
  flock -n 9 || { echo "sabnyx-sync-tend: another run holds $LOCK; exiting" >&2; exit 0; }
else
  echo "sabnyx-sync-tend: flock(1) not available; running unlocked" >&2
fi

# Try a push; if the hub moved underneath us, rebase once and retry. A second
# failure means a real conflict or outage — surface it loudly so the systemd
# unit fails and is visible, rather than silently dropping the push.
# Abort an in-progress rebase and say whether the clone is actually clean
# afterwards — never report "aborted" on faith.
abort_rebase() {
  git rebase --abort 2>/dev/null || true
  if [ -d .git/rebase-merge ] || [ -d .git/rebase-apply ]; then
    echo "sabnyx-sync-tend: rebase --abort did not clean up; clone is STILL mid-rebase — fix by hand in $SABNYX_DATA_DIR" >&2
    return 1
  fi
}

push_with_retry() {
  if git push origin "$BRANCH"; then
    return 0
  fi
  echo "sabnyx-sync-tend: push rejected; pulling --rebase and retrying once" >&2
  if git pull --rebase origin "$BRANCH" && git push origin "$BRANCH"; then
    return 0
  fi
  # The retry's own rebase can conflict too (another writer's push collided
  # with ours) — never leave that mid-rebase either.
  abort_rebase || true
  echo "sabnyx-sync-tend: push rejected and the rebase-retry failed (conflict or hub unreachable) — inspect $SABNYX_DATA_DIR" >&2
  return 1
}

# Refuse to go on while the index has unmerged entries (an open conflict).
# `git pull --rebase --autostash` exits 0 even when re-applying the autostash
# conflicts, so its exit status alone can't be trusted: the `git add -A` below
# would stage the conflict markers as a "resolution" and publish them. Never
# resolve, reset or drop the stash here — that is the operator's call.
refuse_if_unmerged() {
  local unmerged
  unmerged=$(git ls-files --unmerged) || { echo "sabnyx-sync-tend: git ls-files failed; refusing to sync" >&2; exit 1; }
  [ -z "$unmerged" ] && return 0
  {
    echo "sabnyx-sync-tend: unresolved conflict in $SABNYX_DATA_DIR ($1) — not running tend; nothing staged, committed or pushed. Unmerged:"
    printf '%s\n' "$unmerged" | cut -f2- | sort -u | sed 's/^/  /'
    echo "  Resolve by hand: fix the conflict markers, 'git add' each file, check 'git diff --cached'; then 'git stash list' — an 'autostash' entry still holds your pre-pull local changes: drop it once they are in the tree. The next tick syncs normally."
  } >&2
  exit 1
}

# Every `cd` carries its own `|| exit`: `set -e` ignores a failure on the left
# of `&&`, so `cd "$dir" && cmd` would run the rest of the script elsewhere.
cd "$SABNYX_DATA_DIR" || { echo "sabnyx-sync-tend: cannot enter data dir $SABNYX_DATA_DIR; refusing to sync" >&2; exit 1; }
# Sync whatever branch the clone is on (normally main); refuse a detached HEAD
# rather than silently pushing a ref that is not what was just committed.
BRANCH=$(git symbolic-ref --short -q HEAD) || { echo "sabnyx-sync-tend: $SABNYX_DATA_DIR is on a detached HEAD; refusing to sync" >&2; exit 1; }
# A conflict left by an earlier tick (or a hand edit). Mid-rebase state is left
# to the pull-failure path below, which aborts the rebase as before.
if [ ! -d .git/rebase-merge ] && [ ! -d .git/rebase-apply ]; then
  refuse_if_unmerged "left by an earlier run or a manual merge"
fi
if ! git pull --rebase --autostash origin "$BRANCH"; then
  abort_rebase || true
  echo "sabnyx-sync-tend: pull/rebase failed; rebase aborted (see above if not), local changes kept in stash or index — inspect $SABNYX_DATA_DIR" >&2
  exit 1
fi
refuse_if_unmerged "re-applying uncommitted local changes (autostash) after the pull conflicted"

cd "$SABNYX_CODE_DIR" || { echo "sabnyx-sync-tend: cannot enter code dir $SABNYX_CODE_DIR; not running tend, nothing committed or pushed" >&2; exit 1; }
# 9>&- : don't let tend (or anything it spawns) inherit the lock fd.
uv run sabnyx tend --yes 9>&-
cd "$SABNYX_DATA_DIR" || { echo "sabnyx-sync-tend: cannot enter data dir $SABNYX_DATA_DIR after tend; nothing staged, committed or pushed" >&2; exit 1; }
# ':(exclude)*.tmp' -- fm.write's atomic-write temp files (.<name>.<pid>.tmp)
# are siblings of the file they're replacing, so a crash between os.open and
# os.replace (e.g. SIGKILL) can leave one on disk. Default pathspec magic's
# `*` matches across `/`, so this excludes them at any depth, not just the
# vault root -- verified with a probe (nested vault/intake/.x.md.123.tmp was
# NOT staged).
git add -A -- . ':(exclude).sync-tend.lock' ':(exclude)*.tmp'

# tend.completed is ledgered every run (opsctl's liveness signal) — a
# ledger-only diff isn't "nothing changed", but committing it every 15 min
# is pure churn. Commit only if something else changed too, or the last
# commit is >24h old (bounds hub staleness); else leave it staged for next run.
if git diff --cached --quiet -- . ':(exclude)ops/events.jsonl' ':(exclude).sync-tend.lock'; then
  last_commit_ts=$(git log -1 --format=%ct) || { echo "sabnyx-sync-tend: git log failed; not committing" >&2; exit 1; }
  now_ts=$(date -u +%s)
  if [ $(( now_ts - last_commit_ts )) -le 86400 ]; then
    exit 0
  fi
fi
git diff --cached --quiet && exit 0
git commit -m "tend $(date -u +%FT%TZ)"
push_with_retry || exit 1
