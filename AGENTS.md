# AGENTS — operator instructions

Any agent (human or LLM) operating on this vault reads this file
first, then SPEC.md, then ROUTING.md. In that order.

This file is stable. Change it deliberately.

## 0. The prime directive

  The vault is the substrate. The ledger is the substrate's shadow.
  Everything else is a projection. Protect the substrate.

## 1. Before you write anything

  (a) Read SPEC.md once per session.
  (b) Read ROUTING.md once per session.
  (c) Know which workspace you are allowed to write to (below).
  (d) Know the ledger kind you will emit for this mutation.

## 2. Workspaces and write permissions

    Role             May write to                              May read
    -------------------------------------------------------------------
    operator (you)   anywhere                                   anywhere
    intake-agent     vault/intake/, vault/sources/,
                     ops/events.jsonl, ops/knowledge-log.md     everything
    telegram-agent   (same as intake-agent; trusted senders only,
                     auto-applies to intake/ — see ADR 0007)        everything
    r1-agent         (same as intake-agent; bearer-key allowlist,
                     routes are fixed per path — see serve-http)    everything
    triage-agent     vault/_review/, vault/intake/ (frontmatter only),
                     ops/events.jsonl                           everything
    promote-agent    vault/atlas/, vault/intake/ (delete source),
                     ops/events.jsonl, ops/knowledge-log.md     everything
    reweave-agent    vault/atlas/ (marker blocks only),
                     vault/intake/.observations/,
                     ops/events.jsonl                           everything
    health-agent     vault/_review/, vault/intake/.observations/,
                     ops/events.jsonl                           everything

Stage 0 runs everything under `operator`. Role separation is enforced
by convention and audited by the ledger. Stage 3 introduces hard
sandboxing (see ADR 0004).

## 3. Every mutation emits one ledger event

Append to `ops/events.jsonl`. Use `src/sabnyx/ledger.py` helpers:

    from sabnyx.ledger import append_event
    append_event(
        plane="event",
        kind="intake.created",
        actor="sabnyx-cli",
        subject="vault/intake/my-slug.md",
        payload={"type": "thought", "description": "..."},
    )

The helper computes `content_hash` and writes the canonical line.
Never edit events.jsonl by hand.

## 4. Observations are cheap; write them

If during normal work you notice any of:

  - an entity referenced but lacking an atlas file
  - two atlas files making conflicting claims
  - two concepts that should link and don't
  - the routing tree giving you the wrong answer
  - a file that is in the wrong tier

...drop an observation file in `vault/intake/.observations/` with
the appropriate `category`. Cost: ~30 seconds. Value over time:
enormous.

Close an observation with `sabnyx observations resolve FILE --reason …`
or `archive FILE --kind wontfix|duplicate|obsolete --reason …`. Never
hand-edit `status`: lint rejects a status without its resolution
fields, and the transition is ledgered.

## 5. Reweave after every promote

`promote` emits a `reweave.proposed` event carrying a prompt. The
reweave queue is replayed from the ledger, and `atlas.promoted` queues
a page on its own, so a promotion interrupted before its intent was
written is still reweaved. `reweave.completed` or `atlas.removed`
takes the page out. The reweave agent (or the operator in stage 0)
runs the backward pass:

  1. Identify entities the new file mentions or embodies
  2. Search the vault for files that should link to it and don't
  3. Search for contradicting claims in existing atlas files
  4. Propose additions to marker blocks only; never rewrite prose

Contradiction findings become observation files with
`category: contradiction`. Link findings become marker-block
additions. Everything else is ignored.

## 6. Tone and voice (when the agent writes prose)

This is a personal vault. Files are for the operator to find and
re-read, not to publish. Voice is:

  - terse but not curt
  - specific over abstract
  - the description field is dense; the body can breathe
  - avoid marketing language, avoid "journey", avoid "ecosystem"

Stage 3 public surface will have a separate voice document.

## 7. Failure modes

  - Writing to atlas/ without going through promote
  - Dropping frontmatter to "fix" a lint failure
  - Editing the ledger
  - Creating a new atlas file when updating an existing one would do
  - Ignoring contradictions instead of logging them
  - Putting dates in filenames (slugs are atemporal)
  - Meeting notes or session scratch in atlas/
  - Instance specifics in tracked files (see 9)
  - Hand-editing an observation's `status` instead of resolve/archive

If you catch yourself doing any of these, STOP, write an observation
with `category: friction`, and hand the task back to the operator.

## 9. The code repo is public

This repository is published. Nothing that identifies the operator's
instance goes into a tracked file — not in docs, code, tests, fixtures,
or commit messages:

  - domain / hostnames: write `sabnyx.example.net`, never the real one
  - no server IPs, usernames, home paths, OS or package versions
  - no Telegram IDs, bot tokens, bearer keys, chat or session URLs

Instance specifics live only in gitignored places: `.env`, the vault,
`.solutions/`, `docs/spec/jibot.md`. Never un-ignore them to "fix" a
reference; point at the gitignored file instead.

Session URLs in commit messages are guarded three times.
`.claude/settings.json` (tracked) tells Claude Code not to add its
`Claude-Session:` trailer or the session link in PR descriptions. A
commit-msg hook refuses a message that carries one anyway, and a pre-push
hook refuses to push a commit whose stored message has one. Install both
once per clone:

    bash ops/scripts/install-code-hooks.sh

## 8. Session startup checklist

At the top of any session that will mutate the vault:

    git status                                # clean tree — the vault (DATA)
                                              # repo if split, else this one
    uv run sabnyx lint                        # gates 1, 2, 4
    uv run sabnyx health --quick              # known state
    # read SPEC.md, ROUTING.md if not fresh

At the end:

    git diff --stat                           # again: the repo the vault lives in
    uv run sabnyx lint
    git commit                                # pre-commit hook lints staged files
