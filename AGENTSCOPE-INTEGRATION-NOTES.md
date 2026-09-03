# Integration notes: `rollcall` (shipped as "AgentScope")

Written after reading the finished `rollcall` source, not its README. The working title
"AgentScope" was killed in that project's novelty gate — `agentscope-ai/agentscope` has
30,569 stars — so everything below refers to the shipped name, **`rollcall`**.

**Headline conclusion: no runtime dependency, in either direction.** The two projects share
a *vocabulary*, and `sincelast` can fill an array `rollcall` declares and never populates.
That is the whole integration, and it is enough.

---

## 1. Directly reusable concepts

Not code — patterns that were proven under review and should be repeated:

| Concept | Where it lives in `rollcall` | Why it transfers |
|---|---|---|
| **`Observed[T]`: value + provenance + source** | `provenance.py` | An invalidation asserted from a heuristic and one read from a hook payload must not look alike. Same argument, higher stakes: a false `STALE` trains agents to ignore the tool. |
| **Claim with a recorded basis, never a bare fact** | `Ownership.basis` + `BASIS_CONFIDENCE` | An `Invalidation` is exactly this shape: *this* observation, at *that* revision, invalidated by *this* change, on *this* evidence. |
| **`UNKNOWN` is a real answer** | `OwnershipState.UNKNOWN` | "We cannot tell whether your read is stale" must be distinguishable from "your read is current". Conflating them is the failure that ends the project. |
| **PID-reuse-safe liveness (pid + `create_time`)** | `discovery.is_alive` | A write intent or lease held by a dead agent must expire. Trusting a bare pid resurrects dead owners. |
| **Declared capabilities, never assumed** | `ProviderCapabilities` | Claude exposes rich hooks; Codex does not. Symbol-level tracking will work for some languages and not others. Declare per provider and per language. |
| **Degrade to a `CollectionNote`, never crash** | `snapshot.collect()` | A coherence daemon that dies takes the safety property with it. |
| **Read-only enforced by test, not intent** | `test_readonly_guarantee.py` | `sincelast` sits in the `PreToolUse` path of live agents. Four independent enforcement layers is the right bar. |

The single most transferable line in `rollcall` is `git --no-optional-locks`. `sincelast`
reads git far more often — potentially on every tool call — so index-lock contention moves
from "would be bad" to "would be constant".

## 2. Schemas that could be shared

Shared **as a vendored spec, never as an imported package.** That decision is not new: the
nine-repo portfolio that preceded these two already established it (CXS), and it paid off
when a spec bug was found by one project and propagated to three others by file format,
with no dependency edge.

Worth sharing, because both projects must name the same things identically:

- `AgentIdentity` — provider + session id + pid + `create_time`
- `Repository` — canonical root via `git rev-parse --git-common-dir`
- `Worktree` — path, branch, HEAD
- `Revision` — commit sha, plus a content hash for uncommitted state
- `Resource` — a repo-relative path, canonicalised identically by both
- `ActivityEvent` — `rollcall` already defines it

Deliberately **not** shared: `Observation`, `ReadDependency`, `WriteIntent`, `Invalidation`,
`Decision`, `Lease`, `CoherenceState`. None has any meaning in `rollcall`, and exporting
them would invite it to grow a coherence model it does not want.

## 3. Discovery mechanisms NOT to duplicate

`rollcall` already solved these and solved them carefully. Reimplementing them would be
worse, not merely redundant:

- **Process discovery** (`psutil`, cross-platform, PID-reuse safe, WSL-aware).
- **Provider session discovery** — `claude agents --json`, including the two coexisting
  entry shapes and the fact that background sessions expose no pid.
- **Worktree enumeration** — `git worktree list --porcelain`, parsed block-wise with
  `bare` / `detached` / `locked` / `prunable`.
- **Ownership correlation** — the process ⟷ session ⟷ worktree join.
- **Daemon corroboration** — `claude daemon status` exits 0 even when down; `rollcall`
  learned to treat only "not running" as actionable.

`sincelast` needs *none* of this at runtime for its core loop, because a hook payload
already carries `session_id` and `cwd`. It needs it only to answer "who is this peer, in
human terms", which is presentation, not correctness.

## 4. Provider adapters that expose useful signals

| Signal | Source | Use in `sincelast` |
|---|---|---|
| `session_id` ⟷ `cwd` | `claude agents --json` | Map a hook event to a repository |
| `pid` + `create_time` | process table | Expire intents and leases held by dead agents |
| session `name` | provider | Human-readable peer attribution in a context diff |
| `kind` (interactive/background) | provider | A background session is a peer that will not read a terminal warning |
| Codex session `cwd` + start time | `~/.codex` rollout `session_meta` | Codex peer attribution |

**The important negative:** `rollcall`'s Codex adapter declares `session_state = False`
because Codex publishes no live session state. `sincelast` inherits that limit exactly —
it can observe Codex's *file changes* through git, but not its reads, because Codex has no
equivalent of Claude's `PostToolUse`. Codex is therefore a **write-only peer**: `sincelast`
can tell Claude that Codex changed something, and cannot tell Codex that Claude did.

That asymmetry is a headline limitation, not a footnote, and it must be in the README.

## 5. Mappings `sincelast` can consume

The join `rollcall` computes — `session_id → repository → worktree → branch → HEAD` — is
precisely the addressing `sincelast` needs to decide whether two agents are even in the
same coherence domain. Two agents in different worktrees of one repo share a history but
not a working tree; two agents in the same worktree share everything.

`sincelast` obtains this from the hook payload (`cwd`) plus its own git calls. Reading
`rollcall --json` is a **strictly optional enrichment**: nicer peer names, background-session
awareness, and cross-provider visibility.

## 6. Does `rollcall` expose an API or event stream suitable for this?

**No.** This is the finding that settles the architecture, and it is not obvious from the
README:

- `Snapshot` is a **point-in-time value**. It has `created_at` and no history.
- `ActivityEvent` exists in `model.py` and in the schema, and **is never emitted by any
  collector.** Its docstring says "Reserved for v0.3". `snapshot.events` is always empty.
- `/api/events` is **not** an event stream. It re-runs the full collector every `interval`
  seconds and pushes the entire snapshot as an SSE frame. There are no deltas and no
  discrete events.
- `rollcall` has **zero persistence**. It opens no database and writes no file. Verified by
  grep: the only sqlite references are Codex's own files, which it probes by name and never
  opens.

Coherence is fundamentally temporal — *what did this agent observe, and when, and has it
changed since*. A stateless point-in-time collector cannot answer that, by construction.
`sincelast` must own a durable, ordered, append-only event log. That is not duplication;
it is the thing `rollcall` deliberately does not do.

### The observation layers are different, and that is measurable

Established by running `rollcall` while five in-process implementation agents were building
this repository, 2026-09-03:

- Five agents were actively working in `/mnt/c/_repos/sincelast`.
- **Zero OS processes had that working directory.** `pgrep -x claude` showed seven processes,
  none of them there.
- **`claude agents --json` listed six sessions, none with a `cwd` under `/mnt/c/_repos`.**
- `rollcall` therefore reported the repository as `UNCLAIMED` and "0 worktrees hold
  uncommitted changes and no live process owns them" — which was correct for what it
  observes, and blind to what was happening.

Both of `rollcall`'s discovery sources are process-level, and an in-process subagent has no
process and no session of its own. It is invisible at that layer by construction.

It is *not* invisible at the tool-call layer: a subagent's hook payload carries `agent_id`
and `agent_type` alongside the parent's `session_id`, so every read and write it performs is
observable. That is precisely the layer `sincelast` works at.

This is the sharpest available statement of why the two projects are complementary rather
than overlapping: **`rollcall` observes processes; `sincelast` observes tool calls.** Neither
can see what the other sees, and merging them would not fix that — it is a property of the
two data sources, not of the code.

## 7. What must remain completely independent

The event log; the hook adapters; read-dependency capture; the invalidation engine; the
relevance rules; the decision ledger; leases; the daemon and its IPC.

Also independent: **the failure mode**. `rollcall` failing means a developer does not get a
report. `sincelast` failing in a `PreToolUse` path means an agent is blocked or a stale write
proceeds unwarned. These need different reliability postures and must not share a process.

## 8. Is a shared protocol justified?

**Yes, narrowly.** Both projects must agree on how to name an agent, a repository, a
worktree and a revision, or a future `rollcall` view of `sincelast` data would be joining on
strings that nearly match. A canonical-path rule alone justifies it: `rollcall` already
resolves symlinks, normalises case on Windows and strips trailing separators, and any
divergence would silently split one repository into two.

Scope it to identity and addressing. Do not put invalidation semantics in a shared spec —
that is `sincelast`'s product and `rollcall` has no opinion about it.

## 9. Would a hard runtime dependency be a mistake?

**Yes, and in both directions.**

`sincelast` requiring `rollcall` would be wrong because: a hook fires in milliseconds and a
`rollcall` collect measured **2.56 s** on the author's machine, of which **1.18 s is the
`claude agents --json` CLI**; `rollcall` is poll-based with no persistence, so it cannot
answer the historical question anyway; and it would make `sincelast` unusable on a machine
where a provider CLI is missing, which `rollcall` correctly treats as a non-event.

`rollcall` requiring `sincelast` would be wrong because `rollcall`'s entire pitch is that it
observes what is already there with no hooks, no wrapper and no configuration. Depending on
a hook-installing daemon would destroy that.

## 10. Recommended integration boundary

**One-way, optional, and over a file format.**

```
  sincelast  ──emits──▶  ActivityEvent[]  (rollcall's own type, JSON)  ──▶  rollcall renders
      ▲
      └──optionally reads──  rollcall --json   (identity enrichment only)
```

1. **`sincelast` fills the array `rollcall` declares and never populates.** `rollcall` ships
   an `ActivityEvent` type, a schema `$defs.event`, a `snapshot.events` field and a
   deserialiser — all currently dead. `sincelast` emits exactly that shape. `rollcall` can
   later read it from a well-known path with no dependency on `sincelast` and no new
   concepts. That is the cleanest interop available and it was already designed for.
2. **`sincelast` may optionally shell out to `rollcall --json`** for nicer peer names, if it
   is installed. Absent, `sincelast` loses labels and nothing else.
3. **Neither declares the other in `pyproject.toml`.** Ever.

If someone later wants coherence state rendered in `rollcall`'s UI, the right move is a new
`Risk` kind fed from the event file — not a package dependency and not a merged repo.
