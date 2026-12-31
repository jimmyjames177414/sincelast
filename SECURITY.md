# Security

## Reporting

Open a [private security advisory](https://github.com/jimmyjames177414/sincelast/security/advisories/new).
Please do not open a public issue for a vulnerability.

## What sincelast stores, and where

The event log lives in `$SINCELAST_HOME`, else `$XDG_STATE_HOME/sincelast`, else
`~/.local/state/sincelast` (`%LOCALAPPDATA%\sincelast` on Windows), created `0700`.

| Recorded | Not recorded |
|---|---|
| Repository roots and repo-relative file paths | File contents (hashes only) |
| Branch names, commit and content hashes | Diffs or code |
| Agent provider, session id, pid, start time | Transcripts or model output |
| Tool names and tool-use ids | Tool arguments beyond the target path |
| The user's prompt text, *if* `capture_task_text` is on | Anything from outside a git repository |

`sincelast reset` deletes the store. `sincelast events --json` prints exactly what is held,
so the claim above is auditable rather than a promise.

## What it never does

- Never writes to a repository. Every git call carries `--no-optional-locks`, because it runs
  beside live agents and index-lock contention would make it harmful rather than slow.
  Enforced by a runtime allowlist and a test, not by intent.
- Never propagates transcripts between agents. Peers exchange normalised operational facts,
  never conversation: a path, a revision, a relevance level. Dumping one agent's context into
  another wastes context, leaks prompts and propagates hallucinations.
- Never sends anything anywhere. No network, no telemetry, no account, no update check.
- Never blocks an agent on its own failure. A hook that cannot reach the store exits 0
  silently. A crashed coherence tool must not stop work.
- Never denies by default. It warns through `additionalContext` and sends no
  `permissionDecision`, so Claude Code asks you for permission exactly as it would without
  it. It is an observer.

## Secrets

Any captured command string is redacted before it can reach the store: credential-shaped
flags and their values, `KEY=value` assignments, inline URL credentials, and the literal
shapes of GitHub, OpenAI/Anthropic, AWS and Slack tokens and JWTs.

Prompt text is the sharpest exposure, which is why `capture_task_text` exists and why the
store is `0700`. If you work on something you would not want recorded locally, turn it off.

## Threat model, honestly

`sincelast` runs with your privileges and reads your own agents' tool calls. It is not a
sandbox and not a security control. The realistic risks it manages are accidental disclosure
(a store or a bug report containing a path or a prompt) and accidental interference with a
running agent. Both are addressed above.

It does not defend against a hostile local user, who already has everything it reads. It
also cannot guarantee coherence: agents that write through the shell bypass hooks, and
providers without a hook surface are invisible as readers. Those are stated in the README,
not hidden here.
