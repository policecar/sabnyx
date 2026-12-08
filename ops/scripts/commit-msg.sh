#!/usr/bin/env bash
# commit-msg hook for the CODE repo: refuse a chat or session URL in a commit
# message. This repository is public (AGENTS.md §9). Claude Code adds a
# `Claude-Session:` trailer unless .claude/settings.json turns it off; this
# hook catches the ones that get through. Install: ops/scripts/install-code-hooks.sh
# (marker for the installer: sabnyx-commit-msg-hook)
set -euo pipefail

# Everything from git's scissors line on is the `commit -v` diff, which git
# discards. Lines starting with '#' are read: git strips them only after an
# editor session, and keeps them with -m or -F.
if hits=$(sed '/^# -\{24\} >8 -\{24\}$/,$d' "$1" |
  grep -inE '^#? *claude-session:|claude\.ai/[^[:space:]]*(session|chat|share)'); then
  {
    echo "commit-msg: the message contains a chat or session URL (AGENTS.md §9):"
    echo "$hits" | sed 's/^/  /'
    echo "Remove it and commit again."
  } >&2
  exit 1
fi
