<div align="center">
<img src="https://raw.githubusercontent.com/jimmyjames177414/sincelast/main/docs/banner.jpg" alt="jimmyjames177414" width="100%">

# sincelast

**Records what each agent read, then tells that agent which of its peers' changes actually
invalidate it, with the reason, the moment it acts on them.**

[![ci](https://github.com/jimmyjames177414/sincelast/actions/workflows/ci.yml/badge.svg)](https://github.com/jimmyjames177414/sincelast/actions/workflows/ci.yml)
[![license: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![python: 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

</div>

https://github.com/user-attachments/assets/04ac0b9e-ea50-4689-9dda-03c0761af985

<p align="center"><sub>76 seconds: Claude reads a price list, a script changes it to cents, and <code>sincelast</code> tells Claude in time to turn a $5000.00 checkout back into $50.00. Recorded with Claude Code (Haiku); the voices are computer-made.</sub></p>

One asymmetry makes this possible, and it is the whole architecture:

> Detecting a peer's *writes* needs no hooks: git already records them.
> Detecting your own *reads* does.

So a peer with no hook surface at all (Codex, a shell command, a colleague in an editor) is
still visible as a writer. And a `git checkout` that swaps the working tree out from under
every other session is caught even though hooks cannot see shell commands.

```bash
uvx --from "git+https://github.com/jimmyjames177414/sincelast" sincelast --demo diff
```

```
WHAT CHANGED SINCE YOU LAST ACTED

  HIGH    src/auth.ts
          you read this at 66c88a1; it is now 66ffb19 (changed by claude/payments)
  HIGH    src/config.ts
          you read this at d5990c0; it is now c3e4a30 (author unknown)
  MEDIUM  tests/auth.test.ts
          a test covering a file you read changed: you read src/auth.ts and claude/payments
          changed tests/auth.test.ts

  28 peer events suppressed as irrelevant

  DEGRADED
  - codex is a write-only peer: it publishes no hook surface, so its reads are invisible here
    and it cannot be warned about yours
```

`--demo` renders a bundled synthetic fixture and says so in a header the block above elides.
A writer is named only when it is a Claude Code session with these hooks on. A change by
Codex, a script or a person is reported all the same, as made by "an unattributed writer".
The line that matters most is `28 peer events suppressed as irrelevant`. Peers touch hundreds
of files an agent does not care about, and deciding which ones matter to *this* agent's active
work is the actual product. In a live run the number counts new files; changes to existing
files the agent never read are left out before the count.

## The gap this sits in

Running several coding agents against one repository is now ordinary, and coordinating them
is an open ticket on Anthropic's own tracker, filed with 30 days of measured data by someone
running 15-20 concurrent sessions against a single repo:

> "Heavy users who run **many independently-launched Claude Code sessions against one repo
> with one shared working tree** have **no first-party coordination story**."
> Source: [anthropics/claude-code#76727](https://github.com/anthropics/claude-code/issues/76727)

The same 30 days recorded 6,075 writes (44%) into the primary shared checkout and 4,010 (29%)
into a worktree by absolute path. Agents are demonstrably writing into trees other
agents are reading, which is the precondition for a stale read and the reason this is worth
building now.

That issue also records two constraints this project adopted on day one rather than
rediscovering. Key a write guard on the target path, never on the session's cwd: a cwd-keyed
gate would have wrongly denied all 4,010 correct absolute-path writes. And never treat
`session_id` as agent identity, because a subagent's hook payload carries its *parent's* id.

## How a stale read gets caught

```mermaid
flowchart TD
  R["PostToolUse hook<br/>Read · Grep · Glob"] --> D["record the dependency<br/>agent A read src/auth.ts at 66c88a1"]
  W["a peer writes the file<br/>Claude · Codex · a shell command · a human"] --> G["git sees new content<br/>no hook required"]
  D --> Q{"is it still the<br/>blob A read?"}
  G --> Q
  Q -->|unchanged| N["stay silent"]
  Q -->|changed| C["classify and explain<br/>HIGH · MEDIUM · suppressed"]
  C --> S["sincelast diff · sincelast check<br/>exit 2 needs attention · exit 3 could not see"]
```

The note does not stop the write. Claude Code runs the hook first and hands the note to the
agent together with the result of that tool call, so the agent corrects itself right after,
and a commit that needed no permission has already been made. To look before anything
happens, run `sincelast check`, for example in a pre-commit hook.

Every comparable system puts itself in the **write** path: agents obtain and commit state
through its API. `sincelast` watches the **read** path, through hooks the provider already
ships, and the shared state is your real git working tree, not an artifact store the agents
have to be re-plumbed into.

## What it is not, and who does those better

Read [NOVELTY.md](NOVELTY.md) before assuming this is new. Most of it is not.

- **Not cache coherence for agents.** That is
  [Token Coherence (arXiv:2603.15183)](https://arxiv.org/abs/2603.15183) and its shipping
  implementation [`agent-coherence`](https://github.com/Cohexa-ai/agent-coherence), which does
  MESI invalidation with measured 81-95% token savings. It is better than this at what it does.
- **Not shared memory.** [`claude-mem`](https://github.com/thedotmack/claude-mem) (93,095★) and
  [`mem0`](https://github.com/mem0ai/mem0) (64,661★) do that.
- **Not merge-conflict prediction.** [`clash`](https://github.com/clash-sh/clash) simulates
  merges. This does not.
- **Not an orchestrator, a lock server, or a chat bus.**

The narrow thing it does that those do not: invalidation driven by observed reads, for agents
it did not launch, over a real git working tree. `agent-coherence`'s own documentation is where
that boundary is checkable: it "does not passively observe", its Claude Code support "requires
pre-configuration in the MCP client's config file", and it "cannot retroactively guard agents
already running."

## Honesty is enforced by the types, not promised

- Every classification states its reason. An `Invalidation` without one is rejected by the
  type. A severity with no explanation is a horoscope, and one confident false alarm teaches an
  agent to ignore every warning after it.
- **`UNVERIFIED` is not a pass.** A check that could not see exits `3`, never `0`. A
  `sincelast check` in a pre-commit hook fails when it is blind. Otherwise the one situation
  you installed it for, hooks silently not firing, would look identical to all-clear. The same
  goes for an agent that opened files of the repository with `cat`: only the `Read`, `Grep` and
  `Glob` tools are tracked, so `check` says what it did not see and exits `3`. With an agent
  that likes the shell you will see that often.
- **A read counts for two hours.** When no agent has read or written anything here for that
  long, `check` says `NOTHING TO COMPARE` and exits `0`, so your own commit the next day goes
  through. Hooks that stopped firing since would look the same; `doctor` tells them apart.
  When an agent is still at work and a file it read before that has changed since, `check`
  names the file and exits `3`.
- **An agent's own edit is left out only when it is proven.** The file must have held what that
  agent last read or wrote just before the edit. Writing over a change it never read is
  reported until it reads the file again, and so are its changes through the shell.
- `doctor` proves hooks fire by observing a real event, not by reading config text, because
  hook failure is silent in at least four ways, all verified on a real machine.
- **v0.1 tracks whole files**, and says so in every invalidation it raises. Symbol-level
  tracking is v0.2 and is not claimed anywhere.

## Codex is a write-only peer

| Provider | Its reads | Its writes |
|---|:--:|:--:|
| **Claude Code** | ✅ hooks | ✅ |
| **Codex** | ❌ no hook surface | ✅ via git |
| Gemini / Copilot / OpenCode | ❌ | ✅ via git |

`sincelast` can tell Claude that Codex changed something, and can never warn Codex that Claude
did, nor name Codex as the one who did it. That is a headline limitation.

## Install

Nothing here is published to a package index. Install it straight from git:

```bash
uv tool install git+https://github.com/jimmyjames177414/sincelast
sincelast install
sincelast doctor
```

After an update, run `sincelast install` again and replace the old entries in your settings.
`doctor` says so when they do not cover what the new version needs.

`uvx` is enough to look at the demo, not for this: the hooks call `sincelast`, so the command
has to stay on your `PATH`.

Python 3.10+, zero required dependencies. The store is stdlib `sqlite3` under
`$XDG_STATE_HOME/sincelast` (`LOCALAPPDATA` on Windows), created `0700`. `sincelast reset`
deletes it. For a checkout you can hack on, see [CONTRIBUTING.md](CONTRIBUTING.md).

Installation is deliberately not silent. `install` prints the hook settings and never
writes your `settings.json`; you paste them; `doctor` proves they fire. That sequence exists
because hooks fail quietly: they do not run in an untrusted directory, the trust dialog is
skipped entirely under `claude -p`, a settings file that fails validation is ignored without
an error, and a tool-matching hook registered with `matcher: "*"` was observed producing
nothing across hundreds of tool calls while other hooks in the same file fired.

## Commands

```bash
sincelast diff       # what changed that matters to me
sincelast check      # is it safe to act now?
sincelast status     # agents, dependencies, intents here
sincelast doctor     # are the hooks actually firing?
sincelast decisions  # the decision ledger
sincelast lease      # time-bounded exclusive claims
sincelast events     # the append-only log
sincelast export --format rollcall
```

| Exit code | Meaning |
|---:|---|
| `0` | Nothing you read has changed underneath you, or `NOTHING TO COMPARE` |
| `2` | Findings: something you read has changed and it matters |
| `3` | `UNVERIFIED`. The check could not see, so it refuses to report all-clear |

## Works with `rollcall`, depends on neither

[`rollcall`](https://github.com/jimmyjames177414/rollcall) answers *"what are all my agents
doing?"* by observing **processes**. `sincelast` answers *"what changed underneath me?"* by
observing **tool calls**.

Neither can see what the other sees. Measured while five in-process agents built this repo:
they were working in it, zero OS processes had that working directory, and
`claude agents --json` listed none of them. Every read and write they made was still visible at
the hook layer.

`sincelast export --format rollcall` emits `rollcall`'s own `ActivityEvent` shape, which
`rollcall` declares and never populates. The boundary is a file format in one direction:
neither project depends on the other, and neither appears in the other's `pyproject.toml`.

## Read next

- [NOVELTY.md](NOVELTY.md): the prior-art gate. It renamed this project and cut the central
  metaphor, and lists what competitors do better.
- [COHERENCE-THESIS.md](COHERENCE-THESIS.md): the definitions, the four conflict types that
  look alike and are not, and what would prove the thesis wrong.
- [AGENTSCOPE-INTEGRATION-NOTES.md](AGENTSCOPE-INTEGRATION-NOTES.md): why there is no runtime
  dependency in either direction.
- [docs/relevance.md](docs/relevance.md): how a change is classified, and when it is suppressed.
- [docs/store.md](docs/store.md) · [docs/providers.md](docs/providers.md) ·
  [docs/cli.md](docs/cli.md) · [SECURITY.md](SECURITY.md)

## When not to use this

One agent at a time cannot go stale against itself. This earns its place when several agents
share one repository, and not before. If a provider ever ships first-party cross-session
coordination, which #76727 explicitly asks for, the gap this fills closes. That is a reason to
say so here rather than to overstate it.

---

<div align="center">
<img src="https://raw.githubusercontent.com/jimmyjames177414/sincelast/main/docs/avatar.png" width="80" alt="jimmyjames177414">

**[@jimmyjames177414](https://github.com/jimmyjames177414)** · Apache-2.0
</div>
