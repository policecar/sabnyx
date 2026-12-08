#!/usr/bin/env bash
# Install the commit-msg hook into this CODE repo's git hooks. (The vault's
# pre-commit lint hook is a different one: see install-hooks.sh.)
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CODE_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
HOOK_SRC="$SCRIPT_DIR/commit-msg.sh"

# Worktrees share the main checkout's hooks directory, which --git-path names.
# It is relative to the repo when run via -C; make it absolute ourselves
# (--path-format=absolute needs git >= 2.31).
HOOK_DST="$(git -C "$CODE_ROOT" rev-parse --git-path hooks/commit-msg)"
case "$HOOK_DST" in /*) ;; *) HOOK_DST="$CODE_ROOT/$HOOK_DST" ;; esac

# A copy, not a link: a link into a worktree dangles once the worktree is
# removed, and git skips a hook it cannot find without saying so. An older
# copy of our own hook (it carries the marker) is updated; anyone else's stays.
if [ -e "$HOOK_DST" ] && ! grep -q 'sabnyx-commit-msg-hook' "$HOOK_DST"; then
  echo "install-code-hooks: $HOOK_DST already exists and is not the sabnyx hook; not replacing it" >&2
  exit 1
fi
mkdir -p "$(dirname -- "$HOOK_DST")"
cp "$HOOK_SRC" "$HOOK_DST"
chmod +x "$HOOK_DST"
echo "installed commit-msg hook -> $HOOK_DST"
