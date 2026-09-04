# Architecture

The implementation plan, and the document five parallel agents worked from. Written after
[NOVELTY.md](../NOVELTY.md), [COHERENCE-THESIS.md](../COHERENCE-THESIS.md) and
[AGENTSCOPE-INTEGRATION-NOTES.md](../AGENTSCOPE-INTEGRATION-NOTES.md).

## Thesis

Every coherence system surveyed puts itself in the **write** path: agents obtain and commit
state through its API. `sincelast` watches the **read** path instead, through the provider's
own hooks, and treats the developer's real git working tree as the shared state. That is
possible because of one asymmetry:

> **Detecting a peer's writes needs no hooks. Git already records them.
> Detecting your own reads does.**

## MVP scope (v0.1)

OBSERVE → RECORD → PEER CHANGES → INVALIDATE → SURFACE → REFRESH.

**In:** hook-driven read capture (Claude); git-derived change detection (all peers,
including those with no hook surface); an append-only idempotent event store; file-level
read dependencies; write intent from `PreToolUse`; the invalidation engine; a relevance
engine that explains every classification; the context diff; a coherence check on
consequential actions; a decision ledger; a minimal lease; a CLI; `doctor`; and export in
`rollcall`'s `ActivityEvent` shape.

**Out, deliberately:** symbol-level tracking (v0.2), dependency-graph invalidation (v0.3),
agent-to-agent chat, multi-machine, any artifact store or CAS API, predictive collision
beyond declared intent, and a web UI, since `rollcall` already has one.

## Non-goals

1. Not a coordinator. Agents never route state through it. That boundary is the product.
2. Not a memory layer. `claude-mem` (93,095★) and `mem0` (64,661★) do that.
3. Not a merge-conflict predictor. `clash` simulates merges; this does not.
4. Not an orchestrator, a lock server or a chat bus.
5. Never writes to a user repository.

## Layers

```
  provider hooks ──▶ providers/   translate payload → Event        agent 1
                                                                     │
  git ──────────────▶ gitscan/    revisions, changes, repo roots   agent 3
                                                                     │
                     core/        append-only store, daemon, IPC   agent 2
                                                                     │
                     relevance/   classify, collide, decide, lease agent 4
                                                                     │
                     cli/         check, diff, doctor, export      agent 5
```

## Language and runtime

**Python 3.10+, zero required dependencies.** `psutil` is an optional extra used only for
liveness. The store is **stdlib `sqlite3`**: it is in the standard library, it is
crash-safe with WAL, and it handles the concurrent writers that hooks inevitably produce.
No daemon process in v0.1: hooks write to SQLite directly and the CLI reads it. A daemon is
one more thing to crash, and the thesis says a coherence tool that is silently not running
is worse than none.

## Event model

`Event(kind, at, agent_key, repo_root, payload, idempotency_key, seq)`.

`seq` is assigned by the store, never by the caller, because several hook processes append
concurrently. `idempotency_key` uses Claude's `tool_use_id` where available, so a retried hook
must collapse, and two events a millisecond apart must not.

## Identity

`provider + session_id + agent_id + pid + create_time`. **Not `session_id` alone:** a
subagent's hook payload carries its parent's session id, so a session-keyed registry merges
a parent with its own children and then reports that a parent invalidated itself.

## Relevance

Deterministic and explainable in v0.1. Every classification names a `RelevanceSignal` and
carries prose a human can check. Ordering, strongest first: same resource + write intent
overlap; same resource; test-for-resource; decision scope; base moved.

Same-file-different-symbol is reported as MEDIUM with the reason stated, not HIGH, because the
false-alarm rate is what determines whether agents keep reading these warnings.

## Coherence check

Runs on **consequential** actions only: the first edit to a resource in a turn, commit,
merge, migrate, deploy, delete. Not on every read: `PreToolUse` is in the agent's critical
path, and a check that taxes the loop is a tax on the thing it protects. Budget: 2 s hard
ceiling, exceeded → a `degraded` reason, never a hang.

## Delivery, and why it works without a wrapper

`PreToolUse` can return `hookSpecificOutput.additionalContext`, which is injected into the
agent's context. That is how an invalidation reaches the agent with no wrapper and no
cooperation. `PostToolUse` is read-only and cannot inject, so it is used for capture only.

## Degradation

| Available | Result |
|---|---|
| Hooks + git | reads and writes both tracked; sharpest answer |
| Git only | "these files changed under you", no read attribution |
| Hooks, no git | observations recorded; no change detection |
| Neither | `doctor` says so loudly rather than reporting "coherent" |

A confident `COHERENT` from a system that cannot see is the worst possible output, so
`CoherenceCheck.degraded` is a first-class field.

## Installation is not silent

Hook failure is silent in at least four ways, all verified on a real machine: an untrusted
directory runs no hooks; the trust dialog is skipped entirely under `-p`; settings files
that fail validation are ignored without an error; and a `PostToolUse` hook with
`matcher: "*"` produced nothing across hundreds of tool calls in a live session while
`PreToolUse` and `UserPromptSubmit` hooks in the same file fired normally.

Therefore: `sincelast install` prints what it will change and never edits settings silently;
**`sincelast doctor` proves hooks fire by observing a real event**, not by reading config
text; and no tool-matching hook is ever registered with `matcher: "*"`.

## Provider support

| Provider | Reads | Writes | Notes |
|---|:--:|:--:|---|
| Claude Code | ✅ hooks | ✅ hooks + git | Full participant |
| Codex | ❌ | ✅ git only | **Write-only peer.** No hook surface: it can be reported as a writer, never warned as a reader |
| Gemini / Copilot / OpenCode | ❌ | ✅ git only | Same, declared |

The asymmetry is a headline limitation, in the README, not a footnote.

## Security and privacy

Everything local; no network, no telemetry, no account. The store holds repository paths,
branch names, resource paths and, if enabled, the user's prompt text, so its location is
documented and `sincelast reset` deletes it. Never records file contents, only hashes.
Secrets are redacted from any captured command string. Every git call carries
`--no-optional-locks`, because this runs beside live agents.

## Performance

Reads dominate volume by orders of magnitude. Controls: hash rather than store content;
collapse repeat reads of an unchanged revision; `tool_use_id` idempotency; compaction of
superseded observations; and a `min_relevance_to_report` floor so the context diff stays
short. The check shows at most 5 items and counts the rest.

## Testing

Real git repositories in `tmp_path`. A change detector cannot be tested against mocks.
Captured hook payloads as fixtures, including the subagent shape. Concurrency tests for the
store: two processes appending, duplicate keys, out-of-order arrival, crash mid-append.

## v0.1 acceptance criteria

1. Claude reads `src/auth.ts`; a peer edits it; a check for that agent reports `STALE` with
   the observed and current revisions and names the peer where attribution is possible.
2. Two live write intents on one resource produce a `WRITE_COLLISION` conflict; expired
   intents do not.
3. A change to a *different* file the agent never read produces nothing.
4. A duplicate hook delivery with the same `tool_use_id` does not double-count.
5. A subagent is not confused with its parent, despite sharing `session_id`.
6. `doctor` fails loudly when hooks are not firing.
7. A peer with no hook surface is still detected as a writer, via git alone.
8. No git write command exists in the source, proven by test.
9. `ruff`, `mypy --strict` and the suite pass on Linux, macOS and Windows.
