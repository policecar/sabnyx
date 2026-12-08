#!/usr/bin/env bash
# commit-msg hook for the CODE repo: refuse a chat or session URL in a commit
# message. This repository is public (AGENTS.md §9). Claude Code adds a
# `Claude-Session:` trailer unless .claude/settings.json turns it off; this
# hook catches the ones that get through. Install: ops/scripts/install-code-hooks.sh
# (marker for the installer: sabnyx-commit-msg-hook)
set -euo pipefail

# With `commit -v` (or commit.verbose) the file also holds the diff, below
# git's scissors line, and git cuts the message there. The line starts with
# core.commentChar, not always '#'. Without -v the same line is ordinary text
# and git keeps what follows, so it ends the message only when a diff comes
# after it. The hook cannot see git's flags: a -v message file reused with
# `commit -F` and no -v is committed whole, diff included, and gets past it.
# Lines starting with '#' are read: git strips them only after an editor
# session.
message() {
  local cut
  cut=$(grep -nE '^.+ -{24} >8 -{24}$' "$1" | head -n 1 | cut -d: -f1)
  # No `grep -q`: it stops reading at the first match, and under pipefail the
  # SIGPIPE that gives `tail` on a long diff would count as "no diff".
  if [ -n "$cut" ] && tail -n +"$((cut + 1))" "$1" | grep '^diff --git ' >/dev/null; then
    sed "$cut,\$d" "$1"
  else
    cat "$1"
  fi
}

if hits=$(message "$1" |
  grep -inE '^#? *claude-session:|claude\.ai/[^[:space:]]*(session|chat|share)'); then
  {
    echo "commit-msg: the message contains a chat or session URL (AGENTS.md §9):"
    echo "$hits" | sed 's/^/  /'
    echo "Remove it and commit again."
  } >&2
  exit 1
fi
