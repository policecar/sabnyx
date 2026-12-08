#!/usr/bin/env bash
# Keep chat and session URLs out of this public repository (AGENTS.md §9).
# Installed twice by ops/scripts/install-code-hooks.sh; the name it runs under
# picks the job:
#   commit-msg  refuses such a URL in the message being committed;
#   pre-push    refuses to push a commit whose stored message has one.
# Claude Code adds a `Claude-Session:` trailer unless .claude/settings.json
# turns it off; these hooks catch the ones that get through.
# (marker for the installer: sabnyx-commit-msg-hook)
set -euo pipefail

PATTERN='^#? *claude-session:|claude\.ai/[^[:space:]]*(session|chat|share)'

refuse() {
  {
    echo "$1"
    echo "$2" | sed 's/^/  /'
    echo "$3"
  } >&2
  exit 1
}

# pre-push: git passes "<local ref> <local sha> <remote ref> <remote sha>" on
# stdin. The stored message is what gets published, so this is the check that
# holds whatever the commit-msg hook saw (e.g. a `commit -v` message file
# reused with `commit -F`, committed diff and all). Published history cannot be
# reworded, so a commit is skipped when the destination already has it: either
# it is in the destination's current tip for that ref (git passes it; known
# locally after any fetch or earlier push from here), or a tracking ref of the
# remote being pushed to has it. Another remote's tracking refs prove nothing
# about this one: a commit only on a private remote is still checked on its
# way to the public one. Git passes the remote's name as "$1", or the URL for a
# push by URL, which has no tracking refs, so only the tip counts there.
# Tracking refs are looked for where git puts them by default,
# refs/remotes/<name>/; a fetch refspec pointing elsewhere only means more
# gets checked. A git failure stops the push (set -e), rather than letting it
# through.
is_zero() { case "$1" in *[!0]*) return 1 ;; esac; }

if [ "$(basename -- "$0")" = pre-push ]; then
  own_refs=()
  remotes=$(git remote)
  while IFS= read -r name; do
    if [ "$name" = "$1" ]; then
      own_refs=(--remotes="$1") # refs/remotes/$1/*; names hold no glob characters
    fi
  done <<<"$remotes"
  hits=""
  while read -r _local_ref local_sha _remote_ref remote_sha; do
    is_zero "$local_sha" && continue # a deletion pushes no commits
    published=""
    if ! is_zero "$remote_sha" && git cat-file -e "$remote_sha^{commit}" 2>/dev/null; then
      published=$remote_sha
    fi
    hits="$hits$(git log -i -E --grep="$PATTERN" --format='%h %s' "$local_sha" \
      --not ${own_refs[@]+"${own_refs[@]}"} ${published:+"$published"})"$'\n'
  done
  # One line per commit, once, however many refs the push names.
  hits=$(printf '%s' "$hits" | sed '/^$/d' | sort -u)
  if [ -n "$hits" ]; then
    advice="Reword them (git rebase -i, 'reword') and push again."
    if [ ${#own_refs[@]} -gt 0 ]; then
      advice="$advice If '$1' already has them, run 'git fetch $1' first."
    fi
    refuse "pre-push: commits to be pushed carry a chat or session URL (AGENTS.md §9):" \
      "$hits" "$advice"
  fi
  exit 0
fi

# commit-msg. With `commit -v` (or commit.verbose) the file also holds the
# diff, below git's scissors line, and git cuts the message there. The line
# starts with core.commentChar, not always '#'. Without -v the same line is
# ordinary text and git keeps what follows, so it ends the message only when a
# diff comes after it. The hook cannot see git's flags, so a -v message file
# reused with `commit -F` passes here with its diff; the pre-push check above
# catches it. Lines starting with '#' are read: git strips them only after an
# editor session.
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

if hits=$(message "$1" | grep -inE "$PATTERN"); then
  refuse "commit-msg: the message contains a chat or session URL (AGENTS.md §9):" \
    "$hits" "Remove it and commit again."
fi
