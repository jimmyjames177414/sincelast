# NOVELTY.md — sincelast

Working title was **AgentCoherence**. The gate below renamed it and cut the central analogy,
because both were already taken — the analogy by a published paper with a shipping
implementation. Every claim is sourced and dated 2026-09-03.

---

## 1. Problem

Several coding agents — Claude Code, Codex, Gemini CLI — are launched independently in
separate terminals against one repository. Agent A reads `src/auth.ts` and reasons about it.
Agent B edits that file. Agent A keeps working from an understanding that is no longer true,
and nothing tells it.

This is not hypothetical, and it is not folklore. It is an **open issue on Anthropic's own
tracker**, filed with 30 days of measured data by a user running 15–20 concurrent sessions
against one repo and ~20 worktrees:

> "Heavy users who run **many independently-launched Claude Code sessions against one repo
> with one shared working tree** have **no first-party coordination story**. The only real
> primitive is a `PreToolUse` `deny` hook — a build-it-yourself kit — and that kit has silent
> holes."
> — [anthropics/claude-code#76727](https://github.com/anthropics/claude-code/issues/76727), **open**

## 2. Closest existing systems

| System | Evidence | What it is |
|---|---|---|
| **[Cohexa-ai/agent-coherence](https://github.com/Cohexa-ai/agent-coherence)** + **[arXiv:2603.15183](https://arxiv.org/abs/2603.15183)** | 12★, PyPI `agent-coherence` **v0.14.0**, pushed 2026-09-03 | **The name and the analogy, already shipped.** "Vendor-neutral MESI + optimistic-concurrency coordinator for multi-agent state — a stale write is denied or returned as a typed conflict, never silently applied." The paper is *Token Coherence: Adapting MESI Cache Protocols to Minimize Synchronization Overhead in Multi-Agent LLM Systems*, reporting **81–95% token savings**. |
| Claude Code hooks | built in, 32 events | `PreToolUse` can `deny` and inject `additionalContext`. This is the substrate, not a competitor — but "use a deny hook" is the status-quo answer. |
| [clash-sh/clash](https://github.com/clash-sh/clash) | 63★ | Pairwise merge simulation across worktrees. Predicts *git* conflicts. |
| [thedotmack/claude-mem](https://github.com/thedotmack/claude-mem) | **93,095★** | Persistent context across sessions. Memory, not invalidation. |
| [mem0ai/mem0](https://github.com/mem0ai/mem0) | 64,661★ | Memory layer for agents. |
| Blackboard / shared-memory patterns, agent locks | textbook | Coordination through a shared store. |

## 3. Feature comparison

| | agent-coherence | claude-mem / mem0 | clash | hooks alone | **sincelast** |
|---|:--:|:--:|:--:|:--:|:--:|
| Stale-read invalidation | ✅ | ❌ | ❌ | ❌ | ✅ |
| Agents must route state through its API | **✅ required** | ✅ | ❌ | ❌ | **❌ observes** |
| Works for agents already running, not started through it | ❌ | ❌ | ❌ | ✅ | ✅ |
| Shared state is the real git working tree | ❌ opaque artifacts | ❌ | ✅ | — | ✅ |
| Knows source structure / symbols | ❌ | ❌ | ❌ | ❌ | planned |
| Cross-provider (Claude + Codex) | via MCP config | partial | n/a | Claude only | ✅ asymmetric |
| Durable ordered event log | ✅ | ✅ | ❌ | ❌ | ✅ |

## 4. Exact overlap — what is NOT novel

Stated plainly, because the central idea as briefed is already published and shipped:

1. **The cache-coherence analogy for LLM agents is prior art.** Token Coherence adapts MESI
   to multi-agent LLM systems, with invalidation signals of roughly 12 tokens and measured
   token savings. Any pitch of the form "cache coherence for AI agents" is describing that
   paper.
2. **Invalidation-on-write, single-writer/multiple-reader, stale-write rejection** — all
   implemented in `agent-coherence` v0.14.0, vendor-neutral, with an MCP server.
3. **Leases, locks, fencing tokens** are 1970s distributed-systems primitives. The brief
   already says not to claim them.
4. **A shared event log between agents** is the blackboard pattern.
5. **`PreToolUse` deny hooks** are the documented status quo, not an invention.

## 5. What competitors already solve well

- `agent-coherence` — protocol correctness for state routed through it: CAS, typed
  conflicts, read-generation fences, MESI ownership. Better than anything planned here.
- `claude-mem` / `mem0` — durable recall across sessions.
- `clash` — actual merge-conflict prediction, by simulating merges.

## 6. What `sincelast` must NOT duplicate

A generic artifact store; a CAS API agents call; a memory layer; merge simulation; a chat
bus; a worktree manager; an orchestrator. Each has a better incumbent and none is the gap.

## 7. Exact differentiation

One sentence, falsifiable:

> **Every system found requires the agent to obtain its state through that system. `sincelast`
> observes what the agent already did, through the provider's own hooks, and the shared state
> is the developer's real git working tree.**

The distinction is verifiable in `agent-coherence`'s own documentation. Agents must call
`store.get()` / `store.put()` / `write_cas`, or route writes through `CoherentVolume`; it
"does not passively observe". Its Claude Code support is an MCP server that "requires
pre-configuration in the MCP client's config file" and **"cannot retroactively guard agents
already running."** It treats files as "opaque byte sequences" with "no awareness of source
code structure, symbols, or git."

That leaves a real and specific gap:

1. **Reads are the unit, not writes.** Every coherence system found invalidates *writers*.
   The failure in #76727 is a *reader* continuing from a stale understanding. Capturing a
   read requires `PostToolUse` on `Read`/`Grep`/`Glob` — a thing that exists, and that
   nothing found uses for this.
2. **The state is a filesystem an unbounded set of processes mutate directly.** No
   coordinator can be in the write path, because the write path is the `Edit` tool and the
   shell. Coherence must be reconstructed after the fact from git, not enforced before it.
3. **Relevance filtering is the product.** With a coordinator, every peer write to a held
   artifact is relevant by construction. Here, peers touch hundreds of files an agent does
   not care about; deciding *which* changes matter to *this* agent's active work is the
   whole difficulty, and it does not arise in the coordinator model.
4. **Cross-provider and asymmetric.** Codex publishes no hook surface, so it is a write-only
   peer: `sincelast` can tell Claude that Codex changed something, never the reverse. No
   coordinator-based system has to model that, because it assumes symmetric participation.

## 8. Why stale-context invalidation matters

From the measured data in #76727, over 30 days on one machine: **6,075 writes (44%)** landed
in the primary shared checkout and **4,010 (29%)** into a worktree by absolute path. Agents
are demonstrably writing into trees other agents are reading.

The same issue records two hard-won constraints that this project adopts from day one rather
than rediscovering:

- **"If you ship a 'don't build in the shared checkout' guard, key it on the write's TARGET
  PATH, not on the session's cwd. The obvious design is wrong."** A cwd-keyed gate would have
  wrongly denied all 4,010 correct absolute-path writes.
- **A subagent's hook payload carries the *parent's* `session_id`**, so "session-keyed
  locks/registries are silently broken for subagents." Agent identity cannot be `session_id`
  alone.

## 9. Defensible claims

- Invalidation driven by **observed reads**, captured from provider hooks, for agents the
  tool did not launch.
- Coherence over a **real git working tree**, reconstructed from git rather than enforced
  through an API.
- **Relevance filtering with an explanation** for every classification.
- Honest **asymmetry** between providers, declared per provider.

## 10. Claims we must not make

| Forbidden | Why false | Source |
|---|---|---|
| "Cache coherence for AI agents" | Published and implemented as Token Coherence / `agent-coherence` | arXiv:2603.15183 |
| "MESI for agents" / "first to apply invalidation to LLM agents" | Same | Same |
| "First to detect stale agent state" | `agent-coherence` denies stale writes today | PyPI v0.14.0 |
| "AgentCoherence" as a name | PyPI `agent-coherence` occupied; two GitHub repos | PyPI, GitHub API |
| "Shared memory for AI agents" | claude-mem 93,095★, mem0 64,661★ | GitHub API |
| "Prevents merge conflicts" | `clash` simulates merges; this does not | clash-sh/clash |
| "Symbol-level invalidation" | Not in v0.1. Not claimed until implemented | — |
| "Novel leases" | 1970s primitives | — |
| "Guarantees coherence" | It cannot. Codex reads are invisible; shell writes bypass hooks | #76727 |

Banned: "first ever", "guarantees", "never miss a change", "solves context rot".

## 11. Recommendation: **RESHAPE, then GO**

The brief's central framing is taken. Building "AgentCoherence" as specified would ship a
worse `agent-coherence` under a name its owner already has on PyPI.

Reshape:

- **Drop the cache-coherence positioning** to a cited comparison. Do not lead with it.
- **Lead with reads.** "What changed since you last looked?" is the question no incumbent
  answers, because they all sit in the write path instead of watching the read path.
- **Lead with relevance**, which only exists as a hard problem outside the coordinator model.
- **Cut from v0.1:** agent-to-agent messaging (a chat bus with a worse incumbent), multi-machine,
  predictive collision beyond declared write intent, and any CAS/artifact-store API.
- **Keep:** the event log, hook-driven read capture, git-derived change detection, the
  invalidation engine, the relevance engine with explanations, the context diff, decisions,
  and a minimal lease.

**Honest sizing:** thinner than `rollcall`. Its defensibility rests entirely on the
observe-don't-intermediate boundary, and if a provider ever ships first-party cross-session
coordination — which #76727 explicitly requests — the gap closes. That is a reason to build
it now and to say so in the README, not a reason to overstate it.

## 12. Name check

**`sincelast`** — the question the tool answers: *what changed since I last looked?*

Checked 2026-09-03: PyPI `/simple/sincelast/` → 404, npm → 404,
`github.com/jimmyjames177414/sincelast` → 404, 6 unrelated GitHub name matches.

Rejected: **`agent-coherence`** (PyPI 200, two GitHub repos, and it is the Token Coherence
paper's own implementation), `staleguard` (PyPI taken), `recheck` (PyPI + npm taken, 430
name matches), `coherency` (PyPI taken).
