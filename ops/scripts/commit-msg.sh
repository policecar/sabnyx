#!/usr/bin/env bash
# commit-msg hook for the CODE repo: refuse a chat or session URL in a commit
# message. This repository is public (AGENTS.md §9). Claude Code adds a
# `Claude-Session:` trailer unless .claude/settings.json turns it off; this
# hook catches the ones that get through. Install: ops/scripts/install-code-hooks.sh
set -euo pipefail

# Lines starting with '#' are git's own comments and never reach the commit.
if hits=$(grep -v '^#' "$1" | grep -inE '^claude-session:|claude\.ai/[^[:space:]]*(session|chat)'); then
  {
    echo "commit-msg: the message contains a chat or session URL (AGENTS.md §9):"
    echo "$hits" | sed 's/^/  /'
    echo "Remove it and commit again."
  } >&2
  exit 1
fi
