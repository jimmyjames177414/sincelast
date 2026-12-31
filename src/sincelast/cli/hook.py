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

**Take no part in the permission decision.** This is an observer, not a gate. The warning
travels in ``additionalContext`` and ``permissionDecision`` is never sent. ``"allow"`` is not
the neutral answer it looks like: Claude Code reads it as an approval and skips the question
it would have asked the user, so a warning would wave through the very command it is about.
Denying on evidence this indirect would be the fastest way to get the tool uninstalled.

**Emit well-formed output or none at all.** A bare ``{"permissionDecision": "deny"}`` with
no ``hookSpecificOutput`` wrapper silently no-ops -- reported in anthropics/claude-code#76727
-- so a malformed emission is indistinguishable from no protection at all. The wrapper is
built from constants below, never assembled from payload data.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import sys
import threading
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import IO, Any

from ..config import Config
from ..identity import AgentIdentity
from ..model import (
    ActionKind,
    Change,
    CoherenceCheck,
    Conflict,
    Invalidation,
    Observation,
    Relevance,
    WriteIntent,
)
from .render import render_injection

__all__ = [
    "action_for_payload",
    "collisions_for_agent",
    "compute_check",
    "decision_conflicts",
    "floor_relevance",
    "injection_json",
    "last_task_text",
    "latest_observations",
    "main",
    "peer_changes",
    "project_dir_for",
    "run",
    "strongest_invalidations",
    "target_resource",
]

HOOK_EVENT_PRETOOLUSE = "PreToolUse"


def _classifier() -> tuple[frozenset[str], frozenset[str], Any] | None:
    """The provider layer's tool sets and shell classifier, or None if unavailable.

    **There is deliberately no local table.** An earlier one here matched bare substrings, so
    a ripgrep for the phrase "drop"+"table" classified as DELETE and ``grep -r migrate docs/``
    as MIGRATE -- a full coherence check on the agent's critical path, for a search. Two
    tables that must agree drift, and the drift showed up as spurious checks on the most
    common tool calls there are. ``providers.claude`` already parses the same command string
    for its redacted NOTE, with word boundaries, so it is the single source.

    Returning None rather than falling back means an unimportable provider layer classifies
    nothing and checks nothing. That is the safe direction: if ``providers`` cannot be
    imported, ``translate_hook`` is not capturing either, so there is nothing to check
    against and any warning would be built on no evidence.
    """
    try:
        from ..providers import claude, hookspec
    except Exception:
        return None
    shell = getattr(claude, "shell_action", None) or getattr(claude, "_shell_action", None)
    return frozenset(hookspec.WRITE_TOOLS), frozenset(hookspec.SHELL_TOOLS), shell


def action_for_payload(payload: dict[str, Any]) -> ActionKind | None:
    """The consequential action this tool call represents, or None.

    Deliberately not every tool call. ``PreToolUse`` sits in the agent's critical path, and
    a check that ran on every read would tax the thing it is trying to protect; volume is
    also the fastest way to make a warning invisible.

    Classification is delegated to the provider layer -- see ``_classifier``. A worktree swap
    (``git checkout``/``switch``/``reset``/``stash``) classifies as ``OTHER``, which is not in
    ``check_on_actions``: it is recorded, because it moves the tree under every other
    session, and it is not a reason to warn the agent performing it.
    """
    resolved = _classifier()
    if resolved is None:
        return None
    write_tools, shell_tools, shell_action = resolved

    tool = str(payload.get("tool_name") or "")
    if tool in write_tools:
        return ActionKind.EDIT
    if tool not in shell_tools or shell_action is None:
        return None

    tool_input = payload.get("tool_input")
    command = str((tool_input or {}).get("command", "")) if isinstance(tool_input, dict) else ""
    if not command.strip():
        return None
    found = shell_action(command)
    if not found:
        return None
    try:
        # The provider's action strings are the ActionKind values, by construction.
        return ActionKind(str(found[0]))
    except ValueError:
        return None


def latest_observations(observations: Sequence[Observation]) -> list[Observation]:
    """One observation per resource, the most recent read.

    ``EventStore.observations`` deliberately returns two rows when a resource was read at two
    revisions: the later read is the Refresh that closed the earlier invalidation. A consumer
    that does not collapse them can classify a change against the *superseded* read and
    report a staleness the agent has already resolved -- a false alarm at full severity, and
    the false-alarm rate is what decides whether these warnings keep being read.

    Collapsed by observation time rather than row order, so it does not depend on the store's
    ``ORDER BY``.
    """
    newest: dict[str, Observation] = {}
    for observation in observations:
        current = newest.get(observation.resource.path)
        if current is None or observation.at >= current.at:
            newest[observation.resource.path] = observation
    return list(newest.values())


def strongest_invalidations(
    relevance_module: Any, observations: Sequence[Observation], changes: Sequence[Any]
) -> list[Invalidation]:
    """At most one invalidation per change: the strongest any live read can justify.

    One change can legitimately classify against several reads. Taking the *first* match made
    the answer depend on the order observations came back in, and it lost real signal: a base
    move classifies as LOW against the repository-root read and CRITICAL against a file read
    -- explained as "the base moved under you after you read src/auth.ts" -- so first-match
    filed the LOW one and ``min_relevance`` then dropped it. The scenario S3 warning vanished
    entirely, silently, with every test still green.

    Taking the strongest also removes the duplicate the other ordering produced, where one
    repository event was reported once per file the agent had read.
    """
    found: list[Invalidation] = []
    for change in changes:
        best: Invalidation | None = None
        for observation in observations:
            candidate = relevance_module.classify(observation, change)
            if candidate is None:
                continue
            if best is None or candidate.relevance.rank < best.relevance.rank:
                best = candidate
        if best is not None:
            found.append(best)
    return found


def peer_changes(events: Sequence[Any], changes: Sequence[Change], agent_key: str) -> list[Change]:
    """Name the writer where a hook saw the write, and drop the agent's own writes.

    git knows what a file holds now, never who wrote it. A hook ``CHANGE`` event knows both,
    so the two are joined on path and content: the name is used only when the bytes on disk
    are exactly the bytes that agent left there. Anything else stays unattributed.
    """
    from ..core.state import decode_identity, decode_resource, decode_revision
    from ..events import EventKind

    writers: dict[tuple[str, str], AgentIdentity] = {}
    for event in events:
        if event.kind is not EventKind.CHANGE or not isinstance(event.payload, dict):
            continue
        by = decode_identity(event.payload.get("by"))
        resource = decode_resource(event.payload.get("resource"))
        after = decode_revision(event.payload.get("after"))
        if by is not None and resource is not None and after is not None:
            writers[(resource.path, after.value)] = by

    found: list[Change] = []
    for change in changes:
        by = writers.get((change.resource.path, change.after.value)) if change.after else None
        if by is None:
            found.append(change)
        elif by.key != agent_key:
            found.append(dataclasses.replace(change, by=by))
    return found


def collisions_for_agent(
    relevance_module: Any,
    agent_key: str,
    intents: Sequence[WriteIntent],
    now: datetime,
) -> list[Conflict]:
    """Only collisions this agent is a party to.

    ``build_check`` states plainly that the caller selects which findings belong to the agent
    and that it does not filter by identity. Skipping that told one agent about two *other*
    agents colliding on a file it was not touching -- and, because the same list feeds
    ``additionalContext``, spent the agent's own context window on it. Telling agent A about
    agent B's collision is the same class of error as an agent invalidating itself.

    Scoped by resource rather than by name: a collision exists only where two live intents
    name one resource, so restricting to the resources this agent intends to write leaves it
    a participant in every conflict returned, by construction.
    """
    mine = {intent.resource.key for intent in intents if intent.agent.key == agent_key}
    if not mine:
        return []
    party = [intent for intent in intents if intent.resource.key in mine]
    conflicts: list[Conflict] = relevance_module.detect_collisions(party, now)
    return conflicts


def last_task_text(events: Sequence[Any], agent_key: str) -> str:
    """The agent's most recent prompt, which is the only proposal this tool ever sees.

    A decision conflict is detected between a *proposal* and the ledger, and nothing else in
    the pipeline carries one: hooks report tool calls, git reports content. Without this the
    ledger records decisions faithfully and nothing ever consults it.
    """
    from ..events import EventKind

    text = ""
    for event in events:
        if event.kind is EventKind.TASK and event.agent_key == agent_key:
            found = event.payload.get("text") if isinstance(event.payload, dict) else None
            if isinstance(found, str) and found.strip():
                text = found
    return text


def decision_conflicts(
    relevance_module: Any,
    decisions: Sequence[Any],
    text: str,
    resources: Sequence[str],
) -> list[Conflict]:
    """Conflicts between what the agent proposes and the active decisions covering it."""
    if not decisions or not text.strip() or not resources:
        return []
    found: list[Conflict] = relevance_module.detect_decision_conflicts(
        decisions, text, list(resources)
    )
    return found


def target_resource(gitscan_module: Any, repo_root: str, payload: dict[str, Any]) -> str | None:
    """The repo-relative path this tool call is about to touch, if it names one."""
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    for key in ("file_path", "notebook_path", "path"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            resource = gitscan_module.resource_for(repo_root, value)
            return None if resource is None else str(resource.path)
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
        observations = latest_observations(
            store.observations(identity.key, repo_root=repo_root, since_s=config.dependency_ttl_s)
        )
        known = {o.resource.path: o.revision for o in observations}
        events = list(store.read_since(0, repo_root=repo_root))
        changes = peer_changes(
            events, gitscan.changes_since(config, repo_root, known), identity.key
        )

        invalidations = strongest_invalidations(relevance, observations, changes)

        state = core.project_state(events, now=moment, config=config, repo_root=repo_root)
        intents = list(state.write_intents)

        conflicts = collisions_for_agent(relevance, identity.key, intents, moment)
        touching = {i.resource.path for i in intents if i.agent.key == identity.key}
        target = target_resource(gitscan, repo_root, payload)
        if target:
            touching.add(target)
        conflicts += decision_conflicts(
            relevance,
            state.decisions,
            last_task_text(events, identity.key),
            sorted(touching),
        )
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


def project_dir_for(payload: dict[str, Any]) -> str:
    """The project key ``doctor`` will look under. Must match ``main._repo_root`` exactly.

    Hook evidence is filed by ``path_key(project_dir)``. Record it under the raw ``cwd``
    while ``doctor`` asks about the repository root and the two never meet, so ``doctor``
    reports never-fired on a machine where every hook fires.
    """
    cwd = str(payload.get("cwd") or "")
    if not cwd:
        return ""
    with contextlib.suppress(Exception):
        from .. import gitscan

        found = gitscan.repo_root_for(cwd)
        if found:
            return found
    return os.path.abspath(cwd)


def _record_evidence(
    config: Config, providers_module: Any, payload: dict[str, Any], events: Sequence[Any]
) -> None:
    """Prove the hook ran, before deciding whether it produced anything.

    ``verify_hooks`` distinguishes "not installed" from "installed but not firing" from
    "firing" using this file and nothing else, and a payload that translates to zero events
    still proves the hook ran. Recording it only when an event was produced would leave
    ``doctor`` reporting not-firing for every hook whose payload does not map to one --
    permanently, on a machine where hooks work perfectly. ``doctor`` is the entire answer to
    the four silent failure modes, so a ``doctor`` that always says "not firing" is the same
    failure with an extra step.

    ``produced`` is what lets ``verify_hooks`` catch the fifth silent failure: hooks firing
    and no read being captured.
    """
    install = getattr(providers_module, "install", None)
    if install is None:
        return
    project_dir = project_dir_for(payload)
    if not project_dir:
        return
    install.record_hook_fired(
        config,
        project_dir,
        str(payload.get("hook_event_name") or "unknown"),
        produced=install.summarise_events(events),
    )


def _record_base(config: Config, payload: dict[str, Any]) -> None:
    """Stamp the base this agent is working against, so a later checkout becomes visible.

    ``changes_since`` reports a moved base by comparing the current HEAD against a revision
    under the reserved ``"."`` key, and that key can only arrive as an observation. The
    provider layer deliberately filters the repository root out of its translation -- it is
    not a file the agent read -- so nothing else records it, ``known.get(".")`` is always
    None, and scenario S3 (a session swapping the working tree out from under every other
    session) is undetectable end to end.

    **Capture only, never at PreToolUse.** Stamping the base immediately before a check would
    overwrite the baseline with the very value it is about to be compared against, and the
    alarm could never fire. The idempotency key is per (agent, base), so repeated hooks at
    one base collapse and a genuine move records a new row.
    """
    from .. import core, gitscan, providers
    from ..events import Event, EventKind
    from ..model import ObservationKind, Source

    identity = providers.identity_from_payload(payload)
    if identity is None:
        return
    root = gitscan.repo_root_for(str(payload.get("cwd") or ""))
    if not root:
        return
    resource = gitscan.repo_resource(root)
    revision = gitscan.current_revision(config, resource)
    if revision is None:
        return

    at = datetime.now(timezone.utc)
    observation = Observation(
        agent=identity,
        resource=resource,
        revision=revision,
        at=at,
        kind=ObservationKind.LIST,
        source=Source.GIT,
    )
    event = Event(
        kind=EventKind.OBSERVE,
        at=at,
        agent_key=identity.key,
        repo_root=root,
        payload=observation.to_json(),
        idempotency_key=f"observe:base:{identity.key}:{revision.value}",
    )
    store = core.open_store(config)
    try:
        store.append([event])
    finally:
        with contextlib.suppress(Exception):
            store.close()


def _record(config: Config, payload: dict[str, Any]) -> None:
    """Capture and append. Best effort: a store that will not take the write is a reason to
    say nothing, never a reason to fail the tool call.

    ``providers.capture`` is enrich-then-translate as one call. Doing it in two here meant the
    entry point could skip the enrichment, and then ``translate_hook`` -- which is pure and
    may not read a file -- recorded observations with no revision, which the store refuses.
    Reads are the product, so that failure emptied the whole tool while every hook fired
    correctly. One call leaves no ordering to get wrong.
    """
    from .. import core, providers

    events = providers.capture(config, payload)

    # Evidence first, and unconditionally: see _record_evidence.
    with contextlib.suppress(Exception):
        _record_evidence(config, providers, payload, events)

    if not events:
        return
    store = core.open_store(config)
    try:
        store.append(events)
    finally:
        with contextlib.suppress(Exception):
            store.close()


def _blind_check(payload: dict[str, Any], action: ActionKind, exc: BaseException) -> CoherenceCheck:
    """Say "I could not look" rather than nothing.

    Silence is not the only way to avoid blocking the agent, and it is the worst one: an
    agent told nothing infers there was nothing to report. ``changes_since`` raises when the
    repository is unreadable or the time budget runs out, and that is exactly the moment a
    stale read is most likely to slip through unnoticed.
    """
    return CoherenceCheck(
        agent=AgentIdentity(provider="claude", session_id=str(payload.get("session_id") or "-")),
        action=action,
        at=datetime.now(timezone.utc),
        degraded=(
            f"the check could not run ({type(exc).__name__}). Re-read anything you are "
            "about to change.",
        ),
    )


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
        # Capture paths stamp the base. PreToolUse deliberately does not -- see _record_base.
        with contextlib.suppress(Exception):
            _record_base(cfg, payload)
        return

    action = action_for_payload(payload)
    if action is None or action.value not in cfg.check_on_actions:
        return

    try:
        check = compute_check(cfg, payload, action)
    except Exception as exc:  # never block the agent, and never fall silent either
        check = _blind_check(payload, action, exc)
    if check is None:
        return
    if check.coherent and not check.degraded:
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
