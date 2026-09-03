# Contributing

## Setup

```bash
git clone https://github.com/jimmyjames177414/sincelast
cd sincelast
uv venv && uv pip install -e ".[dev]"
uv run pytest
```

Checks that must pass:

```bash
uv run ruff format --check .
uv run ruff check .
uv run python -m mypy --strict src/sincelast
uv run pytest
```

## The rules that matter here

Most of this is an ordinary Python project. Five things are not negotiable, because they are
what the project *is*:

1. **Observe, never intermediate.** Agents are launched normally and never route state
   through this library. The moment a contribution requires an agent to call us to read a
   file, we have become the thing we exist not to be — and a better version of it already
   ships as `agent-coherence`.
2. **Read-only on the repository.** No git subcommand that writes, ever. Every call goes
   through `gitscan.gitcmd` with `--no-optional-locks`, enforced by a runtime allowlist and
   `tests/test_readonly_guarantee.py`.
3. **Every classification explains itself.** An `Invalidation` without a `reason` is
   rejected by the model. A severity with no explanation is a horoscope, and one confident
   false alarm teaches agents to ignore the tool permanently.
4. **Never block an agent on our own failure.** Hook code exits 0 silently on any internal
   error, and never exceeds `config.timeout_s`.
5. **No fabricated capability.** Codex has no read surface; it is declared a write-only peer
   rather than approximated.

## Adding a provider

`src/sincelast/providers/` has a `hookspec.py`, a working `claude.py`, and `codex.py` which
honestly declares what it cannot do. To add one:

1. Map its events onto `EventKind`. If it cannot report reads, say so — a provider that is
   only a writer is still worth supporting and is the common case.
2. Add captured, synthetic, redacted fixtures under `tests/fixtures/hooks/`.
3. Make sure identity includes whatever distinguishes a subagent from its parent.

## Good first issues

- **Symbol-level tracking (v0.2).** The single highest-value change: it turns "same file"
  into "same function", which is the difference between a useful warning and a noisy one.
  Start with one language via tree-sitter and declare the rest unsupported.
- **A read surface for another provider.** If Gemini CLI or OpenCode expose tool events,
  they stop being write-only peers.
- **Better test-file mapping.** The current `src/x.ts ↔ x.test.ts` rule is deliberately
  conservative and misses real project layouts.
- **A `--watch` mode** that prints invalidations as they arrive.
- **Windows verification.** The store, the paths and the hook entry point need a real run.

## What will be turned down

- A CAS or artifact-store API agents must call. That is `agent-coherence`, it is better at
  it, and it is cited in NOVELTY.md.
- Agent-to-agent chat. Messaging is not the product and has better incumbents.
- Propagating transcripts or model output between agents.
- Anything that denies a tool call by default.
- A relevance rule that cannot state its reason in one sentence.

## Style

`ruff` for lint and format; `mypy --strict` passes. Comments explain *why*. Tests use the
builders in `tests/conftest.py`; git behaviour is tested against real repositories built in
`tmp_path`, never mocks.
