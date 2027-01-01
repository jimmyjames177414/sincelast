# Providers

Layer 1. Turns a provider's hook payload into `Event`s, and says plainly what each provider
cannot do.

## In plain words

Git already records what a peer *changed*. Nothing records what an agent *read*. That one
asymmetry is why this layer exists, why it only really has a Claude adapter, and why Codex
appears here mostly so the tool can state what it cannot see.

## Capabilities

| Provider | Reads | Writes | Notes |
|---|:--:|:--:|---|
| Claude Code | `hook` | `hook` + `git` | Full participant. `PostToolUse` on `Read`/`Grep`/`Glob` is the only way an agent's reads become observable at all. |
| Codex | **`unavailable`** | `git` | **Write-only peer.** No hook surface, no live tool-call stream. Reported as a writer, never warned as a reader. |
| Gemini / Copilot / OpenCode | **`unavailable`** | `git` | Same, undeclared here until someone adds an adapter. |

`Capability.UNAVAILABLE` is a value, not a blank cell. A blank reads as "not yet"; this is
"never, by construction". `codex.observe_reads()` **raises** `ProviderUnsupported` rather than
returning `[]`, because "read nothing" and "cannot see what was read" lead to opposite answers
about whether a peer is affected by a change.

## Hook event mapping

`translate_hook(config, payload, *, now=None) -> list[Event]`. Zero events is a normal
answer.

| Hook event | Tool | Event | Notes |
|---|---|---|---|
| `SessionStart` | - | `SESSION_START` | Keyed additionally on `source` (`startup`/`resume`/`clear`). |
| `UserPromptSubmit` | - | `TASK` | Only when `config.capture_task_text`. Redacted. |
| `PostToolUse` | `Read` | `OBSERVE` / `READ` | The signal that exists nowhere else. |
| `PostToolUse` | `Grep`, `Glob` | `OBSERVE` / `SEARCH` | Weaker: the agent saw that a file matched, not its contents. One event per matched file when the response lists them, capped at 50 with the tail counted. A search whose response lists no files records nothing: an observation needs a resource and a revision, and a search scope is a directory with neither. |
| `PreToolUse` | `Edit`, `Write`, `MultiEdit`, `NotebookEdit` | `WRITE_INTENT` | Carries `ttl_s` from config, and hashes of the content that the write is about to replace (`before`, `before_text`). |
| `PreToolUse` | `Bash` | `NOTE` | Only when the command is consequential (commit, merge, worktree swap, deploy, migrate, delete). Command string redacted. A command that prints a file of the repository (`cat`, `head`, `sed` ..., also in a loop or as `cat < f`) leaves a `NOTE` with only the program's name, so that `check` can say it did not see that read. Everything else produces nothing: a `NOTE` per `ls` would bury the ones that matter. |
| `PostToolUse` | `Edit`, `Write`, `MultiEdit`, `NotebookEdit` | `CHANGE` | Attributed to the agent. `replaced_text` is the hash of the text the tool says it replaced. |
| `Stop`, `SubagentStop` | - | `SESSION_END` | |
| `FileChanged` | - | `CHANGE` | Unattributed, `Source.PROVIDER`. **Payload shape unverified.** |
| `CwdChanged`, `WorktreeCreate` | - | `NOTE` | The agent's coherence domain moved. **Payload shape unverified.** |
| `PostToolBatch` | - | - | No event. It is the second injection point, not an observation. |
| anything else | | - | |

The pair of `WRITE_INTENT` and `CHANGE` is what proves that a write was the agent's own and hid
nobody else's. The rule is in [changes.md](changes.md#whose-change-it-is).

## Four rules that are easy to get wrong

**Key on the write's target path, never on `cwd`.** Measured over 30 days in
[anthropics/claude-code#76727](https://github.com/anthropics/claude-code/issues/76727), 29% of
writes went into a different tree by absolute path. A resource is resolved by asking which
known root *contains* the target; `cwd` is one candidate among them and wins only by
containing it. A target under no known root produces **no event**: not an error, and not a
guess filed under the session's own tree.

Purity is what limits this: `translate_hook` does no git and no directory walking, so it can
only know the roots the payload names. `claude.enrich_payload()` is the impure half. It walks
up for `.git` from the target path and stamps `repo_roots`, and the hook entry point must
call it first. Without enrichment, a cross-worktree write is silently dropped rather than
silently misfiled, which is the safe direction but still a loss.

**A subagent is not its parent.** A subagent's payload repeats its parent's `session_id`, so
`agent_id` is carried whenever present and `AgentIdentity.key` includes it. Keyed on session
alone, a parent is eventually told that its own subagent invalidated its reads.

**Idempotency keys are namespaced by event kind.** `tool_use_id` is the right key (a retried
hook collapses, two calls a millisecond apart do not), but one `tool_use_id` legitimately
produces *two* events: a `WRITE_INTENT` at `PreToolUse` and a `CHANGE` at `PostToolUse`. An
un-namespaced key would let the store swallow the second as a duplicate of the first, and the
change would vanish with nothing logged. Keys are therefore `write_intent:toolu_x`,
`change:toolu_x` and `observe:toolu_x`, and the store enforces uniqueness on that column alone.

Kind is the floor, not the whole rule. Any two events that can both exist for one
`tool_use_id` need distinct keys, and the question to ask before reusing one is *could the
other ever arrive first* -- a duplicate key hands back the **first** row stored, so ordering
decides which version wins rather than recency. That is why an incomplete observation keys to
`observe:toolu_x:norev` and a per-file search observation to `observe:toolu_x:<root>::<path>`.
The root is in there deliberately: one Grep can match `src/auth.ts` in the primary checkout and
in a worktree, which are two different resources sharing a repo-relative path, and keyed on the
path alone the second one is silently lost. A file listed twice by one search is deduplicated
into a single observation before any event is built, since that one really is the same read. `test_no_payload_emits_two_events_under_one_key` holds the rule across every fixture.

With no `tool_use_id`, the key is a hash of content and **never** of a timestamp. The cost is
stated rather than hidden: two byte-identical reads of an unchanged file collapse into one
event, which is the repeat-read collapse the performance budget asks for anyway.

**An observation carries a revision, or it lands marked as incomplete.** The store decodes an
`observe` payload into an `Observation`, which requires `agent`, `resource`, `revision` and
`at`; a payload missing any of them decodes to `None`, is skipped rather than raised on, and
never becomes a dependency. Nothing errors.

A revision is **never** synthesised: a made-up hash differs from every real one and would
report STALE for ever, which is the one confident false alarm that teaches agents to ignore the
tool. But the read is still emitted, carrying `revision: null` and an `incomplete` string
saying why. The choice is not drop-versus-lie, it is drop-versus-leave-evidence, and the two
are not equally recoverable: a dropped read leaves nothing at all, while this sits in the log
where `read_since` and a human can find it and `project_state` counts it as `undecodable`. An
incomplete observation also gets its own idempotency key (`observe:toolu_x:norev`), so it can
never collapse the complete version of the same read.

That makes `enrich_payload` mandatory rather than optional. It hashes the target file in the
hook process, immediately after the tool call, which is the earliest honest moment available:
the bytes it sees are the closest approximation of the bytes the agent saw. Files over
`MAX_HASH_BYTES` (32 MiB) and files that cannot be read yield no revision, and a search hashes
at most `MAX_SEARCH_RESOURCES` (50) matches, because this runs inside the agent's loop.

**Secrets never reach an Event.** Captured shell commands, search patterns and prompt text all
go through `hookspec.redact_secrets` first. It is deliberately over-eager: a redacted word in a
commit message costs nothing, and the event log outlives the session that leaked into it.

## Payload shapes

An event's payload is the `to_json()` of the model entity it carries. Two of these are strict:
the store decodes them, and a payload it cannot decode is **skipped without an error**.

| Event kind | Payload | Strict? |
|---|---|:--:|
| `observe` | `Observation.to_json()`: `agent`, `resource`, `revision`, `at`, `kind`, `source`, `tool_use_id` | yes |
| `write_intent` | `WriteIntent.to_json()`: `agent`, `resource`, `at`, `ttl_s`, `source`, `note` | yes |
| `session_start`, `session_end` | `{"agent": AgentIdentity.to_json()}` | agent only |
| `change` | free-form, following `Change.to_json()`: `resource`, `before`, `after`, `at`, `by`, `source` | no |
| `task`, `note` | free-form | no |

`resource` is always `Resource.to_json()` -- `{"repo_root": ..., "path": ...}` -- never a bare
path string, in free-form payloads too: the store indexes it when it is present and shaped
correctly.

Each payload also carries provider detail the entity has no field for: `tool_name`,
`absolute_path`, and `truncated` on a capped search. The store's decoders read named keys, so
extra ones are ignored.

On `change`: `before` is unknowable after the fact and `after` exists only when the payload was
enriched. Git supplies both authoritatively and needs no cooperation. What a hook adds that git
cannot is `by` -- which agent did it -- so a hook-side `change` is attribution, not detection.

## Install, and proving it runs

`install_plan(config, project_dir)` prints steps and **writes nothing**. Settings are the
user's file; a coordination tool that edits it behind their back has already broken the promise
it is selling.

Every tool matcher it emits is an explicit alternation. **Never `matcher: "*"`**: one so
registered was observed producing nothing across hundreds of tool calls in a live session while
`PreToolUse` and `UserPromptSubmit` hooks in the same file fired normally.
`HookRegistration.__post_init__` raises `ContractError` on a wildcard, so the mistake cannot be
made in code either.

`verify_hooks(config, project_dir)` returns one of **three** states, not two:

| State | Meaning |
|---|---|
| `NOT INSTALLED` | No sincelast command in any settings file Claude Code reads. |
| `NOT FIRING` / `UNPROVEN` | Registered, and either no event has ever arrived, or the config changed after the last one did, which makes the old proof stale rather than valid. |
| `FIRING` | An event was actually observed: when, how many, and by which hook event. |

The middle state is the whole point. It is what a config-reading check calls healthy, and it is
what all four silent failure modes produce:

1. An untrusted directory runs no hooks at all, and `claude -p` skips the trust dialog, so a
   project only ever used headlessly has never been asked.
2. A settings file that fails validation is ignored with no error, disabling every hook in it.
3. A tool-matching hook with `matcher: "*"` matched nothing, silently.
4. Malformed hook output no-ops.

Verification therefore rests on observation. **The CLI's hook entry point must call
`install.record_hook_fired(config, project_dir, hook_event_name)` on every invocation**. That
heartbeat is the only evidence `verify_hooks` accepts. If the entry point stops calling it,
`doctor` reports not-firing, which is the safe direction to fail in.

`verify_hooks` also reports two things it finds while reading settings, because both are silent
otherwise: a settings file that will not parse, and a wildcard matcher in one that does.

**The fifth silent failure: hooks fire perfectly and no read is captured.** Every check above
passes in that state, and it is the worst one, because reads are the product. With none
recorded the coherence check has no dependencies to test and returns COHERENT with an empty
`degraded` list -- a confident all-clear from a system that cannot see. So the hook entry point
should pass `produced=summarise_events(events)` to `record_hook_fired`, and `verify_hooks` then
distinguishes three more states: reads captured, reads arriving but all refused by the store
for want of a revision, and `PostToolUse` firing while producing no observation at all. Without
that argument it reports `UNVERIFIED (reads)` rather than passing silently.

## Codex

`codex.codex_sessions()` reads `$CODEX_HOME/sessions/**/rollout-*.jsonl` (default `~/.codex`)
and returns identity, cwd, start time, branch, model and CLI version, enough to attribute a
git-observed change to a named peer instead of to `UNKNOWN`. Only the head of each file is
scanned; a rollout is an append-only transcript that can reach megabytes.

`identity.pid` and `identity.create_time` stay `None`. The rollout records when the session
*started*, which is not the process `create_time` that makes a pid reuse-safe; putting one in
the other's field would turn an unknown into a confident wrong answer. Attribution is
presentation, not correctness (an unattributed change invalidates just the same), so every
failure here degrades to a shorter list, never to an exception.

## Assumptions that were not verified on a real machine

Stated so nobody has to rediscover them:

- Claude hook payloads carry **no timestamp**, so a time has to come from somewhere.
  `translate_hook(config, payload, *, now=None)` takes `now` when supplied, else the payload's
  own timestamp, and **there is no third branch**: a payload with neither is not interpretable
  and yields nothing, exactly as one with no `session_id` does. There is no wall-clock
  fallback, so the function is pure in the sense its tests assume. The consequence is silent
  and therefore pinned by a test: **an un-enriched payload with no `now` produces no events at
  all**, and `conftest.CLAUDE_EDIT_PAYLOAD` -- the canonical real-world shape -- is exactly
  that. Callers must pass `now` or call `enrich_payload` first.
- The payload shapes for `FileChanged`, `CwdChanged` and `WorktreeCreate` are unverified. The
  translator accepts several plausible key names and emits nothing when none is present, and
  those three hooks are **not** installed by default.
- The `session_meta` nesting in a Codex rollout is unverified byte-for-byte. Both
  `{"type": ..., "payload": {...}}` and `{"session_meta": {...}}` are accepted; guessing one and
  being wrong would produce an adapter that silently finds no sessions.
- `PostToolBatch` is real and is the only injection point besides `PreToolUse`, but v0.1
  surfaces at `PreToolUse`, so registering it would spawn a process per batch for nothing. It is
  available via `registrations(config, include_optional=True)`.

## Ordering is load-bearing, so it is a single call

`enrich_payload` before `translate_hook` is **not** an optimisation, it is a correctness
constraint: a pure translation cannot read a file, so without it no read carries a revision and
none becomes a dependency. Rather than rely on a caller remembering, the impure composition has
a name:

```python
from sincelast.providers import capture

events = capture(config, payload)  # enrich, then translate. Nothing to get wrong.
```

`translate_hook` deliberately does **not** enrich internally, and the reason is measurable
rather than stylistic. Given a payload with no revisions, an auto-enriching version produces a
revision, a different event and a *different idempotency key* on a machine where the file
exists, and none of those on a machine where it does not. Every fixture in this suite addresses
`/home/dev/...`, so the determinism of 144 tests would become an accident of the test
environment. `test_translate_hook_stays_pure_and_never_reads_the_disk` pins the boundary.

So: **`capture` in production, `translate_hook` for anything that must be reproducible.**

## For the CLI layer

```python
from sincelast.providers import capture  # enrich + translate; use this one
from sincelast.providers import enrich_payload  # impure half, when you need it alone
from sincelast.providers import identity_from_payload, install_plan, translate_hook, verify_hooks
from sincelast.providers.codex import codex_sessions  # peer attribution
from sincelast.providers.hookspec import pre_tool_use_output  # the injection envelope
from sincelast.providers.install import record_hook_fired, summarise_events  # REQUIRED
```

Every one of these is in `providers.__all__` and imports plainly. None needs `getattr` with a
fallback -- and a fallback would be actively harmful here, because it turns a rename into a
runtime failure inside a hook path that exits 0 on any internal error, so reads would stop
being captured with nothing raised anywhere.

The hook entry point is `capture`, then `record_hook_fired(..., produced=summarise_events(
events))`, then the store. `record_hook_fired` is called whatever capture returned, because a
payload that maps to zero events still proves the hook ran -- and passing `produced` is what
lets `doctor` tell a working hook from a working hook that is capturing nothing.
