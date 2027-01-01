"""``sincelast`` on the command line. stdlib ``argparse``, no dependency.

Three things shape this file.

**Every command degrades rather than fails.** The store, git and the relevance engine are
imported lazily inside the command that needs them, so ``--help``, ``--demo`` and every
rendering path work when a layer is missing, half-installed or raising. When a layer cannot
answer, the answer says so through ``CoherenceCheck.degraded`` -- a confident COHERENT from
a system that cannot see is the worst possible output.

**Exit codes are an interface.** ``0`` coherent, ``1`` usage or error, ``2`` invalidations or
conflicts need attention. That is what lets ``sincelast check`` sit in a pre-commit hook. It
also means ``argparse``'s own exit code 2 for a usage error has to be translated, which is
why ``main`` catches ``SystemExit``.

**Nothing is written silently.** ``install`` prints what to add and never edits a settings
file; hook failure is silent in at least four distinct ways, so a tool that edits config
behind your back and reports success is the exact shape of the problem this project exists
to solve. ``reset`` is the only destructive command and it asks first.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import json
import os
import shutil
import sys
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any

from ..config import Config
from ..events import Event, EventKind
from ..identity import AgentIdentity, path_key
from ..model import (
    ActionKind,
    CoherenceCheck,
    Decision,
    Lease,
    Observation,
    WriteIntent,
)
from ..version import __version__
from . import demo as demo_module
from . import hook as hook_module
from . import interop, render

__all__ = ["main"]

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_ATTENTION = 2
EXIT_UNVERIFIED = 3
"""Distinct from ATTENTION on purpose. ``2`` means "I looked and found something"; ``3``
means "I could not look". Returning ``0`` for the second would let a ``sincelast check`` in a
pre-commit hook pass silently on a machine where the hooks never fired -- the specific reason
someone would put it there, defeated. Collapsing the two into ``2`` would make "needs
attention" untrustworthy in the other direction, so the exit code carries *confidence*
alongside findings, and ``CoherenceCheck.coherent`` stays a true statement about findings
alone."""


# --------------------------------------------------------------------------- plumbing


def _why(exc: BaseException) -> str:
    """``NotImplementedError`` stringifies to nothing, and a blank degraded reason is worse
    than no reason at all."""
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _write(stream: IO[str], text: str) -> None:
    """Write, surviving a console encoding that cannot carry the data."""
    safe = render.encode_safe(text, getattr(stream, "encoding", None))
    try:
        stream.write(safe + "\n")
    except UnicodeEncodeError:
        stream.write(render.encode_safe(text, "ascii") + "\n")


def _column(text: str, width: int) -> str:
    """Pad to a column, with at least one space after an over-long value.

    A subagent's display name carries its type -- ``claude/sess-A[general-purpose]`` -- and
    plain ``ljust`` ran it straight into the next column.
    """
    return text.ljust(width) if len(text) < width else text + " "


def _flag(args: argparse.Namespace, name: str, default: bool = False) -> bool:
    return bool(getattr(args, name, default))


def _use_color(args: argparse.Namespace, stream: IO[str]) -> bool:
    if _flag(args, "no_color") or _flag(args, "json") or os.environ.get("NO_COLOR"):
        return False
    return bool(getattr(stream, "isatty", lambda: False)())


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _agent_from_key(key: str) -> AgentIdentity:
    """Recover an identity from ``AgentIdentity.key`` -- ``provider:session:agent``.

    Lossy by design: pid and ``create_time`` are not in the key. Enough to name an agent in
    a report, never enough to judge liveness, which is why nothing here does.
    """
    provider, _, rest = key.partition(":")
    session_id, _, agent_id = rest.partition(":")
    return AgentIdentity(
        provider=provider or "unknown",
        session_id=session_id,
        agent_id=None if agent_id in ("", "-") else agent_id,
    )


def _repo_root(args: argparse.Namespace) -> str:
    explicit = getattr(args, "repo", None)
    start = str(explicit) if explicit else os.getcwd()
    try:
        from .. import gitscan

        found = gitscan.repo_root_for(start)
    except Exception:  # no git is a degradation, not a failure
        found = None
    return found or path_key(start)  # the form events are filed under


def _open_store(config: Config) -> tuple[Any, str | None]:
    try:
        from .. import core

        return core.open_store(config), None
    except Exception as exc:
        return None, f"the event store is unavailable ({_why(exc)}): no history to reason from"


def _close(store: Any) -> None:
    if store is None:
        return
    with contextlib.suppress(Exception):
        store.close()


def _events(config: Config, repo_root: str | None, since: int = 0) -> tuple[list[Event], list[str]]:
    store, problem = _open_store(config)
    if problem:
        return [], [problem]
    try:
        return list(store.read_since(since, repo_root=repo_root)), []
    except Exception as exc:
        return [], [f"the event log could not be read ({_why(exc)})"]
    finally:
        _close(store)


def _no_reasons() -> list[str]:
    """An explicitly-typed empty list. The demo path is never degraded, and mypy cannot
    infer the element type of a literal ``[]`` assigned in one branch of a tuple unpack."""
    return []


def _agent_keys(events: Sequence[Event]) -> list[str]:
    """Agents seen in this repository, most recently active last."""
    seen: dict[str, datetime] = {}
    for event in events:
        if event.agent_key:
            seen[event.agent_key] = max(seen.get(event.agent_key, event.at), event.at)
    return [key for key, _ in sorted(seen.items(), key=lambda item: item[1])]


def _identities(events: Sequence[Event]) -> dict[str, AgentIdentity]:
    """Full identities recovered from the log, keyed by ``AgentIdentity.key``.

    A payload carries the whole identity -- provider, session, pid, ``create_time``, label --
    under ``agent``, ``author`` or ``owner``, which is the same set the store looks for.
    Rebuilding one from the key alone loses the pid and the provider's own name for the
    session, so the key is only the fallback.
    """
    found: dict[str, AgentIdentity] = {}
    for event in events:
        if not event.agent_key or not isinstance(event.payload, dict):
            continue
        for field in ("agent", "author", "owner"):
            raw = event.payload.get(field)
            if isinstance(raw, dict):
                found[event.agent_key] = demo_module.agent_from_json(raw)
                break
    return found


_TOOL_EVENTS = frozenset(
    {EventKind.OBSERVE, EventKind.REFRESH, EventKind.CHANGE, EventKind.WRITE_INTENT, EventKind.NOTE}
)


def _is_base(event: Event) -> bool:
    """The stamp of the base commit, which every hook leaves. Not something the agent read."""
    from ..gitscan import REPO_RESOURCE_PATH

    resource = event.payload.get("resource")
    return isinstance(resource, dict) and resource.get("path") == REPO_RESOURCE_PATH


def _is_shell_read(event: Event) -> bool:
    from ..providers.claude import SHELL_READ

    return event.kind is EventKind.NOTE and event.payload.get("action") == SHELL_READ


def _pick_agent(config: Config, events: Sequence[Event]) -> tuple[str, list[str]]:
    """Whose coherence to report on, and what to warn about the choice.

    The CLI is not an agent, so ``check`` and ``diff`` have to answer on someone's behalf.
    **An agent that has read something is preferred over one that merely acted more
    recently**: a peer with no reads has no dependencies, so answering for it produces a
    confident COHERENT that means only "this agent never looked at anything". That is the
    exact failure the degraded field exists to prevent, and it is silent unless the choice
    is made deliberately.

    Only live reads make the choice a doubtful one. Agents that left yesterday do not.
    """
    since = _now().timestamp() - config.dependency_ttl_s
    acted = [e for e in events if e.kind in _TOOL_EVENTS and not _is_base(e)]
    reads = [
        e for e in acted if e.kind in (EventKind.OBSERVE, EventKind.REFRESH) or _is_shell_read(e)
    ]
    live = _agent_keys([e for e in reads if e.at.timestamp() >= since])
    if not live:
        recent = [e for e in acted if e.at.timestamp() >= since]
        keys = _agent_keys(recent) or _agent_keys(reads) or _agent_keys(events)
        return (keys[-1] if keys else ""), []

    chosen = live[-1]
    if len(live) == 1:
        return chosen, []
    return chosen, [
        f"{len(live)} agents have live reads here; this answers for {chosen}. "
        "Pass --agent to name a different one."
    ]


def _unseen_reads(
    config: Config,
    repo_root: str,
    agent_key: str,
    observations: Sequence[Observation],
    events: Sequence[Event],
) -> tuple[list[str], list[str]]:
    """Why an empty answer for this agent would not be an all-clear, and what to say beside it.

    Reads are only visible through the Read, Grep and Glob tools. An agent that opened its
    files with ``cat`` leaves nothing to compare, and "nothing to compare" must not come out
    as COHERENT.

    Reads that are merely too old are no doubt by themselves. When the agent is gone they
    concern nobody, and whoever commits the next day is not stopped. When it is still at work
    the old reads are looked at after all: only if one of those files has changed is there
    something to doubt.
    """
    from .. import gitscan
    from ..core.state import project_knowledge

    reasons: list[str] = []
    notes: list[str] = []
    minutes = f"{config.dependency_ttl_s / 60:g} minutes"
    since = _now().timestamp() - config.dependency_ttl_s
    own = [e for e in events if e.agent_key == agent_key]
    recent = [e for e in own if e.at.timestamp() >= since]
    if all(o.resource.path == gitscan.REPO_RESOURCE_PATH for o in observations):
        old = {
            path: item.observation.revision
            for path, item in project_knowledge(events, agent_key, repo_root).items()
            if path != gitscan.REPO_RESOURCE_PATH
        }
        changed = [
            change.resource.path
            for change in (gitscan.changes_since(config, repo_root, old) if old and recent else [])
            if change.resource.path in old
        ]
        if own and not recent:
            notes.append(
                f"The last agent here did nothing in the last {minutes}, and older reads do not "
                "count. If one did work here since, run `sincelast doctor`."
            )
        elif not old:
            reasons.append(
                f"no file read was recorded for this agent in the last {minutes}, so there is "
                "nothing to compare against"
            )
        elif changed:
            reasons.append(
                f"this agent is at work and last read {', '.join(changed[:3])}"
                f"{' and others' if changed[3:] else ''} more than {minutes} ago; changed since"
            )
        else:
            notes.append(
                f"This agent read nothing in the last {minutes}. What it read before that is "
                "unchanged."
            )
    readers = sorted({str(e.payload.get("detail")) for e in recent if _is_shell_read(e)})
    if readers:
        count = sum(1 for e in recent if _is_shell_read(e))
        reasons.append(
            f"this agent also read files in the shell ({count}x: {', '.join(readers)}). Only the "
            "Read, Grep and Glob tools are tracked, so a change to those files is not reported "
            "here."
        )
    return reasons, notes


def _live_check(
    config: Config, args: argparse.Namespace, repo_root: str, action: ActionKind
) -> CoherenceCheck:
    """Build a check from the real layers, or an honestly degraded one.

    Never raises and never invents. Where a layer cannot answer, its silence becomes a
    ``degraded`` reason attached to an otherwise empty check, so the caller renders
    UNVERIFIED rather than COHERENT.
    """
    degraded: list[str] = []
    events, problems = _events(config, repo_root)
    degraded.extend(problems)

    requested = getattr(args, "agent", None)
    if requested:
        agent_key = str(requested)
    else:
        agent_key, ambiguity = _pick_agent(config, events)
        degraded.extend(ambiguity)
    if not agent_key:
        degraded.append(
            "no agent has been observed in this repository: install the hooks and run "
            "`sincelast doctor`, or nothing can be invalidated"
        )
        return CoherenceCheck(
            agent=AgentIdentity(provider="unknown", session_id="-"),
            action=action,
            at=_now(),
            degraded=tuple(degraded),
        )

    identity = _identities(events).get(agent_key) or _agent_from_key(agent_key)
    store, problem = _open_store(config)
    if problem:
        return CoherenceCheck(
            agent=identity, action=action, at=_now(), degraded=(*degraded, problem)
        )
    try:
        from .. import core as core_module
        from .. import gitscan, relevance

        moment = _now()
        observations, changes, invalidations = hook_module.stale_reads(
            config, events, repo_root, agent_key, moment
        )
        known = {o.resource.path for o in observations}
        reasons, notes = _unseen_reads(config, repo_root, agent_key, observations, events)
        degraded.extend(reasons)
        if observations and gitscan.REPO_RESOURCE_PATH not in known:
            degraded.append(
                "no base commit has been recorded for this agent, so a `git checkout` or "
                "`git reset` under it cannot be detected. It is stamped on capture, so one "
                "more tool call in this repository clears this."
            )
        state = core_module.project_state(events, now=moment, config=config, repo_root=repo_root)
        intents = list(state.write_intents)

        conflicts = hook_module.collisions_for_agent(relevance, agent_key, intents, moment)
        touching = sorted(i.resource.path for i in intents if i.agent.key == agent_key)
        proposal = str(getattr(args, "task", None) or "") or hook_module.last_task_text(
            events, agent_key
        )
        conflicts += hook_module.decision_conflicts(relevance, state.decisions, proposal, touching)
        if state.decisions and not proposal:
            degraded.append(
                f"{len(state.decisions)} active decision(s) were not checked: no proposal to "
                "compare them against. Pass --task, or let a UserPromptSubmit hook record one."
            )
        elif state.decisions and not touching:
            # A live write intent is what says which decisions could apply. Without one there
            # is a proposal and nothing to scope it to, and skipping quietly would be the same
            # silence the degraded field exists to break.
            degraded.append(
                f"{len(state.decisions)} active decision(s) were not checked: this agent holds "
                "no live write intent, so there is no resource to scope them against."
            )
        check: CoherenceCheck = relevance.build_check(
            agent=identity,
            action=action,
            invalidations=invalidations,
            conflicts=conflicts,
            considered=len(changes),
            now=moment,
            degraded=tuple(degraded),
            intents=intents,
            max_shown=_limit(args),
            min_relevance=hook_module.floor_relevance(config),
        )
        return dataclasses.replace(check, notes=tuple(notes))
    except Exception as exc:
        degraded.append(f"the coherence engine could not answer ({_why(exc)})")
        return CoherenceCheck(agent=identity, action=action, at=_now(), degraded=tuple(degraded))
    finally:
        _close(store)


def _check_for(config: Config, args: argparse.Namespace, action: ActionKind) -> CoherenceCheck:
    if _flag(args, "demo"):
        check = demo_module.demo_check()
        return check if check.action is action else dataclasses.replace(check, action=action)
    return _live_check(config, args, _repo_root(args), action)


def _emit_check(
    args: argparse.Namespace, check: CoherenceCheck, out: IO[str], *, diff: bool
) -> int:
    if _flag(args, "json"):
        _write(out, json.dumps(check.to_json(), indent=2))
    else:
        renderer = render.render_diff if diff else render.render_check
        _write(
            out,
            renderer(
                check,
                color=_use_color(args, out),
                demo=_flag(args, "demo"),
                limit=_limit(args),
            ),
        )
    if not check.coherent:
        return EXIT_ATTENTION
    return EXIT_UNVERIFIED if check.degraded else EXIT_OK


def _limit(args: argparse.Namespace) -> int:
    limit = getattr(args, "limit", None)
    return int(limit) if limit else Config().max_invalidations_shown


# --------------------------------------------------------------------------- commands


def cmd_check(config: Config, args: argparse.Namespace, out: IO[str], err: IO[str]) -> int:
    del err
    action = ActionKind(str(getattr(args, "action", "edit") or "edit"))
    return _emit_check(args, _check_for(config, args, action), out, diff=False)


def cmd_diff(config: Config, args: argparse.Namespace, out: IO[str], err: IO[str]) -> int:
    del err
    return _emit_check(args, _check_for(config, args, ActionKind.EDIT), out, diff=True)


def _status_data(
    config: Config, args: argparse.Namespace, repo_root: str
) -> tuple[dict[str, Any], list[Observation], list[WriteIntent]]:
    """Everything ``status`` needs, gathered once.

    The demo and live paths differ only in where the values come from: both produce real
    ``Observation`` and ``WriteIntent`` objects, so the renderer below cannot tell them
    apart and cannot drift from the live shape.
    """
    degraded: list[str] = []
    observations: list[Observation] = []
    intents: list[WriteIntent] = []

    if _flag(args, "demo"):
        events = demo_module.demo_events()
        observations = demo_module.demo_observations()
        intents = demo_module.demo_write_intents()
        root, now = demo_module.demo_repo_root(), demo_module.demo_now()
    else:
        events, degraded = _events(config, repo_root)
        root, now = repo_root, _now()
        store, problem = _open_store(config)
        if problem:
            degraded.append(problem)
        else:
            try:
                for key in _agent_keys(events):
                    observations.extend(
                        store.observations(
                            key, repo_root=repo_root, since_s=config.dependency_ttl_s
                        )
                    )
                intents = list(store.write_intents(repo_root=repo_root))
            except Exception as exc:
                degraded.append(f"read dependencies are unavailable ({_why(exc)})")
            finally:
                _close(store)

    labels = {key: identity.display for key, identity in _identities(events).items()}
    agents = [
        {
            "agent_key": key,
            "display": labels.get(key, _agent_from_key(key).display),
            "dependencies": sum(1 for o in observations if o.agent.key == key),
            "intents": sum(1 for i in intents if i.agent.key == key),
            "last_seen": max(e.at for e in events if e.agent_key == key).isoformat(),
        }
        for key in _agent_keys(events)
    ]
    payload = {
        "repo_root": root,
        "at": now.isoformat(),
        "agents": agents,
        "dependencies": [o.to_json() for o in observations],
        "write_intents": [i.to_json() for i in intents],
        "degraded": degraded,
        "demo": _flag(args, "demo"),
    }
    return payload, observations, intents


def _render_status(
    payload: dict[str, Any], observations: Sequence[Observation], intents: Sequence[WriteIntent]
) -> str:
    lines = [f"REPOSITORY  {payload['repo_root']}", ""]
    agents = payload["agents"]
    lines.append("AGENTS")
    if not agents:
        lines.append("  none observed")
    for agent in agents:
        deps, intents_n = int(agent["dependencies"]), int(agent["intents"])
        lines.append(
            "  "
            + _column(str(agent["display"]), 24)
            + f"{deps:>3} dependenc{'y ' if deps == 1 else 'ies'}"
            f"{intents_n:>4} write intent{' ' if intents_n == 1 else 's'}"
            f"   last seen {agent['last_seen']}"
        )

    lines.extend(["", "DEPENDENCIES"])
    if not observations:
        lines.append("  none live")
    for observation in observations:
        lines.append(
            "  "
            + _column(observation.resource.path, 34)
            + _column(observation.agent.display, 20)
            + f"{render.short_revision(observation.revision)}  "
            f"read at {observation.at.isoformat()}"
        )

    lines.extend(["", "WRITE INTENTS"])
    if not intents:
        lines.append("  none live")
    for intent in intents:
        lines.append(
            "  "
            + _column(intent.resource.path, 34)
            + _column(intent.agent.display, 20)
            + f"expires {intent.expires_at().isoformat()}"
        )

    degraded = payload["degraded"]
    if degraded:
        lines.extend(["", "DEGRADED"])
        lines.extend(f"  - {reason}" for reason in degraded)
    return "\n".join(lines)


def cmd_status(config: Config, args: argparse.Namespace, out: IO[str], err: IO[str]) -> int:
    del err
    payload, observations, intents = _status_data(config, args, _repo_root(args))
    if _flag(args, "json"):
        _write(out, json.dumps(payload, indent=2))
        return EXIT_OK
    if _flag(args, "demo"):
        _write(out, render.DEMO_BANNER)
    _write(out, _render_status(payload, observations, intents))
    return EXIT_OK


def cmd_doctor(config: Config, args: argparse.Namespace, out: IO[str], err: IO[str]) -> int:
    del err
    if _flag(args, "demo"):
        ok, reasons = demo_module.demo_doctor()
    else:
        try:
            from .. import providers

            ok, reasons = providers.verify_hooks(config, _repo_root(args))
        except Exception as exc:
            ok, reasons = False, [f"hooks could not be verified ({_why(exc)})"]
        store, problem = _open_store(config)
        _close(store)
        if problem:
            ok = False
            reasons.append(problem)
        if shutil.which("git") is None:
            ok = False
            reasons.append("git is not on PATH: peer changes cannot be detected at all")

    if _flag(args, "json"):
        _write(
            out, json.dumps({"ok": ok, "reasons": reasons, "demo": _flag(args, "demo")}, indent=2)
        )
        return EXIT_OK if ok else EXIT_ATTENTION

    if _flag(args, "demo"):
        _write(out, render.DEMO_BANNER)
    _write(out, "HOOKS FIRING" if ok else "HOOKS NOT PROVEN")
    for reason in reasons:
        _write(out, f"  - {reason}")
    if not ok:
        _write(
            out,
            "\n  A coherence tool that is silently not running is worse than none: you would\n"
            "  believe you were covered. Run `sincelast install` and re-run this.",
        )
    return EXIT_OK if ok else EXIT_ATTENTION


def cmd_install(config: Config, args: argparse.Namespace, out: IO[str], err: IO[str]) -> int:
    del err
    project_dir = _repo_root(args)
    from .. import providers

    settings = providers.hook_settings(config)
    steps = list(providers.install_plan(config, project_dir))

    if _flag(args, "json"):
        _write(
            out,
            json.dumps(
                {"project_dir": project_dir, "settings": settings, "steps": steps}, indent=2
            ),
        )
        return EXIT_OK

    _write(out, f"Add this to {Path(project_dir) / '.claude' / 'settings.json'}:\n")
    _write(out, json.dumps(settings, indent=2))
    _write(out, "")
    for step in steps:
        _write(out, f"  - {step}")
    _write(
        out,
        "\n  This command changed nothing. Hook failure is silent in at least four ways --\n"
        "  an untrusted directory runs no hooks, the trust dialog is skipped under -p, a\n"
        "  settings file that fails validation is ignored without an error, and a matcher\n"
        "  can match nothing -- so writing your settings and reporting success would be the\n"
        "  same shape of problem this tool exists to catch.\n"
        "\n  No matcher is `*`: one configured that way produced nothing across hundreds of\n"
        "  tool calls in a live session while others in the same file fired normally.\n"
        "\n  Then run `sincelast doctor`, which proves the hooks fire by observing a real\n"
        "  event rather than by reading the text you just pasted.",
    )
    return EXIT_OK


def _decision_events(config: Config, args: argparse.Namespace) -> tuple[list[Event], list[str]]:
    events, degraded = (
        (demo_module.demo_events(), [])
        if _flag(args, "demo")
        else _events(config, _repo_root(args))
    )
    return [e for e in events if e.kind is EventKind.DECISION], degraded


def cmd_decisions(config: Config, args: argparse.Namespace, out: IO[str], err: IO[str]) -> int:
    sub = str(getattr(args, "decision_command", "list") or "list")
    if sub == "add":
        return _decisions_add(config, args, out, err)

    found, degraded = _decision_events(config, args)
    if _flag(args, "json"):
        _write(out, json.dumps([e.to_json() for e in found], indent=2))
        return EXIT_OK
    if _flag(args, "demo"):
        _write(out, render.DEMO_BANNER)
    _write(out, "DECISIONS")
    if not found:
        _write(out, "  none recorded")
    for event in found:
        payload = event.payload
        scope = ", ".join(str(s) for s in payload.get("scope") or ()) or "no scope"
        author = demo_module.agent_from_json(payload.get("author")).display
        _write(out, f"  {payload.get('id', '?')}  [{scope}]  {payload.get('text', '')}")
        _write(out, f"          {event.at.isoformat()}  {author}")
    for reason in degraded:
        _write(out, f"  DEGRADED: {reason}")
    return EXIT_OK


def _cli_identity() -> AgentIdentity:
    """The person at the terminal, named as an agent so the log has one identity type."""
    return AgentIdentity(provider="cli", session_id="local", pid=os.getpid())


def _append(config: Config, event: Event, err: IO[str]) -> int:
    store, problem = _open_store(config)
    if problem:
        _write(err, f"error: {problem}")
        return EXIT_USAGE
    try:
        store.append([event])
    except Exception as exc:
        _write(err, f"error: the event could not be recorded ({_why(exc)})")
        return EXIT_USAGE
    finally:
        _close(store)
    return EXIT_OK


def _decisions_add(config: Config, args: argparse.Namespace, out: IO[str], err: IO[str]) -> int:
    if _flag(args, "demo"):
        _write(err, "error: --demo is read-only; it will not record a decision")
        return EXIT_USAGE
    text = " ".join(getattr(args, "text", []) or []).strip()
    if not text:
        _write(err, "error: a decision needs text")
        return EXIT_USAGE
    scope = tuple(getattr(args, "scope", None) or ())
    if not scope:
        _write(err, "error: a decision needs at least one --scope glob, or it applies to nothing")
        return EXIT_USAGE

    repo_root = _repo_root(args)
    identity = _cli_identity()
    digest = hashlib.sha256(f"decision|{repo_root}|{text}|{'|'.join(scope)}".encode()).hexdigest()
    # The payload is the model's own ``to_json()``. That is what ``core`` decodes, so a
    # hand-rolled shape here would be written, stored, and then silently never read back.
    decision = Decision(
        id=f"dec-{digest[:8]}",
        text=text,
        scope=scope,
        author=identity,
        at=_now(),
        evidence=tuple(getattr(args, "evidence", None) or ()),
    )
    event = Event(
        kind=EventKind.DECISION,
        at=decision.at,
        agent_key=identity.key,
        repo_root=repo_root,
        payload=decision.to_json(),
        idempotency_key=f"decision:{digest[:32]}",
    )
    code = _append(config, event, err)
    if code == EXIT_OK:
        _write(out, f"recorded {decision.id}: {text}")
    return code


def _lease_events(config: Config, args: argparse.Namespace) -> tuple[list[Event], list[str]]:
    events, degraded = (
        (demo_module.demo_events(), [])
        if _flag(args, "demo")
        else _events(config, _repo_root(args))
    )
    kinds = (EventKind.LEASE_ACQUIRE, EventKind.LEASE_RELEASE)
    return [e for e in events if e.kind in kinds], degraded


def cmd_lease(config: Config, args: argparse.Namespace, out: IO[str], err: IO[str]) -> int:
    sub = str(getattr(args, "lease_command", "list") or "list")
    if sub in ("acquire", "release"):
        return _lease_write(config, args, out, err, sub)

    found, degraded = _lease_events(config, args)
    now = demo_module.demo_now() if _flag(args, "demo") else _now()
    held: dict[str, Event] = {}
    for event in found:
        name = str(event.payload.get("resource", ""))
        if event.kind is EventKind.LEASE_ACQUIRE:
            held[name] = event
        else:
            held.pop(name, None)

    rows = []
    for name, event in held.items():
        payload = event.payload
        ttl = payload.get("ttl_s")
        acquired = payload.get("acquired_at")
        at = demo_module.parse_datetime(acquired) if isinstance(acquired, str) else event.at
        rows.append(
            {
                "resource": name,
                "owner": demo_module.agent_from_json(payload.get("owner")).display,
                "token": payload.get("token"),
                "acquired_at": at.isoformat(),
                "live": (at.timestamp() + (float(ttl) if isinstance(ttl, (int, float)) else 0.0))
                > now.timestamp(),
            }
        )
    if _flag(args, "json"):
        _write(out, json.dumps(rows, indent=2))
        return EXIT_OK
    if _flag(args, "demo"):
        _write(out, render.DEMO_BANNER)
    _write(out, "LEASES")
    if not rows:
        _write(out, "  none held")
    for row in rows:
        state = "live" if row["live"] else "expired"
        _write(
            out,
            "  "
            + _column(str(row["resource"]), 24)
            + _column(str(row["owner"]), 28)
            + f"token {row['token']}  {state}",
        )
    for reason in degraded:
        _write(out, f"  DEGRADED: {reason}")
    return EXIT_OK


def _held_leases(config: Config, args: argparse.Namespace, repo_root: str) -> list[Any]:
    """Leases currently held here: acquired, not released, not expired."""
    events, _ = _events(config, repo_root)
    try:
        from .. import core

        state = core.project_state(events, now=_now(), config=config, repo_root=repo_root)
    except Exception:  # a store we cannot read is not evidence that nothing is held
        return []
    return list(state.leases)


def _lease_write(
    config: Config, args: argparse.Namespace, out: IO[str], err: IO[str], sub: str
) -> int:
    if _flag(args, "demo"):
        _write(err, "error: --demo is read-only; it will not take a lease")
        return EXIT_USAGE
    name = str(getattr(args, "name", "") or "").strip()
    if not name:
        _write(err, "error: a lease needs a name")
        return EXIT_USAGE

    repo_root = _repo_root(args)
    requested = getattr(args, "agent", None)
    identity = _agent_from_key(str(requested)) if requested else _cli_identity()

    held = _held_leases(config, args, repo_root)
    current = next((lease for lease in held if lease.resource == name), None)

    if sub == "acquire" and current is not None and current.owner.key != identity.key:
        # Contention is the whole point of a lease. Reporting success here would hand two
        # agents the same exclusive claim and the fencing token could never adjudicate.
        _write(
            out,
            f"CONTENDED  {name} is held by {current.owner.display} with token {current.token} "
            f"until {current.expires_at().isoformat()}",
        )
        _write(out, "  Wait for it to expire, or have the holder run `sincelast lease release`.")
        return EXIT_ATTENTION
    if sub == "release" and current is not None and current.owner.key != identity.key:
        _write(err, f"error: {name} is held by {current.owner.display}, not by you")
        return EXIT_USAGE

    existing, _ = _lease_events(config, args)
    tokens = [
        int(e.payload.get("token", 0) or 0)
        for e in existing
        if str(e.payload.get("resource", "")) == name
    ]
    token = max(tokens, default=0) + 1
    lease = Lease(
        resource=name,
        owner=identity,
        token=token,
        acquired_at=_now(),
        ttl_s=float(getattr(args, "ttl", None) or config.lease_ttl_s),
    )
    event = Event(
        kind=EventKind.LEASE_ACQUIRE if sub == "acquire" else EventKind.LEASE_RELEASE,
        at=lease.acquired_at,
        agent_key=identity.key,
        repo_root=repo_root,
        payload=lease.to_json(),
        idempotency_key=f"lease:{sub}:{repo_root}:{name}:{token}",
    )
    code = _append(config, event, err)
    if code == EXIT_OK:
        _write(out, f"{sub}d lease {name} with fencing token {token}")
    return code


def cmd_events(config: Config, args: argparse.Namespace, out: IO[str], err: IO[str]) -> int:
    del err
    since = int(getattr(args, "since", 0) or 0)
    if _flag(args, "demo"):
        events, degraded = [e for e in demo_module.demo_events() if e.seq > since], _no_reasons()
    else:
        events, degraded = _events(config, _repo_root(args), since)

    if _flag(args, "json"):
        _write(out, json.dumps([e.to_json() for e in events], indent=2))
        return EXIT_OK
    if _flag(args, "demo"):
        _write(out, render.DEMO_BANNER)
    if not events:
        _write(out, "no events")
    # Labels are resolved across the whole log first, so a peer name recovered from a
    # session_start applies to every later row. Exported one at a time rather than zipped:
    # the exporter drops a record it cannot render, which would silently shift the columns.
    labels = interop.labels_from_events(events)
    for event in events:
        rows = interop.export_rollcall_events([event], labels=labels)
        subject = str(rows[0]["subject"]) if rows else event.kind.value
        detail = str(rows[0]["detail"]) if rows else ""
        _write(out, f"  {event.seq:>5}  {event.at.isoformat()}  {event.kind.value:<14}{subject}")
        if detail:
            _write(out, f"         {detail}")
    for reason in degraded:
        _write(out, f"  DEGRADED: {reason}")
    return EXIT_OK


def cmd_export(config: Config, args: argparse.Namespace, out: IO[str], err: IO[str]) -> int:
    del err
    events = (
        demo_module.demo_events() if _flag(args, "demo") else _events(config, _repo_root(args))[0]
    )
    labels = {} if _flag(args, "demo") else interop.rollcall_labels()
    _write(out, json.dumps(interop.export_rollcall_events(events, labels=labels), indent=2))
    return EXIT_OK


def cmd_reset(config: Config, args: argparse.Namespace, out: IO[str], err: IO[str]) -> int:
    if _flag(args, "demo"):
        _write(err, "error: --demo is read-only; there is nothing to reset")
        return EXIT_USAGE

    target = Path(config.state_dir)
    resolved = target.expanduser().resolve()
    if resolved == Path(resolved.anchor) or resolved == Path.home().resolve():
        _write(
            err, f"error: refusing to delete {resolved}: that is not a sincelast state directory"
        )
        return EXIT_USAGE
    if not resolved.exists():
        _write(out, f"nothing to delete: {resolved} does not exist")
        return EXIT_OK

    if not _flag(args, "yes"):
        if not sys.stdin.isatty():
            _write(err, f"error: {resolved} would be deleted; re-run with --yes to confirm")
            return EXIT_USAGE
        _write(out, f"Delete {resolved} and every event in it? [y/N] ")
        if sys.stdin.readline().strip().lower() not in ("y", "yes"):
            _write(out, "cancelled")
            return EXIT_OK
    try:
        shutil.rmtree(resolved)
    except OSError as exc:
        _write(err, f"error: {resolved} could not be deleted ({_why(exc)})")
        return EXIT_USAGE
    _write(out, f"deleted {resolved}")
    return EXIT_OK


def cmd_hook(config: Config, args: argparse.Namespace, out: IO[str], err: IO[str]) -> int:
    del config, args, out, err
    return hook_module.main([])


# --------------------------------------------------------------------------- parser

COMMANDS = {
    "check": cmd_check,
    "diff": cmd_diff,
    "status": cmd_status,
    "doctor": cmd_doctor,
    "install": cmd_install,
    "decisions": cmd_decisions,
    "lease": cmd_lease,
    "events": cmd_events,
    "export": cmd_export,
    "reset": cmd_reset,
    "hook": cmd_hook,
}


def _common() -> argparse.ArgumentParser:
    """Flags accepted before *or* after the subcommand.

    ``SUPPRESS`` is what makes that work: an unset flag is not written to the namespace at
    all, so a subparser cannot silently overwrite a value the top-level parser already read
    from ``sincelast --demo diff``.
    """
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="machine-readable output"
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        default=argparse.SUPPRESS,
        help="render the bundled synthetic fixture instead of this machine's state",
    )
    parser.add_argument(
        "--no-color", dest="no_color", action="store_true", default=argparse.SUPPRESS
    )
    parser.add_argument(
        "-C", "--repo", default=argparse.SUPPRESS, help="repository to inspect (default: cwd)"
    )
    return parser


def build_parser() -> argparse.ArgumentParser:
    common = _common()
    parser = argparse.ArgumentParser(
        prog="sincelast",
        description="Tell a coding agent what changed underneath it, as it acts.",
        parents=[common],
    )
    parser.add_argument("--version", action="version", version=f"sincelast {__version__}")
    subparsers = parser.add_subparsers(dest="command")

    check = subparsers.add_parser(
        "check", parents=[common], help="is it safe for this agent to act now?"
    )
    check.add_argument("--action", choices=[a.value for a in ActionKind], default="edit")
    check.add_argument("--agent", help="agent key to check (default: most recently active)")
    check.add_argument("--limit", type=int, help="invalidations to show before counting the rest")
    check.add_argument(
        "--task",
        help="what you are about to do, checked against the decision ledger. Defaults to the "
        "agent's most recent recorded prompt.",
    )

    diff = subparsers.add_parser(
        "diff", parents=[common], help="what changed that matters to me since I last acted"
    )
    diff.add_argument("--agent", help="agent key to report on (default: most recently active)")
    diff.add_argument("--limit", type=int)

    subparsers.add_parser(
        "status", parents=[common], help="agents, read dependencies and write intents here"
    )
    subparsers.add_parser("doctor", parents=[common], help="prove the hooks actually fire")
    subparsers.add_parser(
        "install", parents=[common], help="print the hook settings to add; never writes them"
    )

    decisions = subparsers.add_parser("decisions", parents=[common], help="the decision ledger")
    decision_subs = decisions.add_subparsers(dest="decision_command")
    decision_subs.add_parser("list", parents=[common])
    add = decision_subs.add_parser("add", parents=[common])
    add.add_argument("text", nargs="+")
    add.add_argument("--scope", action="append", help="glob this decision governs; repeatable")
    add.add_argument("--evidence", action="append")

    lease = subparsers.add_parser("lease", parents=[common], help="time-bounded exclusive claims")
    lease_subs = lease.add_subparsers(dest="lease_command")
    lease_subs.add_parser("list", parents=[common])
    acquire = lease_subs.add_parser("acquire", parents=[common])
    acquire.add_argument("name")
    acquire.add_argument("--ttl", type=float)
    acquire.add_argument("--agent", help="claim on behalf of this agent key, not the terminal")
    release = lease_subs.add_parser("release", parents=[common])
    release.add_argument("name")
    release.add_argument("--agent", help="release on behalf of this agent key")

    events = subparsers.add_parser("events", parents=[common], help="the append-only log")
    events.add_argument("--since", type=int, default=0, help="only events after this seq")

    export = subparsers.add_parser(
        "export", parents=[common], help="emit rollcall's own ActivityEvent shape"
    )
    export.add_argument("--format", choices=["rollcall"], required=True)

    reset = subparsers.add_parser("reset", parents=[common], help="delete the local store")
    reset.add_argument("--yes", action="store_true", help="skip the confirmation prompt")

    subparsers.add_parser("hook", parents=[common], help="internal: read a hook payload on stdin")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: IO[str] | None = None,
    stderr: IO[str] | None = None,
) -> int:
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        # argparse uses 2 for a usage error; this project reserves 2 for "needs attention".
        return EXIT_OK if exc.code in (0, None) else EXIT_USAGE

    command = getattr(args, "command", None)
    if not command:
        parser.print_help(out)
        return EXIT_OK

    handler = COMMANDS.get(str(command))
    if handler is None:  # pragma: no cover - argparse rejects unknown commands first
        _write(err, f"error: unknown command {command}")
        return EXIT_USAGE
    try:
        return handler(Config(), args, out, err)
    except BrokenPipeError:  # pragma: no cover - `sincelast events | head`
        return EXIT_OK
    except Exception as exc:  # a traceback is not a user interface
        _write(err, f"error: {_why(exc)}")
        return EXIT_USAGE
