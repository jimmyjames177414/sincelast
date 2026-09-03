# COHERENCE-THESIS.md — sincelast

Written after [NOVELTY.md](NOVELTY.md) and after probing the actual hook substrate on a real
machine. Its job is to define terms precisely enough that the implementation cannot drift,
and to separate four things that look alike and are not.

---

## The asymmetry that decides the architecture

Probing produced one structural fact that shapes everything:

> **Detecting a peer's *writes* needs no hooks. Detecting your own *reads* does.**

A peer's change is visible in git: the working tree, the index and the commit graph are a
complete record of what changed, by content, with no cooperation from the peer. But nothing
in git records that an agent *read* `src/auth.ts` and reasoned about it. That exists only in
the agent's own tool-call stream, which is why read capture needs a provider hook.

Three consequences:

1. **The product degrades rather than fails.** With no hooks at all, `sincelast` still
   answers *"these files changed under you since you started"*. With hooks, it answers the
   sharper question: *"you read this one, and it changed."*
2. **Providers can participate asymmetrically.** Codex publishes no hook surface, so it is a
   **write-only peer**: `sincelast` can tell Claude that Codex changed something and cannot
   tell Codex that Claude did. This is a stated limitation, not a gap to paper over.
3. **The write path can never be intercepted.** Agents edit through their own tools and
   through the shell. There is no coordinator in that path and there cannot be one, which is
   precisely why the incumbent — a coordinator agents call — does not fit this setting.

## Definitions

Each term is defined so that an implementation and a test can agree on it.

| Term | Definition |
|---|---|
| **Resource** | A repo-relative path, canonicalised identically everywhere. The unit of coherence in v0.1. |
| **Revision** | What a resource's content was at a moment: the blob hash for tracked content, a content hash for uncommitted state. Never a commit sha alone — a dirty working tree has no commit that describes it. |
| **Symbol** | A named region within a resource. v0.2. Not claimed until implemented. |
| **AgentIdentity** | provider + session id + pid + process `create_time`. **Not `session_id` alone**: a subagent's hook payload carries its *parent's* session id, so a session-keyed registry silently merges an agent with its own children. |
| **Observation** | A record that an agent consumed a resource at a revision, at a time, with a stated source. |
| **ReadDependency** | An observation still believed to matter to the agent's current work. Observations accumulate; dependencies are the live subset. |
| **WriteIntent** | A declared intention to modify a resource, with a TTL. Captured at `PreToolUse`, before the edit lands. |
| **Change** | An observed transition of a resource from one revision to another, attributed to an agent where attribution is possible and to `UNKNOWN` where it is not. |
| **Invalidation** | A claim that a specific ReadDependency no longer matches reality, carrying the observed revision, the current revision, the Change that caused it, and a relevance classification with its reason. |
| **Refresh** | The agent re-reading the resource, which closes the invalidation. Only a real subsequent read closes it — never a dismissal. |
| **Decision** | A recorded architectural constraint with scope, evidence and author. |
| **Conflict** | Two claims that cannot both be acted on. Four distinct kinds, below. |
| **Lease** | Time-bounded exclusive claim on a named resource, with a fencing token. |
| **CoherenceCheck** | A query at a moment: given this agent and this intended action, what invalidations apply? |
| **CoherenceState** | The state of one dependency: `CURRENT`, `STALE`, `CONTESTED`, `UNKNOWN`. |

### On `CoherenceState`

The brief proposed six states. Two are dropped:

- **`OWNED`** is a property of a *lease*, not of a dependency. Keeping it in the same enum
  would repeat `rollcall`'s corrected mistake of mixing orthogonal axes into one enum.
- **`INVALID`** is not distinguishable from `STALE` by any evidence available here. A
  dependency whose resource changed is stale; whether that is fatal is a *relevance*
  judgement, and relevance is already a separate, explainable axis. Two words for one
  observable state invites the UI to imply a distinction it cannot support.

`UNKNOWN` is load-bearing and must never be defaulted to `CURRENT`: "we have no read record
for you" and "your read is still valid" are different answers, and only one of them is safe.

## Four things that look alike and are not

The brief asks for these to be distinguished. Conflating them is the most likely way this
project becomes useless noise.

| | Detected by | Timing | Who is affected | Resolution |
|---|---|---|---|---|
| **Git conflict** | git merge | at merge | whoever merges second | resolve hunks |
| **Stale agent context** | this project | **while the agent is still reasoning** | the *reader* | re-read the resource |
| **Planned-write collision** | write intents | before either write lands | both writers | one defers |
| **Decision conflict** | decision ledger | when a plan is formed | the later planner | supersede or comply |
| **Exclusive-resource conflict** | leases | at acquisition | the second requester | wait or take over |

The one this project exists for is the second row, and its distinguishing feature is that
**the affected party is the reader, not the writer.** Every coherence system surveyed
invalidates writers — it denies or rejects a stale write. The failure reported in
[anthropics/claude-code#76727](https://github.com/anthropics/claude-code/issues/76727) is a
reader continuing to reason from an understanding that is no longer true, and no write of
its own has happened yet.

A git conflict is also *later* and *cheaper*: it is loud, it is caught by tooling, and
nothing is silently wrong. Stale context is silent and produces plausible, wrong work.

## Failure scenarios

**S1 — the flagship.** Claude reads `src/auth.ts` and plans a refactor. Codex edits
`src/auth.ts`. Claude writes code against the old signature. Git merges cleanly because
Claude's file and Codex's file are the same file edited at different times; the result
compiles and is wrong.

**S2 — same file, different regions.** Claude reads `validateToken`. Codex changes
`refreshToken` in the same file. File-level tracking says STALE, and enough false alarms make
the tool ignorable.

**Corrected during implementation.** This section originally said v0.1 would report the case
as MEDIUM. That is not implementable and asking for it was an error: *detecting* that a change
was confined to a symbol the agent did not read **is** symbol tracking, so without it there is
no branch that could route to MEDIUM — every same-resource change looks identical to the
classifier. Manufacturing a MEDIUM would attach a confident narrowing to a guess, which is the
`DIFFERENT_SYMBOL` claim the project refuses to fabricate.

v0.1 therefore reports `SAME_RESOURCE` at **HIGH** and states the granularity limit in the
reason on every such invalidation: *"v0.1 tracks whole files, so this may be a change to a
part of the file you did not rely on."* An over-report is visible in the reason and measurable
as a false-alarm rate; a fabricated narrowing is neither. Dropping all same-resource reads to
MEDIUM was the alternative and was rejected: it blunts S1, the case this exists for, to guard
against S2, whose frequency has not been measured. Symbol tracking in v0.2 is what actually
fixes it.

**S3 — the shared checkout.** A session runs `git checkout` in the shared primary tree,
swapping the working tree out from under every other session mid-task. Hook payloads contain
the shell command string, but not its effects. Only a git-derived change scan detects this,
which is another argument for the write side being hook-free.

**S4 — the write-only peer.** Codex changes a file Claude read. Claude can be told. The
reverse cannot happen. Declared per provider, never smoothed over.

**S5 — the dead claimant.** An agent declares a write intent and its terminal is closed.
Without pid + `create_time` liveness, the intent blocks a live agent forever.

**S6 — the subagent.** A subagent's hook payload carries the parent's `session_id`. A
registry keyed on session id merges parent and child into one agent, so a parent is told its
own subagent invalidated its reads.

## The invariant

Before a **consequential** action — the first `Edit`/`Write` to a resource in a turn, a
commit, a merge, a migration, a deploy — check for invalidations against that agent's live
dependencies, and surface only what is relevant, with its reason.

Deliberately *not* on every tool call. `PreToolUse` sits in the agent's critical path; a
check that runs on every read would tax the thing it is trying to protect, and volume is the
fastest way to make a warning invisible.

## What would prove this thesis wrong

1. If, on a real machine, relevant invalidations are almost always empty, this is a
   solution to a rare problem and should ship as a diagnostic rather than a guard.
2. If the relevance engine cannot separate S2 from S1, every alarm is a file-level alarm and
   agents will learn to ignore them. That would make symbol tracking a v0.1 requirement, not
   a v0.2 one.
3. If hook overhead is perceptible in the agent's loop, the product is a tax and must become
   fully asynchronous, giving up the ability to warn before an action.

## Installation is not silent, and the tool must prove itself

Probing the substrate on a real machine established that hook failures are **silent** in at
least four distinct ways: an untrusted directory runs no hooks at all; the trust dialog is
skipped entirely under `-p`; settings files that fail validation are ignored without an
error; and a configured `PostToolUse` hook with `matcher: "*"` produced no output across
hundreds of tool calls in a live session while `PreToolUse` and `UserPromptSubmit` hooks in
the same file fired normally.

Independently, #76727 reports the same class of problem from the other side: malformed hook
output silently no-ops, and subagent hook semantics are undocumented.

A coherence tool that is silently not running is worse than no coherence tool, because the
user believes they are covered. **`sincelast doctor` must therefore prove the hooks fire
end-to-end** — by triggering a real event and observing it arrive — rather than checking that
a config file contains the right text.
