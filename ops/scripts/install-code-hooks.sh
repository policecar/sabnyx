#!/usr/bin/env bash
# Install the code repo's own git hooks: commit-msg and pre-push, both from
# no-session-url.sh. (The vault's pre-commit lint hook is a different one: see
# install-hooks.sh.)
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CODE_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
HOOK_SRC="$SCRIPT_DIR/no-session-url.sh"
HOOKS=(commit-msg pre-push)

# Worktrees share the main checkout's hooks directory, which --git-path names.
# It is relative to the repo when run via -C; make it absolute ourselves
# (--path-format=absolute needs git >= 2.31).
hook_path() {
  local p
  p="$(git -C "$CODE_ROOT" rev-parse --git-path "hooks/$1")"
  case "$p" in /*) echo "$p" ;; *) echo "$CODE_ROOT/$p" ;; esac
}

# Check every destination before writing any, so a refusal changes nothing.
# A copy of our own hook (it carries the marker) is updated; anyone else's stays.
for hook in "${HOOKS[@]}"; do
  dst="$(hook_path "$hook")"
  if [ -e "$dst" ] && ! grep -q 'sabnyx-commit-msg-hook' "$dst"; then
    echo "install-code-hooks: $dst already exists and is not the sabnyx hook; not replacing it" >&2
    exit 1
  fi
done

# A copy, not a link: a link into a worktree dangles once the worktree is
# removed, and git skips a hook it cannot find without saying so.
for hook in "${HOOKS[@]}"; do
  dst="$(hook_path "$hook")"
  mkdir -p "$(dirname -- "$dst")"
  cp "$HOOK_SRC" "$dst"
  chmod +x "$dst"
  echo "installed $hook hook -> $dst"
done
