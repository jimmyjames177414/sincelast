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
| `lease [list \| acquire NAME [--ttl S] \| release NAME]` | Time-bounded exclusive claims |
| `events [--since SEQ]` | The append-only log |
| `export --format rollcall` | `rollcall`'s own `ActivityEvent` shape |
| `reset` | Delete the local store, after confirming |
| `hook` | Internal. Reads a hook payload on stdin |

Global flags work before *or* after the subcommand: `--json`, `--demo`, `--no-color`,
`-C/--repo PATH`. `check` and `diff` also take `--agent KEY` and `--limit N`.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Coherent, or a read command that completed |
| `1` | Usage error, or a write that did not land |
| `2` | Invalidations or conflicts need attention |

`check` and `diff` exit `2` on any finding, so they work in a pre-commit hook:

```bash
sincelast check --action commit || exit 1
```

`argparse` uses `2` for a usage error; this project reserves `2` for *needs attention*, so
that is translated to `1`. `doctor` exits `2` when it cannot prove the hooks fire.

**A degraded check with no findings exits `0`** — there is nothing to act on — but it prints
`UNVERIFIED` and its degradation reasons rather than `COHERENT`, and never claims to have
checked something it could not see. If you want a hard gate on that, test for the string or
read `degraded` from `--json`.

## Reading the output

```
WHAT CHANGED SINCE YOU LAST ACTED

  HIGH    src/auth.ts
          you read this at 66c88a1; codex/payments changed it to 66ffb19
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

`diff` reports what moved under you. `check` also reports conflicts — write collisions,
decision conflicts, lease contention — because those are a property of the action you are
about to take rather than of what changed.

## Installing the hooks

`sincelast install` prints the settings and changes nothing:

```json
{
  "hooks": {
    "UserPromptSubmit": [
      { "hooks": [{ "type": "command", "command": "sincelast hook", "timeout": 5 }] }
    ],
    "PostToolUse": [
      {
        "matcher": "Read|Grep|Glob|NotebookRead",
        "hooks": [{ "type": "command", "command": "sincelast hook", "timeout": 5 }]
      }
    ],
    "PreToolUse": [
      {
        "matcher": "Edit|Write|MultiEdit|NotebookEdit|Bash",
        "hooks": [{ "type": "command", "command": "sincelast hook", "timeout": 5 }]
      }
    ]
  }
}
```

No matcher is `*`: one configured that way produced nothing across hundreds of tool calls in
a live session while others in the same file fired normally.

Then run `sincelast doctor`, which proves the hooks fire by observing a real event rather
than by reading the text you just pasted. Hook failure is silent in at least four ways — an
untrusted directory runs no hooks, the trust dialog is skipped entirely under `-p`, a
settings file that fails validation is ignored without an error, and a matcher can match
nothing — so a tool that wrote your settings and reported success would be the same shape of
problem this one exists to catch.

## `sincelast hook`

The hook entry point reads a payload on stdin and, at `PreToolUse` on a consequential action,
emits exactly one line:

```json
{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow","additionalContext":"..."}}
```

Four rules it never breaks:

- **It never blocks the agent.** Any internal failure exits `0` with no output.
- **It never exceeds `Config.timeout_s`** (2 s by default). The work runs on a watchdog
  thread and an overrunning one is abandoned with its output discarded.
- **`permissionDecision` is always `allow`.** This is an observer, not a gate; the warning
  travels in `additionalContext`.
- **Output is well formed or absent.** A bare `{"permissionDecision": ...}` without the
  `hookSpecificOutput` wrapper silently no-ops
  ([anthropics/claude-code#76727](https://github.com/anthropics/claude-code/issues/76727)),
  which makes a malformed emission indistinguishable from no protection at all.

`additionalContext` is capped at 600 characters and 8 lines: it is spent out of the agent's
own context window, and volume is how a warning becomes invisible. A captured shell command
is classified and discarded, never echoed — it can carry a secret and this text goes straight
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
| Git only | "These files changed under you" — no read attribution |
| Hooks, no git | Observations recorded; no change detection |
| Neither | `doctor` says so loudly rather than reporting coherent |

Every command degrades rather than failing. A broken store, an absent `git` or a layer that
raises becomes a `degraded` reason on the answer, not a traceback.

## Where the data lives

`$SINCELAST_HOME`, else `$XDG_STATE_HOME/sincelast` (or `%LOCALAPPDATA%\sincelast` on
Windows), else `~/.local/state/sincelast`. It holds repository paths, branch names, resource
paths and — unless `capture_task_text` is off — your prompt text. Never file contents, only
hashes. `sincelast reset` deletes it; it refuses to delete your home directory or a
filesystem root, and requires `--yes` when stdin is not a terminal.
