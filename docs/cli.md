# The `sincelast` command line

Zero dependencies, stdlib `argparse`. Every read command takes `--json`, and every command
takes `--demo`, which renders a bundled synthetic snapshot instead of your machine's state so
the tool can be seen working before it is installed.

```
sincelast --demo diff
```

## Commands

| Command | Answers |
|---|---|
| `check [--action edit\|commit\|merge\|deploy\|migrate\|delete]` | Is it safe for this agent to act now? |
| `diff` | What changed that matters to me since I last acted. **The flagship view.** |
| `status` | Which agents, read dependencies and write intents exist in this repository |
| `doctor` | Are the hooks actually firing? |
| `install` | What to add to your settings. Prints; never writes |
| `decisions [list \| add TEXT --scope GLOB]` | The decision ledger |
| `lease [list \| acquire NAME [--ttl S] [--agent KEY] \| release NAME]` | Time-bounded exclusive claims |
| `events [--since SEQ]` | The append-only log |
| `export --format rollcall` | `rollcall`'s own `ActivityEvent` shape |
| `reset` | Delete the local store, after confirming |
| `hook` | Internal. Reads a hook payload on stdin |

Global flags work before *or* after the subcommand: `--json`, `--demo`, `--no-color`,
`-C/--repo PATH`. `check` and `diff` also take `--agent KEY` and `--limit N`; `check`
additionally takes `--task TEXT`.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Coherent, or nothing to compare |
| `1` | Usage error, or a write that did not land |
| `2` | Invalidations or conflicts need attention |
| `3` | Could not verify -- the check ran degraded |

`check` and `diff` exit non-zero on any finding *or* any degradation, so they work in a
pre-commit hook:

```bash
sincelast check --action commit || exit 1
```

The exit code carries **confidence**, not just findings. `2` means "I looked and found
something"; `3` means "I could not look" -- hooks that never fired, a store that would not
open, git unreadable. Returning `0` for the second would let a `sincelast check` pass
silently on a machine where the tool was never running, which is the specific reason someone
would put it in a hook, defeated. Collapsing the two into `2` would make "needs attention"
untrustworthy in the other direction.

Findings outrank degradation: a check that is both partly blind *and* has something concrete
to report exits `2`. `CoherenceCheck.coherent` stays a true statement about findings alone,
so `--json` consumers can tell the two apart via `degraded`.

`argparse` uses `2` for a usage error; this project reserves `2`, so that is translated to
`1`. `doctor` exits `2` when it cannot prove the hooks fire.

## Reading the output

```
WHAT CHANGED SINCE YOU LAST ACTED

  HIGH    src/auth.ts
          you read this at 66c88a1; claude/payments changed it to 66ffb19
  MEDIUM  tests/auth.test.ts
          a test covering a file you read changed

  28 peer events suppressed as irrelevant

  DEGRADED
  - codex is a write-only peer: it publishes no hook surface, so its reads are invisible
    here and it cannot be warned about yours
```

Three properties are guaranteed:

- **The suppressed count is always printed, including zero.** It is how you see the filter
  working rather than wondering whether anything ran.
- **`degraded` reasons are always shown, and suppress the word `COHERENT`.** A confident
  COHERENT from a system that cannot see is the worst possible output.
- **Colour only with `--color` on a TTY.** `--no-color` and the `NO_COLOR` environment
  variable both disable it, `--json` never colours, and the frame is ASCII so a console that
  cannot encode what is in the data still prints the warning.

`diff` reports what moved under you. `check` also reports conflicts -- write collisions,
decision conflicts, lease contention -- because those are a property of the action you are
about to take rather than of what changed.

## Findings are scoped to the agent being checked

A collision exists between *two* agents. `check` reports only collisions the checked agent is
a party to, scoped by resource: a conflict is returned only where that agent holds a live
write intent, which makes it a participant by construction. Telling agent A about agent B and
C colliding on a file A is not touching is the same class of error as an agent invalidating
itself -- and because the same list feeds `additionalContext`, it spends A's own context
window on it.

The relevance engine deliberately does not filter by identity; selecting what belongs to the
agent is the caller's job, and the caller is this CLI.

## The decision ledger needs a proposal

A decision conflict is detected between a **proposal** and the ledger. Nothing else in the
pipeline carries one: hooks report tool calls and git reports content, and neither is a
statement of intent. So:

- **Hook path** -- the agent's most recent `TASK` event, recorded by the `UserPromptSubmit`
  hook, is the proposal. Scope comes from the agent's live write intents plus the file the
  current tool call is about to touch.
- **CLI** -- `sincelast check --task "what you are about to do"`. Without it, `check` falls
  back to the recorded prompt.

When there are active decisions and no proposal, or a proposal and no live write intent to
scope it against, `check` says so as a `degraded` reason rather than skipping quietly. A
ledger that is silently never consulted is indistinguishable from one that found nothing.

The rule itself is deliberately narrow -- prohibitions only, matched as a contiguous token run
inside a covered scope. See `sincelast/relevance/decisions.py` for every case it fires and
every case it stays silent.

## Leases and contention

`lease acquire` refuses a name already held by another agent, prints who holds it and until
when, and exits `2`. Reporting success would hand two agents the same exclusive claim, and the
fencing token could never adjudicate between them. Re-acquiring your own lease renews it and
advances the token, so a holder that resumes after expiry can be fenced off. `release` refuses
a lease you do not hold.

`--agent KEY` claims on behalf of a named agent rather than the terminal, which is how a
second contender is driven from the command line.

## The base commit, and why a checkout is visible

`changes_since` reports a moved base by comparing the current HEAD against a revision stored
under the reserved resource key `"."`, and that key can only arrive as an observation. The
provider layer deliberately filters the repository root out of its translation -- it is not a
file the agent read -- so `sincelast hook` stamps it itself, on capture.

Without it, a `git checkout` or `git reset` in a shared working tree -- the case that swaps
the tree out from under every other session at once -- is invisible: `known.get(".")` is
always `None` and the base-moved branch never runs.

It is stamped on `PostToolUse` and deliberately **not** on `PreToolUse`. Stamping the base
immediately before a check would overwrite the baseline with the very value it is about to be
compared against, and the alarm could never fire. Until one capture has happened, `check` and
`diff` say so as a degraded reason rather than silently not looking.

## Whose coherence is reported

The CLI is not an agent, so `check` and `diff` have to answer on someone's behalf. They pick
**the agent that most recently read something in this repository** -- not simply the most
recently active one, because an agent with no reads has no dependencies and answering for it
produces a confident `COHERENT` that means only "this agent never looked at anything".

Reads are seen only through the `Read`, `Grep` and `Glob` tools. When the agent has no
recorded read at all, or also opened files of the repository in the shell (`cat`, `head`,
`sed -n` and the like), `check` and `diff` say so as a `degraded` reason and exit `3` instead
of `0`. A file that plainly lies outside the repository does not count. Reads through other
programs (`grep`, `git show`, `xargs cat`, a script that prints a file) are not noticed.

A read counts for two hours (`dependency_ttl_s`). When no agent here has a younger one:

| The agent | Answer |
|---|---|
| did nothing in those two hours | `NOTHING TO COMPARE`, exit `0`. `--json` has it under `notes` |
| is at work, and the files it read earlier are unchanged | the same |
| is at work, and one of those files has changed | `UNVERIFIED`, exit `3`, with the file's name |

When more than one agent has live reads, the choice is named as a `degraded` reason. Pass
`--agent <provider:session:agent>` to answer for a different one; `sincelast status` lists
the keys.

## Installing the hooks

`sincelast install` prints the settings and changes nothing:

```json
{
  "hooks": {
    "SessionStart": [
      {"hooks": [{"type": "command", "command": "sincelast hook", "timeout": 5}]}
    ],
    "UserPromptSubmit": [
      {"hooks": [{"type": "command", "command": "sincelast hook", "timeout": 5}]}
    ],
    "PreToolUse": [
      {"matcher": "Bash|Edit|MultiEdit|NotebookEdit|Write", "hooks": [{"type": "command", "command": "sincelast hook", "timeout": 5}]}
    ],
    "PostToolUse": [
      {"matcher": "Edit|Glob|Grep|MultiEdit|NotebookEdit|Read|Write", "hooks": [{"type": "command", "command": "sincelast hook", "timeout": 5}]}
    ],
    "Stop": [
      {"hooks": [{"type": "command", "command": "sincelast hook", "timeout": 5}]}
    ],
    "SubagentStop": [
      {"hooks": [{"type": "command", "command": "sincelast hook", "timeout": 5}]}
    ]
  }
}
```

No matcher is `*`: one configured that way produced nothing across hundreds of tool calls in
a live session while others in the same file fired normally.

After an update, paste the block again in place of the old entries: `doctor` reports
`OUT OF DATE` when the installed hooks miss a tool that this version needs to see.

Then run `sincelast doctor`, which proves the hooks fire by observing a real event rather
than by reading the text you just pasted. Hook failure is silent in at least four ways -- an
untrusted directory runs no hooks, the trust dialog is skipped entirely under `-p`, a
settings file that fails validation is ignored without an error, and a matcher can match
nothing -- so a tool that wrote your settings and reported success would be the same shape of
problem this one exists to catch.

## `sincelast hook`

The hook entry point reads a payload on stdin and, at `PreToolUse` on a consequential action,
emits exactly one line:

```json
{"hookSpecificOutput":{"hookEventName":"PreToolUse","additionalContext":"..."}}
```

What it never breaks, and what it cannot do:

- **It never blocks the agent.** Any internal failure exits `0` with no output.
- **It never exceeds `Config.timeout_s`** (2 s by default). The work runs on a watchdog
  thread and an overrunning one is abandoned with its output discarded.
- **It takes no permission decision.** This is an observer, not a gate; the warning travels
  in `additionalContext` and `permissionDecision` is never sent. Sending `allow` would make
  Claude Code skip the question it would otherwise ask you before that command.
- **It comes with the result, not before it.** Claude Code gives the agent the note together
  with the result of the tool call, so it corrects a write that has landed. For an answer
  before anything happens there is `sincelast check`.
- **Output is well formed or absent.** A bare `{"permissionDecision": ...}` without the
  `hookSpecificOutput` wrapper silently no-ops
  ([anthropics/claude-code#76727](https://github.com/anthropics/claude-code/issues/76727)),
  which makes a malformed emission indistinguishable from no protection at all.

`additionalContext` is capped at 600 characters and 8 lines: it is spent out of the agent's
own context window, and volume is how a warning becomes invisible. A captured shell command
is classified and discarded, never echoed -- it can carry a secret and this text goes straight
to a model.

Consequential actions only. `Edit`/`Write`/`MultiEdit`/`NotebookEdit` map to `edit`; a `Bash`
command is classified by phrase (`git commit`, `git merge`, `kubectl apply`, `migrate`, and
so on). Everything else is captured and passes without a check, because `PreToolUse` is in
the agent's critical path.

## `export --format rollcall`

`rollcall` ships an `ActivityEvent` type, a `$defs.event` schema and a deserialiser, and
never populates the array. This fills it:

```json
{
  "at": "2026-09-03T12:24:00+00:00",
  "kind": "change",
  "subject": "src/auth.ts",
  "detail": "codex/payments changed src/auth.ts from 66c88a1 to 66ffb19",
  "source": "sincelast:git"
}
```

Exactly five keys, every value a string. `rollcall`'s schema sets
`additionalProperties: false`, so an extra key fails validation of its whole snapshot.
`source` follows its own `namespace:mechanism` convention (`claude:agents-json`,
`os:process`, `git`) so a reader can tell a hook-derived event from a git-derived one with no
knowledge of this project.

The boundary is one-way, optional and over a file format. Neither project imports or declares
the other, ever. If `rollcall` happens to be on `PATH`, `sincelast` shells out to
`rollcall --json` for nicer peer names; absent, it loses labels and nothing else.

## Degradation

| Available | What you get |
|---|---|
| Hooks + git | Reads and writes both tracked; the sharpest answer |
| Git only | "These files changed under you" -- no read attribution |
| Hooks, no git | Observations recorded; no change detection |
| Neither | `doctor` says so loudly rather than reporting coherent |

Every command degrades rather than failing. A broken store, an absent `git` or a layer that
raises becomes a `degraded` reason on the answer, not a traceback.

## The event payload contract

Every event's `payload` is the corresponding model type's own `to_json()`:

| Kind | Payload |
|---|---|
| `observe`, `refresh` | `Observation.to_json()` |
| `change` | `Change.to_json()` |
| `write_intent` | `WriteIntent.to_json()` |
| `decision` | `Decision.to_json()` |
| `lease_acquire`, `lease_release` | `Lease.to_json()` |
| `session_start`, `session_end`, `task`, `note` | An `agent` identity plus free fields |

That is what the store decodes: `decode_observation` reads `payload["agent"]`,
`payload["resource"]["path"]` and `payload["revision"]["value"]`. A payload in any other
shape is written, stored, and then silently never read back -- so `sincelast decisions add`
and `sincelast lease acquire` serialise the real model objects rather than a hand-rolled
dict. `schemas/event.schema.json` is the vendored spec, and `$defs.payload_for_kind` maps
each kind to its `$def`.

A row that does not decode is skipped rather than raised on: it stays in the log to be
inspected, it simply is not a dependency.

## Where the data lives

`$SINCELAST_HOME`, else `$XDG_STATE_HOME/sincelast` (or `%LOCALAPPDATA%\sincelast` on
Windows), else `~/.local/state/sincelast`. It holds repository paths, branch names, resource
paths and -- unless `capture_task_text` is off -- your prompt text. Never file contents, only
hashes. `sincelast reset` deletes it; it refuses to delete your home directory or a
filesystem root, and requires `--yes` when stdin is not a terminal.
