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
# reworded, so a commit is skipped when the destination already has it.
#
# Only the destination can say what it has. Git passes the URL being pushed to
# as "$2" (a remote's pushurl, if set), and the hook asks it with ls-remote.
# Remote-tracking refs are not evidence: they record what was fetched under a
# remote's name, possibly from another repository (a separate pushurl, or one
# changed with `git remote set-url`), so a commit seen only on a private
# repository would pass on its way to a public one. Each ref's current tip on
# the destination, which git passes on stdin, counts too. If the destination
# cannot be listed, every commit the push sends that its tips don't reach is
# checked. A git failure stops the push (set -e), rather than letting it
# through.
is_zero() { case "$1" in *[!0]*) return 1 ;; esac; }

if [ "$(basename -- "$0")" = pre-push ]; then
  # "^<commit>" lines for `git log --stdin`: what the destination's refs point
  # at and this repository also has. Asked before stdin is read, and kept off
  # it: ssh would read the ref list git sends the hook.
  published=""
  if advertised=$(git ls-remote -- "$2" </dev/null); then
    if [ -n "$advertised" ]; then
      published=$(printf '%s\n' "$advertised" | awk -F'\t' '{ print $1 "^{commit}" }' |
        git cat-file --batch-check='%(objectname)' 2>/dev/null |
        awk 'NF == 1 { print "^" $1 }') # unknown here: "<name> missing"
    fi
  else
    echo "pre-push: could not list the destination's refs; checking every commit pushed" >&2
  fi
  hits=""
  while read -r _local_ref local_sha _remote_ref remote_sha; do
    is_zero "$local_sha" && continue # a deletion pushes no commits
    tip=""
    if ! is_zero "$remote_sha" && git cat-file -e "$remote_sha^{commit}" 2>/dev/null; then
      tip="^$remote_sha"
    fi
    # A blank line ends `git log --stdin` input, so none may come before a
    # "^" line.
    hits="$hits$(printf '%s\n' "$local_sha" "$tip" "$published" | sed '/^$/d' |
      git log --stdin -i -E --grep="$PATTERN" --format='%h %s')"$'\n'
  done
  # One line per commit, once, however many refs the push names.
  hits=$(printf '%s' "$hits" | sed '/^$/d' | sort -u)
  if [ -n "$hits" ]; then
    refuse "pre-push: commits to be pushed carry a chat or session URL (AGENTS.md §9):" \
      "$hits" "Reword them (git rebase -i, 'reword') and push again."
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
