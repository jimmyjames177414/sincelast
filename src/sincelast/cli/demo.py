"""The bundled synthetic snapshot, and the parsers that load it.

``sincelast --demo <command>`` renders this instead of the machine's own state, so the tool
can be seen working with no store, no hooks and no repository. Everything it contains is
invented; the banner in ``render`` says so on every view that uses it, and nothing outside
this file and ``data/demo-events.json`` fabricates data.

The parsers below are the reason the fixture is trustworthy rather than decorative: every
object in it is loaded through the real model types and ``to_json()`` reproduces the file
byte for byte, so a change to the shared contract breaks the fixture instead of quietly
leaving it describing a shape that no longer exists.

They are also this layer's payload decoders for *live* events, not only demo ones. An
event's payload is the corresponding model type's own ``to_json()`` -- that is the contract
``core/state.py`` decodes, and reading it any other way would produce a CLI that renders a
fixture correctly and the real log wrong.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from ..events import Event, EventKind
from ..identity import AgentIdentity
from ..model import (
    ActionKind,
    Change,
    CoherenceCheck,
    CoherenceState,
    Conflict,
    ConflictKind,
    Invalidation,
    Observation,
    ObservationKind,
    Relevance,
    RelevanceSignal,
    Resource,
    Revision,
    Source,
    WriteIntent,
)

__all__ = [
    "DEMO_PATH",
    "agent_from_json",
    "change_from_json",
    "check_from_json",
    "demo_agents",
    "demo_check",
    "demo_doctor",
    "demo_events",
    "demo_now",
    "demo_observations",
    "demo_repo_root",
    "demo_write_intents",
    "event_from_json",
    "load_document",
    "observation_from_json",
    "parse_datetime",
    "write_intent_from_json",
]

DEMO_PATH = Path(__file__).resolve().parent.parent / "data" / "demo-events.json"


def parse_datetime(raw: object) -> datetime:
    text = str(raw)
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


def _dict(raw: object) -> dict[str, Any]:
    return raw if isinstance(raw, dict) else {}


def agent_from_json(raw: object) -> AgentIdentity:
    data = _dict(raw)
    pid = data.get("pid")
    create_time = data.get("create_time")
    return AgentIdentity(
        provider=str(data.get("provider", "unknown")),
        session_id=str(data.get("session_id", "")),
        pid=int(pid) if isinstance(pid, int) else None,
        create_time=float(create_time) if isinstance(create_time, (int, float)) else None,
        agent_id=None if data.get("agent_id") is None else str(data["agent_id"]),
        agent_type=None if data.get("agent_type") is None else str(data["agent_type"]),
        label=None if data.get("label") is None else str(data["label"]),
    )


def revision_from_json(raw: object) -> Revision | None:
    if raw is None:
        return None
    data = _dict(raw)
    return Revision(value=str(data.get("value", "")), kind=str(data.get("kind", "content")))


def resource_from_json(raw: object) -> Resource:
    data = _dict(raw)
    return Resource(repo_root=str(data.get("repo_root", "")), path=str(data.get("path", "")))


def change_from_json(raw: object) -> Change:
    data = _dict(raw)
    by = data.get("by")
    return Change(
        resource=resource_from_json(data.get("resource")),
        before=revision_from_json(data.get("before")),
        after=revision_from_json(data.get("after")),
        at=parse_datetime(data.get("at")),
        by=agent_from_json(by) if by is not None else None,
        source=Source(str(data.get("source", "git"))),
        tool_use_id=None if data.get("tool_use_id") is None else str(data["tool_use_id"]),
    )


def invalidation_from_json(raw: object) -> Invalidation:
    data = _dict(raw)
    observed = revision_from_json(data.get("observed"))
    observed_at = data.get("observed_at")
    return Invalidation(
        agent=agent_from_json(data.get("agent")),
        resource=resource_from_json(data.get("resource")),
        observed=observed if observed is not None else Revision(value=""),
        current=revision_from_json(data.get("current")),
        change=change_from_json(data.get("change")),
        relevance=Relevance(str(data.get("relevance", "MEDIUM"))),
        signal=RelevanceSignal(str(data.get("signal", "no_signal"))),
        reason=str(data.get("reason", "")),
        state=CoherenceState(str(data.get("state", "STALE"))),
        observed_at=None if observed_at is None else parse_datetime(observed_at),
    )


def conflict_from_json(raw: object) -> Conflict:
    data = _dict(raw)
    return Conflict(
        kind=ConflictKind(str(data.get("kind", "stale_context"))),
        relevance=Relevance(str(data.get("relevance", "MEDIUM"))),
        summary=str(data.get("summary", "")),
        reason=str(data.get("reason", "")),
        subjects=tuple(str(s) for s in data.get("subjects") or ()),
        evidence=tuple(str(e) for e in data.get("evidence") or ()),
        signal=RelevanceSignal(str(data.get("signal", "no_signal"))),
    )


def check_from_json(raw: object) -> CoherenceCheck:
    data = _dict(raw)
    return CoherenceCheck(
        agent=agent_from_json(data.get("agent")),
        action=ActionKind(str(data.get("action", "edit"))),
        at=parse_datetime(data.get("at")),
        invalidations=tuple(invalidation_from_json(i) for i in data.get("invalidations") or ()),
        conflicts=tuple(conflict_from_json(c) for c in data.get("conflicts") or ()),
        suppressed=int(data.get("suppressed", 0) or 0),
        degraded=tuple(str(d) for d in data.get("degraded") or ()),
    )


def event_from_json(raw: object) -> Event:
    data = _dict(raw)
    return Event(
        kind=EventKind(str(data.get("kind", "note"))),
        at=parse_datetime(data.get("at")),
        agent_key=str(data.get("agent_key", "")),
        repo_root=str(data.get("repo_root", "")),
        payload=_dict(data.get("payload")),
        idempotency_key=str(data.get("idempotency_key", "")),
        seq=int(data.get("seq", 0) or 0),
        schema=str(data.get("schema", "sincelast/0.1")),
    )


def observation_from_json(raw: object) -> Observation | None:
    """An OBSERVE or REFRESH payload. ``None`` when it does not match the contract.

    Skipping rather than raising matches the store: a row that does not decode stays in the
    log to be inspected, it simply is not a dependency.
    """
    data = _dict(raw)
    revision = revision_from_json(data.get("revision"))
    at = data.get("at")
    if revision is None or at is None or "agent" not in data:
        return None
    return Observation(
        agent=agent_from_json(data.get("agent")),
        resource=resource_from_json(data.get("resource")),
        revision=revision,
        at=parse_datetime(at),
        kind=ObservationKind(str(data.get("kind", "read"))),
        source=Source(str(data.get("source", "hook"))),
        tool_use_id=None if data.get("tool_use_id") is None else str(data["tool_use_id"]),
    )


def write_intent_from_json(raw: object) -> WriteIntent | None:
    data = _dict(raw)
    at = data.get("at")
    if at is None or "agent" not in data:
        return None
    ttl = data.get("ttl_s")
    return WriteIntent(
        agent=agent_from_json(data.get("agent")),
        resource=resource_from_json(data.get("resource")),
        at=parse_datetime(at),
        ttl_s=float(ttl) if isinstance(ttl, (int, float)) else 900.0,
        source=Source(str(data.get("source", "declared"))),
        note=None if data.get("note") is None else str(data["note"]),
    )


def load_document() -> dict[str, Any]:
    """Raw fixture. Kept separate from the typed accessors so a test can assert round-trip."""
    with DEMO_PATH.open(encoding="utf-8") as handle:
        loaded = json.load(handle)
    return loaded if isinstance(loaded, dict) else {}


def demo_check() -> CoherenceCheck:
    return check_from_json(load_document().get("check"))


def demo_events() -> list[Event]:
    return [event_from_json(e) for e in load_document().get("events") or ()]


def demo_agents() -> dict[str, AgentIdentity]:
    """Keyed by ``AgentIdentity.key`` so it joins against ``Event.agent_key``."""
    agents = (agent_from_json(a) for a in _dict(load_document().get("agents")).values())
    return {agent.key: agent for agent in agents}


def demo_repo_root() -> str:
    return str(load_document().get("repo_root", ""))


def demo_now() -> datetime:
    return parse_datetime(load_document().get("now"))


def demo_doctor() -> tuple[bool, list[str]]:
    """The interesting case: hooks configured, reads not arriving. See ARCHITECTURE.md."""
    block = _dict(load_document().get("doctor"))
    return bool(block.get("ok", False)), [str(r) for r in block.get("reasons") or ()]


def demo_observations() -> list[Observation]:
    """Live read dependencies, rebuilt from the fixture's own OBSERVE events."""
    found = (observation_from_json(e.payload) for e in demo_events() if e.kind is EventKind.OBSERVE)
    return [observation for observation in found if observation is not None]


def demo_write_intents() -> list[WriteIntent]:
    found = (
        write_intent_from_json(e.payload) for e in demo_events() if e.kind is EventKind.WRITE_INTENT
    )
    return [intent for intent in found if intent is not None]
