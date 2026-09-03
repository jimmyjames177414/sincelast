"""The hook entry point. The most safety-critical code in this project.

This runs inside a live agent's ``PreToolUse`` and ``PostToolUse`` path, which imposes four
rules that outrank every other consideration here.

**Never block the agent by accident.** Every failure -- a corrupt store, a malformed
payload, an unimplemented layer, an exception nobody predicted -- exits 0 with no output. A
crashed coherence tool must not stop an agent from working. That is why the body of ``main``
is wrapped and why nothing here is allowed to propagate.

**Never exceed the timeout.** ``Config.timeout_s`` is a hard ceiling on the agent's critical
path, enforced with a watchdog rather than trusted: the work runs on a daemon thread and the
main thread emits only if that thread finished inside the budget. A hook that hangs is worse
than a hook that says nothing, because the agent waits for it.

**Default to allow.** This is an observer, not a gate. ``permissionDecision`` is always
``"allow"`` and the warning travels in ``additionalContext``. Denying an action on evidence
this indirect would be the fastest possible way to get the tool uninstalled.

**Emit well-formed output or none at all.** A bare ``{"permissionDecision": "deny"}`` with
no ``hookSpecificOutput`` wrapper silently no-ops -- reported in anthropics/claude-code#76727
-- so a malformed emission is indistinguishable from no protection at all. The wrapper is
built from constants below, never assembled from payload data.
"""

from __future__ import annotations

import contextlib
import json
import sys
import threading
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import IO, Any

from ..config import Config
from ..model import ActionKind, CoherenceCheck, Relevance
from .render import render_injection

__all__ = [
    "action_for_payload",
    "compute_check",
    "floor_relevance",
    "injection_json",
    "main",
    "run",
]

HOOK_EVENT_PRETOOLUSE = "PreToolUse"
PERMISSION_ALLOW = "allow"

_EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "Update"}

# Ordered: the first phrase found in a shell command wins, so "git commit" is not read as a
# generic write. Matched case-insensitively against the command string, which is classified
# and then discarded -- a command string can carry a secret and none of it is ever emitted.
_COMMAND_ACTIONS: tuple[tuple[str, ActionKind], ...] = (
    ("git commit", ActionKind.COMMIT),
    ("git merge", ActionKind.MERGE),
    ("git rebase", ActionKind.MERGE),
    ("git cherry-pick", ActionKind.MERGE),
    ("git revert", ActionKind.MERGE),
    ("terraform apply", ActionKind.DEPLOY),
    ("terraform destroy", ActionKind.DEPLOY),
    ("kubectl apply", ActionKind.DEPLOY),
    ("helm upgrade", ActionKind.DEPLOY),
    ("migrate", ActionKind.MIGRATE),
    ("alembic upgrade", ActionKind.MIGRATE),
    ("flyway", ActionKind.MIGRATE),
    ("rm -rf", ActionKind.DELETE),
    ("git clean", ActionKind.DELETE),
    ("drop table", ActionKind.DELETE),
)


def action_for_payload(payload: dict[str, Any]) -> ActionKind | None:
    """The consequential action this tool call represents, or None.

    Deliberately not every tool call. ``PreToolUse`` sits in the agent's critical path, and
    a check that ran on every read would tax the thing it is trying to protect; volume is
    also the fastest way to make a warning invisible.
    """
    tool = str(payload.get("tool_name") or "")
    if tool in _EDIT_TOOLS:
        return ActionKind.EDIT
    if tool != "Bash":
        return None
    tool_input = payload.get("tool_input")
    command = str((tool_input or {}).get("command", "")) if isinstance(tool_input, dict) else ""
    lowered = command.lower()
    for phrase, action in _COMMAND_ACTIONS:
        if phrase in lowered:
            return action
    return None


def floor_relevance(config: Config) -> Relevance:
    """``min_relevance_to_report`` is a plain string in config, so it can be wrong.

    A bad value must not decide whether an agent is warned, so it falls back to the
    documented default rather than raising in the hook path.
    """
    try:
        return Relevance(config.min_relevance_to_report)
    except ValueError:
        return Relevance.MEDIUM


def injection_json(context: str) -> str:
    """The one output shape this program is allowed to print.

    Built from constants so it cannot be deformed by payload data. ``hookEventName`` is
    hard-coded rather than echoed for the same reason.
    """
    return json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": HOOK_EVENT_PRETOOLUSE,
                "permissionDecision": PERMISSION_ALLOW,
                "additionalContext": context,
            }
        },
        ensure_ascii=True,
    )


def compute_check(
    config: Config,
    payload: dict[str, Any],
    action: ActionKind,
    *,
    now: datetime | None = None,
) -> CoherenceCheck | None:
    """Ask the other layers whether this agent's reads still hold. None when they cannot say.

    Imported lazily and on every call: at module-import time the other layers may not be
    installed, may be mid-upgrade, or may raise. Nothing above this line depends on them, so
    ``--help`` and every rendering path work regardless.
    """
    from .. import core, gitscan, providers, relevance

    identity = providers.identity_from_payload(payload)
    if identity is None:
        return None
    cwd = str(payload.get("cwd") or "")
    repo_root = gitscan.repo_root_for(cwd) or cwd
    if not repo_root:
        return None

    moment = now or datetime.now(timezone.utc)
    store = core.open_store(config)
    try:
        observations = store.observations(
            identity.key, repo_root=repo_root, since_s=config.dependency_ttl_s
        )
        known = {o.resource.path: o.revision for o in observations}
        changes = gitscan.changes_since(config, repo_root, known)

        invalidations = []
        for change in changes:
            for observation in observations:
                found = relevance.classify(observation, change)
                if found is not None:
                    invalidations.append(found)
                    break

        intents = store.write_intents(repo_root=repo_root)
        conflicts = relevance.detect_collisions(intents, moment)
        return relevance.build_check(
            agent=identity,
            action=action,
            invalidations=invalidations,
            conflicts=conflicts,
            considered=len(changes),
            now=moment,
            intents=intents,
            max_shown=config.max_invalidations_shown,
            min_relevance=floor_relevance(config),
        )
    finally:
        # Closing must not resurrect a failure the caller already decided to swallow.
        with contextlib.suppress(Exception):
            store.close()


def _record(config: Config, payload: dict[str, Any]) -> None:
    """Translate and append. Best effort: a store that will not take the write is a reason
    to say nothing, never a reason to fail the tool call."""
    from .. import core, providers

    events = providers.translate_hook(config, payload)
    if not events:
        return
    store = core.open_store(config)
    try:
        store.append(events)
    finally:
        with contextlib.suppress(Exception):
            store.close()


def _work(payload_text: str, out: list[str], config: Config | None) -> None:
    """The whole job, on a watchdog thread. Appends at most one line to ``out``.

    Writing into a list rather than to stdout is what makes the deadline safe: if this
    thread overruns, the main thread has already returned and nothing here can interleave
    with, or arrive after, the agent's own output.
    """
    try:
        payload = json.loads(payload_text)
    except Exception:  # a payload we cannot parse is a payload we ignore
        return
    if not isinstance(payload, dict):
        return

    cfg = config or Config()

    # Capture is best effort. A store that will not take the write is a reason to say
    # nothing, never a reason to fail the tool call.
    with contextlib.suppress(Exception):
        _record(cfg, payload)

    if str(payload.get("hook_event_name") or "") != HOOK_EVENT_PRETOOLUSE:
        return
    action = action_for_payload(payload)
    if action is None or action.value not in cfg.check_on_actions:
        return

    try:
        check = compute_check(cfg, payload, action)
    except Exception:  # see the module docstring: never block the agent
        return
    if check is None or check.coherent:
        return

    out.append(injection_json(render_injection(check)))


def run(
    payload_text: str,
    *,
    config: Config | None = None,
    stdout: IO[str] | None = None,
    budget_s: float | None = None,
) -> int:
    """Do the work under a hard deadline. Always returns 0.

    The deadline is enforced by not waiting rather than by cancelling: an overrunning
    daemon thread is abandoned, its output discarded, and the process exits. Nothing this
    tool has to say is worth making an agent wait past its budget.
    """
    cfg = config or Config()
    deadline = budget_s if budget_s is not None else cfg.timeout_s
    out: list[str] = []
    worker = threading.Thread(target=_work, args=(payload_text, out, cfg), daemon=True)
    worker.start()
    worker.join(max(deadline, 0.0))
    if worker.is_alive() or not out:
        return 0

    stream = stdout if stdout is not None else sys.stdout
    try:
        stream.write(out[0] + "\n")
        stream.flush()
    except Exception:  # a closed stdout is not the agent's problem
        return 0
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """``sincelast hook``. Reads a payload on stdin. Exits 0 whatever happens."""
    del argv
    try:
        payload_text = sys.stdin.read()
    except Exception:
        return 0
    try:
        return run(payload_text)
    except Exception:  # the outermost guarantee in the program
        return 0
