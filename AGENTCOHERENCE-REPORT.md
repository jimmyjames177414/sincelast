# sincelast — project report

Working name was **AgentCoherence**. The novelty gate renamed it and replaced its central
metaphor, both on evidence. Everything below was verified by running it, not taken from an
implementation agent's report.

---

## One-sentence pitch

Tell a coding agent what changed underneath it — and only what matters to it — before it acts.

## Problem

Several coding agents work one repository at once. One reads a file and reasons about it;
another edits it; the first continues from an understanding that is no longer true. Git
merges cleanly, the result compiles, and the work is wrong.

This is an open ticket on Anthropic's own tracker, filed with 30 days of measured data by a
user running 15–20 concurrent sessions against one repository and ~20 worktrees:

> "Heavy users who run **many independently-launched Claude Code sessions against one repo
> with one shared working tree** have **no first-party coordination story**. The only real
> primitive is a `PreToolUse` `deny` hook — a build-it-yourself kit — and that kit has silent
> holes."
> — [anthropics/claude-code#76727](https://github.com/anthropics/claude-code/issues/76727), open

That issue also supplied two constraints adopted from day one rather than rediscovered: key
guards on the **write's target path, not the session's cwd** (29% of measured writes went into
a worktree by absolute path), and **a subagent's hook payload carries its parent's
`session_id`**, so a session-keyed registry silently merges an agent with its own children.

## Cache-coherence analogy — cited, not claimed

The analogy is prior art. **[Token Coherence, arXiv:2603.15183](https://arxiv.org/abs/2603.15183)**
adapts MESI cache protocols to multi-agent LLM systems with ~12-token invalidation signals and
measured 81–95% token savings, and ships as
**[`Cohexa-ai/agent-coherence`](https://github.com/Cohexa-ai/agent-coherence)** (PyPI
`agent-coherence` v0.14.0). Any pitch of the form "cache coherence for AI agents" describes
that work. This project does not use the framing and says so in NOVELTY.md.

## Relationship to `rollcall`

Complementary, with **no runtime dependency in either direction** and neither in the other's
`pyproject.toml`.

`rollcall` observes **processes** — it answers *"what are all my agents doing?"*.
`sincelast` observes **tool calls** — it answers *"what changed underneath me?"*.

Measured while five in-process agents built this repository: they were working in
`/mnt/c/_repos/sincelast`, **zero OS processes had that working directory**, and
`claude agents --json` listed six sessions, none of them there. Both of `rollcall`'s discovery
sources are blind to in-process subagents by construction; every read and write those agents
made was visible at the hook layer. Neither tool can see what the other sees, and merging them
would not fix that — it is a property of the data sources.

`sincelast export --format rollcall` emits `rollcall`'s own `ActivityEvent` shape, a type
`rollcall` declares, ships a schema and deserialiser for, and never populates.

## Exact differentiation

> **Every system surveyed requires the agent to obtain its state through that system.
> `sincelast` observes what the agent already did, through the provider's own hooks, and the
> shared state is the developer's real git working tree.**

Verifiable in `agent-coherence`'s own documentation: agents must call `store.get()` /
`write_cas()`, it "does not passively observe", files are "opaque byte sequences" with "no
awareness of source code structure, symbols, or git", and its Claude support "cannot
retroactively guard agents already running."

Four consequences that do not arise in the coordinator model:

1. **Reads are the unit, not writes.** Every coherence system found invalidates *writers*. The
   failure in #76727 is a *reader* continuing from a stale understanding, before any write.
2. **No coordinator can be in the write path**, because the write path is the `Edit` tool and
   the shell. Coherence is reconstructed from git after the fact, not enforced before it.
3. **Relevance filtering is the product.** With a coordinator every peer write to a held
   artifact is relevant by construction. Here peers touch hundreds of files this agent never
   looked at.
4. **Providers participate asymmetrically**, and it is declared rather than smoothed over.

## Architecture

```
provider hooks ──▶ providers/   payload → Event          (capture = enrich ∘ translate)
git ─────────────▶ gitscan/     revisions, changes, roots
                   core/        append-only SQLite store, projections, liveness
                   relevance/   classify, collide, decide, lease   (pure)
                   cli/         check, diff, doctor, export
```

Python 3.10+, **zero required dependencies**, stdlib `sqlite3`, no daemon. Hooks write
directly; the CLI reads. A daemon is one more thing that can be silently dead.

**The asymmetry the whole design rests on:** detecting a peer's writes needs no hooks, because
git records them without anyone's cooperation. Detecting your own reads does.

## Coherence states

`CURRENT` · `STALE` · `CONTESTED` · `UNKNOWN`.

Two of the six proposed states were dropped with reasons: `OWNED` is a property of a lease,
not of a dependency, and mixing orthogonal axes into one enum is a mistake `rollcall` had
already made and corrected; `INVALID` is not separable from `STALE` by any evidence available
here, and two words for one observable state invites the UI to imply a distinction it cannot
support.

## Provider support

| Provider | Reads | Writes | Notes |
|---|:--:|:--:|---|
| Claude Code | ✅ hooks | ✅ | Full participant |
| Codex | ❌ | ✅ via git | **Write-only peer** — no hook surface exists |
| Gemini / Copilot / OpenCode | ❌ | ✅ via git | Same, declared |

**Codex can be reported as a writer and can never be warned as a reader.** Headline
limitation, in the README.

## Observation → invalidation lifecycle

`PostToolUse(Read|Grep|Glob)` → `capture()` → `Event(OBSERVE)` with a content hash → store.
Peer change detected from git → `classify(observation, change)` → `Invalidation` with a signal
and a mandatory prose reason → `build_check` orders, upgrades on write intent, filters by
floor, caps → `PreToolUse` emits `hookSpecificOutput.additionalContext`.

Three silences that matter, each tested: an observation made *after* a change is not stale;
hash equality not edit count, so a file edited and reverted is current; an agent never
invalidates itself, compared on a key that includes `agent_id` so a subagent is not folded
into its parent.

## Relevance engine

Deterministic and explainable. Every classification carries a `RelevanceSignal` and prose a
human can check — the `Invalidation` type rejects an empty reason. Purity is enforced by an
AST import-allowlist and banned-call test, verified by injecting a clock call and watching it
fire.

**v0.1 is file-level and says so in every invalidation it raises.** A same-resource change is
HIGH with the caveat *"v0.1 tracks whole files, so this may be a change to a part of the file
you did not rely on"*. The original spec called for MEDIUM in the same-file-different-symbol
case; the relevance layer showed that is not implementable, because *detecting* that case is
symbol tracking. Manufacturing a MEDIUM would attach a confident narrowing to a guess.

## Security and privacy

Local only; no network, telemetry, or account. Store `0700`, database `0600`, under
`$XDG_STATE_HOME/sincelast`. **Hashes only — never file contents.** Session titles and, if
enabled, prompt text; never transcripts. Secrets redacted from any captured command string.
Every git call carries `--no-optional-locks`, enforced by a runtime allowlist and a test that
proves a real scan leaves `.git/index` byte-identical — with its own control asserting a plain
`git status` *does* move the index, so the test cannot pass by provoking nothing.

## Testing results

**839 tests passing**, `ruff` clean, `mypy --strict` clean across 34 source files. 8,629 lines
of source, 8,914 of tests, 2,341 of documentation.

Real git repositories in `tmp_path` throughout — a change detector cannot be tested against
mocks. Store concurrency verified with real `multiprocessing`, not threads, with a negative
probe for each mechanism.

## Dogfood results

All acceptance scenarios run against real git repositories with real hook payloads:

| Scenario | Result |
|---|---|
| S1 stale read | **pass** — real hashes, HIGH, `check` exit 2 |
| S2 predicted write collision | **pass** — before either write landed |
| S3 peer `git checkout` swaps the tree | **pass** — via git alone; hooks cannot see shell commands |
| Change to an unread file | **pass** — produces nothing |
| Duplicate hook delivery | **pass** — deduped to one observation |
| Subagent vs parent | **pass** — distinct despite shared `session_id` |
| `PreToolUse` injection | **pass** — well-formed, `permissionDecision: allow`, no wrapper |
| `doctor` | **pass** — reports FIRING / partial / NOT FIRING / NOT INSTALLED, exit 2 when unproven |
| S4 decision conflict | **pass** — fires from the prompt with no flag, names scope and contradiction |
| S5 lease contention | **pass** — reports holder, fencing token and expiry, exit 2 |

## Known limitations

- **Codex and other providers are write-only peers.** Their reads are invisible.
- **File-level, not symbol-level.** v0.2.
- **Shell writes bypass hooks** for attribution; git still detects the change, with `by=None`.
- **Hooks do not run in an untrusted directory**, and `claude -p` skips the trust dialog, so
  installation cannot be silent. `doctor` exists for this.
- **It cannot guarantee coherence** and does not claim to.
- **`compute_check` reads the full event log for the repository on the hook critical path**,
  to reach the decision ledger and the last prompt. It is bounded by the watchdog, but it is
  real work in the hot path and wants an index or a bounded window before this sees volume.
  Recorded rather than fixed, because the right shape depends on measured volume.
- **Lease liveness is log-based, not process-based.** Passing `is_alive` to the state
  projection would be wrong today: a lease taken through the CLI carries the pid of a process
  that has already exited, so every lease would vanish the instant it was created. The hook
  path has a real pid and could do better, which is where the exclusive-resource scenario
  actually lives.

## Recommended v0.2

1. **Symbol-level tracking** — the single highest-value change, turning "same file" into "same
   function". One language via tree-sitter, rest declared unsupported.
2. A read surface for one more provider, to stop it being a write-only peer.
3. `--watch` mode.
4. Windows verification of the store, paths and hook entry point.

## Recommended launch demo

The `PreToolUse` injection, in one terminal: an agent about to edit a file it read, receiving
*"1 of your reads may be stale before this edit"* with the file and both revisions — with no
wrapper, no orchestrator, and the agent launched normally.

## Five honest launch headlines

1. "Your agent read that file four minutes ago. Another agent has changed it since."
2. "Cache coherence for coding agents already exists. This is the part it doesn't do: reads."
3. "Anthropic's tracker has an open issue for this. Here's a partial answer."
4. "Detecting what a peer wrote needs no hooks. Detecting what you read does."
5. "Codex can't be warned. It can still be reported. That asymmetry is in the README."

## Overall score

| Dimension | Score | Why |
|---|:--:|---|
| Novelty | 6/10 | The metaphor and the mechanism are prior art; the *setting* — observed reads, agents you did not launch, a real working tree — is not |
| Usefulness | 7/10 | Solves a documented, measured problem; useless with one agent, and says so |
| Technical depth | 8/10 | Cross-process store with verified ordering, idempotency and crash atomicity; pure relevance engine; four-way read-only enforcement |
| Reliability | 7/10 | 816 tests, mutation-checked; but hook capture depends on undocumented provider surfaces that can change |
| Differentiation | 8/10 | One sentence no incumbent can say, verifiable in their own docs |
| Adoption potential | 5/10 | Narrow audience, install friction that cannot be removed, and a first-party fix would close the gap |

**Honest summary.** Thinner than `rollcall`, and its defensibility rests entirely on the
observe-don't-intermediate boundary. If a provider ships first-party cross-session
coordination — which #76727 explicitly requests — the gap closes. That is a reason to build it
now and say so in the README, not a reason to overstate it.

## What this build actually taught

Not one significant defect was found by a test going red. Every one came from running the real
thing, or from one agent reading another's code:

- A **shared idempotency key** collapsed silently three times, and the symptom was never "a
  duplicate": a missing CHANGE, then a *complete* read swallowed by an incomplete one that
  arrived first, then seven of eight lease acquisitions vanishing while their callers were told
  "acquired". The generalisable test is not "is this key unique" — it looks unique in every
  fixture that does not express the collision — but **"what else can exist for this same
  identifier, and could it arrive first?"**
- A **fact stored in two places is a defect with a delay**: two action classifiers (a `grep`
  triggered a full coherence check while `git checkout` triggered nothing), two collapse rules
  (compaction destroyed rows the query considered distinct), two capability tables in the
  sibling project. Each copy looked correct alone. Every fix was to delete one, not reconcile.
- **A mutation check proves nothing unless the mutation is confirmed to have changed
  behaviour.** One agent nearly reported a no-op edit as a passing guard. The rule has a
  direction: a mutation that makes a test *fail* is self-validating; one that leaves tests
  passing has two indistinguishable explanations.
- **Five specification errors of mine** were caught by agents rather than by me, including a
  signal named "strongest" and made unreachable, a severity rule that was not implementable,
  and a parameter added and never forwarded — which shipped green at 715 tests.
