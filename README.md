<div align="center">
<img src="https://raw.githubusercontent.com/jimmyjames177414/sincelast/main/docs/banner.jpg" alt="jimmyjames177414" width="100%">

# sincelast

**Your agent read that file four minutes ago. Another agent has changed it since.**
</div>

## WHAT IS THIS?

Several coding agents work one repository at once. One reads a file and reasons about it;
another edits it; the first keeps going from an understanding that is no longer true.

`sincelast` records what each agent read, watches the repository for changes, and tells an
agent **only the changes that matter to it** — before it acts, with the reason.

```bash
sincelast diff
```

```
WHAT CHANGED SINCE YOU LAST ACTED

  HIGH    src/auth.ts
          you read this at 059ac9a3 and codex/payments changed it to 9d88b833

  28 peer events suppressed as irrelevant
```

## WHY DOES IT EXIST?

Because this is an open ticket on Anthropic's own tracker, filed with 30 days of measured
data by someone running 15–20 concurrent sessions against one repository:

> "Heavy users who run **many independently-launched Claude Code sessions against one repo
> with one shared working tree** have **no first-party coordination story**."
> — [anthropics/claude-code#76727](https://github.com/anthropics/claude-code/issues/76727)

## THE ONE THING IT DOES DIFFERENTLY

Every comparable system puts itself in the **write** path: agents obtain and commit state
through its API. `sincelast` watches the **read** path, through hooks the provider already
ships, and the shared state is your real git working tree.

That is possible because of one asymmetry, which is the whole architecture:

> **Detecting a peer's writes needs no hooks — git already records them.
> Detecting your own reads does.**

So a peer with no hook surface at all — Codex, a shell command, a colleague in an editor —
is still visible as a writer. And a `git checkout` that swaps the working tree out from under
every other session is detected even though **hooks cannot see shell commands.**

## WHAT IT IS NOT

Read [NOVELTY.md](NOVELTY.md) before assuming this is new. Most of it is not.

- **Not cache coherence for agents.** That is
  [Token Coherence (arXiv:2603.15183)](https://arxiv.org/abs/2603.15183) and its shipping
  implementation [`agent-coherence`](https://github.com/Cohexa-ai/agent-coherence), which does
  MESI invalidation with measured 81–95% token savings. It is better than this at what it does.
- **Not shared memory.** [`claude-mem`](https://github.com/thedotmack/claude-mem) (93,095★) and
  [`mem0`](https://github.com/mem0ai/mem0) (64,661★) do that.
- **Not merge-conflict prediction.** [`clash`](https://github.com/clash-sh/clash) simulates
  merges. This does not.
- **Not an orchestrator, a lock server, or a chat bus.**

The narrow thing it does that those do not: **invalidation driven by observed reads, for
agents it did not launch, over a real git working tree.**

## HONESTY IS ENFORCED, NOT PROMISED

- **Every classification states its reason.** An `Invalidation` without one is rejected by the
  type. A severity with no explanation is a horoscope, and one confident false alarm teaches an
  agent to ignore every warning after it.
- **`UNVERIFIED` is not a pass.** A check that could not see exits `3`, never `0`. A
  `sincelast check` in a pre-commit hook fails when it is blind.
- **`doctor` proves hooks fire** by observing a real event, not by reading config text —
  because hook failure is silent in at least four ways, all verified on a real machine.
- **v0.1 tracks whole files**, and says so in every invalidation it raises. Symbol-level
  tracking is v0.2 and is not claimed anywhere.

## PROVIDER SUPPORT, AND AN HONEST ASYMMETRY

| Provider | Its reads | Its writes |
|---|:--:|:--:|
| **Claude Code** | ✅ hooks | ✅ |
| **Codex** | ❌ no hook surface | ✅ via git |
| Gemini / Copilot / OpenCode | ❌ | ✅ via git |

**Codex is a write-only peer.** `sincelast` can tell Claude that Codex changed something, and
can never warn Codex that Claude did. That is a headline limitation, not a footnote.

## INSTALL

```bash
uvx sincelast install    # prints what to add; never writes your settings
sincelast doctor         # proves the hooks actually fire
```

Python 3.10+, **zero required dependencies**. The store is stdlib `sqlite3` under
`$XDG_STATE_HOME/sincelast`, created `0700`. `sincelast reset` deletes it.

**Installation is not silent, deliberately.** Hooks do not run in an untrusted directory, the
trust dialog is skipped entirely under `claude -p`, a settings file that fails validation is
ignored without an error, and a tool-matching hook registered with `matcher: "*"` was observed
producing nothing across hundreds of tool calls while other hooks in the same file fired.
`install` prints; you paste; `doctor` proves.

## COMMANDS

```bash
sincelast diff       # what changed that matters to me
sincelast check      # is it safe to act now?      exit 2 = attention, 3 = could not see
sincelast status     # agents, dependencies, intents here
sincelast doctor     # are the hooks actually firing?
sincelast decisions  # the decision ledger
sincelast lease      # time-bounded exclusive claims
sincelast events     # the append-only log
sincelast export --format rollcall
```

## WORKS WITH `rollcall`, DEPENDS ON NEITHER

[`rollcall`](https://github.com/jimmyjames177414/rollcall) answers *"what are all my agents
doing?"* — it observes **processes**. `sincelast` answers *"what changed underneath me?"* — it
observes **tool calls**.

Neither can see what the other sees. Measured while five in-process agents built this repo:
they were working in it, **zero OS processes had that working directory**, and
`claude agents --json` listed none of them — yet every read and write they made was visible at
the hook layer.

`sincelast export --format rollcall` emits `rollcall`'s own `ActivityEvent` shape, which
`rollcall` declares and never populates. **Neither project depends on the other**, and neither
appears in the other's `pyproject.toml`.

## READ NEXT

- [NOVELTY.md](NOVELTY.md) — the prior-art gate. It renamed this project and cut the central
  metaphor, and lists what competitors do better.
- [COHERENCE-THESIS.md](COHERENCE-THESIS.md) — the definitions, the four conflict types that
  look alike and are not, and what would prove the thesis wrong.
- [AGENTSCOPE-INTEGRATION-NOTES.md](AGENTSCOPE-INTEGRATION-NOTES.md) — why there is no runtime
  dependency in either direction.
- [docs/relevance.md](docs/relevance.md) · [docs/store.md](docs/store.md) ·
  [docs/providers.md](docs/providers.md) · [SECURITY.md](SECURITY.md)

## WHEN NOT TO USE THIS

One agent at a time cannot go stale against itself. This earns its place when several agents
share one repository, and not before.

---

<div align="center">
<img src="https://raw.githubusercontent.com/jimmyjames177414/sincelast/main/docs/avatar.png" width="80" alt="jimmyjames177414">

**[@jimmyjames177414](https://github.com/jimmyjames177414)** · Apache-2.0
</div>
