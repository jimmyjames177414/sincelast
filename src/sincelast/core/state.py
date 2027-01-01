"""Projection of the event log into current state, and the payload codecs it shares.

Pure: a list of events and a ``now``, in; a value, out. No filesystem, no clock, no
process probing. That is what lets the whole projection be tested from ``make_event``
fixtures, and it is why liveness of a *process* is injected as a callable rather than
imported -- ``liveness.is_alive`` touches the machine, and a function that touches the
machine cannot be replayed.

## Payload contract

An event's payload is the ``to_json()`` of the model entity it carries. That is the whole
contract, and it round-trips:

| Event kind | Payload |
|---|---|
| ``observe`` / ``refresh`` | ``Observation.to_json()`` |
| ``write_intent`` | ``WriteIntent.to_json()`` |
| ``decision`` | ``Decision.to_json()`` |
| ``lease_acquire`` / ``lease_release`` | ``Lease.to_json()`` |
| ``session_start`` / ``session_end`` | ``{"agent": AgentIdentity.to_json()}`` |

Every decoder returns ``None`` on a payload it cannot read rather than raising. A malformed
payload is a bug in the producer, but it reaches this code inside a hook process, and a
hook that dies can interfere with the agent it is supposed to be protecting. The event
stays in the log where it can be inspected; it simply does not become a dependency.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from ..config import Config
from ..events import Event, EventKind
from ..identity import AgentIdentity
from ..model import (
    ABSENT,
    Decision,
    DecisionStatus,
    Lease,
    Observation,
    ObservationKind,
    Resource,
    Revision,
    Source,
    WriteIntent,
)

READ_KINDS = (EventKind.OBSERVE, EventKind.REFRESH)
"""A refresh *is* a read -- it is the re-read that closes an invalidation -- so it counts as
a dependency exactly like an observation, and supersedes an earlier read of the same
resource at the same revision."""


# --------------------------------------------------------------------------- time


def to_utc(value: datetime) -> datetime:
    """Normalise to aware UTC, assuming UTC for a naive input.

    Mixing naive and aware datetimes raises ``TypeError`` on comparison, and the comparison
    in question is ``WriteIntent.is_live(now)`` running inside a hook. Assuming UTC for a
    naive timestamp is wrong by at most a timezone offset; raising is wrong by the whole
    feature.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def epoch_seconds(value: datetime) -> float:
    return to_utc(value).timestamp()


def parse_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return to_utc(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        return to_utc(datetime.fromisoformat(text))
    except ValueError:
        return None


# --------------------------------------------------------------------------- codecs


def _mapping(value: object) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


def decode_identity(raw: object) -> AgentIdentity | None:
    data = _mapping(raw)
    if data is None:
        return None
    provider, session_id = data.get("provider"), data.get("session_id")
    if not isinstance(provider, str) or not isinstance(session_id, str):
        return None
    pid = data.get("pid")
    create_time = data.get("create_time")
    return AgentIdentity(
        provider=provider,
        session_id=session_id,
        pid=pid if isinstance(pid, int) else None,
        create_time=float(create_time) if isinstance(create_time, (int, float)) else None,
        agent_id=_opt_str(data.get("agent_id")),
        agent_type=_opt_str(data.get("agent_type")),
        label=_opt_str(data.get("label")),
    )


def _opt_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def decode_resource(raw: object) -> Resource | None:
    data = _mapping(raw)
    if data is None:
        return None
    repo_root, path = data.get("repo_root"), data.get("path")
    if not isinstance(repo_root, str) or not isinstance(path, str):
        return None
    return Resource(repo_root=repo_root, path=path)


def decode_revision(raw: object) -> Revision | None:
    data = _mapping(raw)
    if data is None:
        return None
    value = data.get("value")
    if not isinstance(value, str):
        return None
    kind = data.get("kind")
    return Revision(value=value, kind=kind if isinstance(kind, str) else "content")


def _enum(cls: Any, raw: object, fallback: Any) -> Any:
    try:
        return cls(raw)
    except ValueError:
        return fallback


def decode_observation(payload: Mapping[str, Any]) -> Observation | None:
    agent = decode_identity(payload.get("agent"))
    resource = decode_resource(payload.get("resource"))
    revision = decode_revision(payload.get("revision"))
    at = parse_datetime(payload.get("at"))
    if agent is None or resource is None or revision is None or at is None:
        return None
    return Observation(
        agent=agent,
        resource=resource,
        revision=revision,
        at=at,
        kind=_enum(ObservationKind, payload.get("kind"), ObservationKind.READ),
        source=_enum(Source, payload.get("source"), Source.HOOK),
        tool_use_id=_opt_str(payload.get("tool_use_id")),
    )


def decode_write_intent(payload: Mapping[str, Any]) -> WriteIntent | None:
    agent = decode_identity(payload.get("agent"))
    resource = decode_resource(payload.get("resource"))
    at = parse_datetime(payload.get("at"))
    if agent is None or resource is None or at is None:
        return None
    ttl = payload.get("ttl_s")
    return WriteIntent(
        agent=agent,
        resource=resource,
        at=at,
        ttl_s=float(ttl) if isinstance(ttl, (int, float)) else 900.0,
        source=_enum(Source, payload.get("source"), Source.DECLARED),
        note=_opt_str(payload.get("note")),
    )


def decode_decision(payload: Mapping[str, Any]) -> Decision | None:
    author = decode_identity(payload.get("author"))
    at = parse_datetime(payload.get("at"))
    identifier, text = payload.get("id"), payload.get("text")
    if author is None or at is None or not isinstance(identifier, str) or not isinstance(text, str):
        return None
    return Decision(
        id=identifier,
        text=text,
        scope=_str_tuple(payload.get("scope")),
        author=author,
        at=at,
        evidence=_str_tuple(payload.get("evidence")),
        status=_enum(DecisionStatus, payload.get("status"), DecisionStatus.ACTIVE),
        superseded_by=_opt_str(payload.get("superseded_by")),
        source=_enum(Source, payload.get("source"), Source.DECLARED),
    )


def decode_lease(payload: Mapping[str, Any]) -> Lease | None:
    owner = decode_identity(payload.get("owner"))
    acquired_at = parse_datetime(payload.get("acquired_at"))
    resource, token = payload.get("resource"), payload.get("token")
    if owner is None or acquired_at is None or not isinstance(resource, str):
        return None
    if not isinstance(token, int) or isinstance(token, bool):
        return None
    ttl = payload.get("ttl_s")
    return Lease(
        resource=resource,
        owner=owner,
        token=token,
        acquired_at=acquired_at,
        ttl_s=float(ttl) if isinstance(ttl, (int, float)) else 600.0,
    )


def _str_tuple(raw: object) -> tuple[str, ...]:
    if isinstance(raw, str) or not isinstance(raw, Sequence):
        return ()
    return tuple(item for item in raw if isinstance(item, str))


def identity_in(payload: Mapping[str, Any]) -> AgentIdentity | None:
    """Recover whichever identity an event's payload happens to carry."""
    for field in ("agent", "author", "owner"):
        identity = decode_identity(payload.get(field))
        if identity is not None:
            return identity
    return None


# --------------------------------------------------------------------------- collapse


def collapse_reads(observations: Sequence[Observation]) -> list[Observation]:
    """Keep the most recent read of each resource *at each revision*.

    Reads outnumber every other event by orders of magnitude -- an agent re-reads the same
    unchanged file a dozen times in a turn -- and this is the main control on that volume.

    Note what is deliberately *not* collapsed: two reads of one resource at two different
    revisions stay as two observations. That is information the consumer needs and cannot
    reconstruct, because the later one is a Refresh and closes an invalidation the earlier
    one would raise. A consumer asking "is this agent's understanding current" must take the
    latest observation per *resource*; this function will not have made that choice for it.
    """
    newest: dict[tuple[str, str, str], Observation] = {}
    for observation in observations:
        key = (
            observation.resource.repo_root,
            observation.resource.path,
            observation.revision.value,
        )
        current = newest.get(key)
        if current is None or to_utc(observation.at) >= to_utc(current.at):
            newest[key] = observation
    return sorted(newest.values(), key=lambda o: (to_utc(o.at), o.resource.path))


def collapse_intents(intents: Sequence[WriteIntent]) -> list[WriteIntent]:
    """One intent per agent per resource, the most recent.

    An agent that declares twice on one file has one intention, not two. Returning both
    would let a collision detector report an agent as colliding with itself, and the newest
    intent's TTL is the only one that decides anything anyway.
    """
    newest: dict[tuple[str, str, str], WriteIntent] = {}
    for intent in intents:
        key = (intent.agent.key, intent.resource.repo_root, intent.resource.path)
        current = newest.get(key)
        if current is None or to_utc(intent.at) >= to_utc(current.at):
            newest[key] = intent
    return sorted(newest.values(), key=lambda i: (to_utc(i.at), i.resource.path))


def close_written(intents: Sequence[WriteIntent], events: Iterable[Event]) -> list[WriteIntent]:
    """Drop every intent whose own agent has since finished writing that resource.

    An intent says a write is about to land. Once the hook has seen it land it is a change,
    and holding on to the intent until its TTL would report a collision with a write that is
    already in the file.
    """
    landed: dict[tuple[str, str, str], datetime] = {}
    for event in events:
        if event.kind is not EventKind.CHANGE:
            continue
        by = decode_identity(event.payload.get("by"))
        resource = decode_resource(event.payload.get("resource"))
        if by is None or resource is None:
            continue
        key = (by.key, resource.repo_root, resource.path)
        landed[key] = max(landed.get(key, to_utc(event.at)), to_utc(event.at))
    return [
        intent
        for intent in intents
        if (key := (intent.agent.key, intent.resource.repo_root, intent.resource.path))
        not in landed
        or to_utc(intent.at) > landed[key]
    ]


# --------------------------------------------------------------------------- knowledge


@dataclasses.dataclass(frozen=True)
class Knowledge:
    """What one agent last knew one resource to hold."""

    observation: Observation
    """Its last read, or a later write of its own that was made on top of what it knew."""
    touched_at: datetime
    """Its last read or write, whichever came later."""
    written_over: bool = False
    """It has written since, and not on top of what it knew."""
    lost: Revision | None = None
    """The content it wrote over unread, or ``ABSENT``. ``None`` when that was not recorded."""


def project_knowledge(
    events: Iterable[Event], agent_key: str, repo_root: str
) -> dict[str, Knowledge]:
    """What this agent knows each resource to hold, keyed by path.

    **The rule.** A change belongs to somebody else unless the agent's own hooks prove that it
    made it itself. A write of its own moves its knowledge forward only when the content just
    before the write was what it had last read or written, or when there was no file and it
    knew of none; any other write leaves its knowledge where it was, until it reads again.

    So what is not certain counts as somebody else's: a write whose hook did not say what was
    there before, one through the shell, one over a file that a peer had changed.
    """
    known: dict[str, Knowledge] = {}
    intents: dict[str, Mapping[str, Any]] = {}
    for event in events:
        if event.agent_key != agent_key:
            continue
        payload = event.payload
        call = _opt_str(payload.get("tool_use_id"))

        if event.kind in READ_KINDS:
            read = decode_observation(payload)
            if read is None or read.resource.repo_root != repo_root:
                continue
            current = known.get(read.resource.path)
            # Hooks of parallel calls can be stored in the wrong order.
            if current is None or to_utc(read.at) >= to_utc(current.observation.at):
                known[read.resource.path] = Knowledge(read, to_utc(read.at))
        elif event.kind is EventKind.WRITE_INTENT and call:
            intents[call] = payload
        elif event.kind is EventKind.CHANGE:
            by = decode_identity(payload.get("by"))
            resource = decode_resource(payload.get("resource"))
            if by is None or by.key != agent_key or resource is None:
                continue
            if resource.repo_root != repo_root:
                continue
            before = _content_written_over(intents.get(call or ""), payload)
            after = decode_revision(payload.get("after"))
            at = to_utc(event.at)
            current = known.get(resource.path)
            if current is None:
                on_top = before == ABSENT
            else:
                on_top = not current.written_over and before == current.observation.revision
            if on_top and after is not None:
                written = Observation(
                    agent=by, resource=resource, revision=after, at=at, kind=ObservationKind.WRITE
                )
                known[resource.path] = Knowledge(written, at)
            elif current is not None:
                known[resource.path] = dataclasses.replace(
                    current,
                    touched_at=at,
                    written_over=True,
                    lost=current.lost if current.written_over else before,
                )
    return known


def _content_written_over(
    intent: Mapping[str, Any] | None, change: Mapping[str, Any]
) -> Revision | None:
    """What a write replaced, or None when the hooks cannot say.

    ``before`` was hashed by the hook that ran ahead of the write. The user may have been asked
    for permission after that, so where the tool itself reports the text it replaced, that has
    the last word.
    """
    if intent is None:
        return None
    replaced = _opt_str(change.get("replaced_text"))
    expected = _opt_str(intent.get("before_text"))
    if replaced and expected and replaced != expected:
        return Revision(value=replaced)
    return decode_revision(intent.get("before"))


# --------------------------------------------------------------------------- ledgers


def fold_decisions(decisions: Iterable[Decision], *, active_only: bool = True) -> list[Decision]:
    """Latest event per decision id wins; ``active_only`` drops the ones no longer in force.

    A decision that names its successor is not active even if its own status still says so.
    The two say the same thing and disagreeing about which one is authoritative is how a
    ledger starts reporting constraints that were lifted.
    """
    latest: dict[str, Decision] = {}
    for decision in decisions:
        latest[decision.id] = decision
    ordered = sorted(latest.values(), key=lambda d: (to_utc(d.at), d.id))
    if not active_only:
        return ordered
    return [
        decision
        for decision in ordered
        if decision.status is DecisionStatus.ACTIVE and decision.superseded_by is None
    ]


def fold_leases(
    pairs: Iterable[tuple[Lease, bool]], *, now: datetime, held_only: bool = True
) -> list[Lease]:
    """Latest acquire or release per resource. ``pairs`` is ``(lease, was_released)``."""
    latest: dict[str, tuple[Lease, bool]] = {}
    for lease, released in pairs:
        latest[lease.resource] = (lease, released)
    ordered = sorted(latest.values(), key=lambda pair: pair[0].resource)
    if not held_only:
        return [lease for lease, _ in ordered]
    moment = to_utc(now)
    return [lease for lease, released in ordered if not released and lease.is_live(moment)]


# --------------------------------------------------------------------------- projection


@dataclasses.dataclass(frozen=True)
class AgentState:
    """One agent as the log last saw it."""

    agent_key: str
    identity: AgentIdentity | None
    first_seen: datetime
    last_seen: datetime
    ended: bool
    live: bool
    dependencies: tuple[Observation, ...] = ()

    def to_json(self) -> dict[str, Any]:
        return {
            "agent_key": self.agent_key,
            "identity": self.identity.to_json() if self.identity else None,
            "first_seen": self.first_seen.isoformat(),
            "last_seen": self.last_seen.isoformat(),
            "ended": self.ended,
            "live": self.live,
            "dependencies": [d.to_json() for d in self.dependencies],
        }


@dataclasses.dataclass(frozen=True)
class ProjectedState:
    """Current state, as of ``at``, derived from nothing but the events handed in."""

    at: datetime
    repo_root: str | None
    agents: tuple[AgentState, ...] = ()
    write_intents: tuple[WriteIntent, ...] = ()
    decisions: tuple[Decision, ...] = ()
    leases: tuple[Lease, ...] = ()
    undecodable: int = 0
    """Events whose payload did not match the contract above. Reported as a count for the
    same reason ``CoherenceCheck.suppressed`` is: silence and 'nothing was wrong' must not
    look alike."""

    @property
    def live_agents(self) -> tuple[AgentState, ...]:
        return tuple(agent for agent in self.agents if agent.live)

    def agent(self, agent_key: str) -> AgentState | None:
        return next((a for a in self.agents if a.agent_key == agent_key), None)

    def to_json(self) -> dict[str, Any]:
        return {
            "at": self.at.isoformat(),
            "repo_root": self.repo_root,
            "agents": [a.to_json() for a in self.agents],
            "write_intents": [i.to_json() for i in self.write_intents],
            "decisions": [d.to_json() for d in self.decisions],
            "leases": [lease.to_json() for lease in self.leases],
            "undecodable": self.undecodable,
        }


@dataclasses.dataclass
class _AgentAccumulator:
    agent_key: str
    identity: AgentIdentity | None
    first_seen: datetime
    last_seen: datetime
    ended: bool = False
    reads: list[Observation] = dataclasses.field(default_factory=list)


def project_state(
    events: Sequence[Event],
    *,
    now: datetime,
    config: Config | None = None,
    repo_root: str | None = None,
    is_alive: Callable[[int | None, float | None], bool] | None = None,
) -> ProjectedState:
    """Fold the log into current state.

    ``is_alive`` is optional and defaults to not being consulted at all. Without it an agent
    is judged live by the log alone -- it has not ended and it has been heard from inside
    ``heartbeat_stale_s``. Supply ``liveness.is_alive`` and a closed terminal is caught
    immediately rather than after the heartbeat window: that is scenario S5, the dead
    claimant whose write intent otherwise blocks a live agent until its TTL runs out.
    """
    settings = config or Config()
    moment = to_utc(now)
    read_cutoff = moment.timestamp() - settings.dependency_ttl_s
    heartbeat_cutoff = moment.timestamp() - settings.heartbeat_stale_s

    agents: dict[str, _AgentAccumulator] = {}
    intents: list[WriteIntent] = []
    decisions: dict[str, Decision] = {}
    leases: dict[str, tuple[Lease, bool]] = {}
    undecodable = 0

    for event in events:
        if repo_root is not None and event.repo_root != repo_root:
            continue
        at = to_utc(event.at)
        accumulator = agents.get(event.agent_key)
        if accumulator is None:
            accumulator = _AgentAccumulator(
                agent_key=event.agent_key, identity=None, first_seen=at, last_seen=at
            )
            agents[event.agent_key] = accumulator
        accumulator.first_seen = min(accumulator.first_seen, at)
        accumulator.last_seen = max(accumulator.last_seen, at)
        if accumulator.identity is None:
            accumulator.identity = identity_in(event.payload)

        if event.kind is EventKind.SESSION_END:
            accumulator.ended = True
        elif event.kind in READ_KINDS:
            observation = decode_observation(event.payload)
            if observation is None:
                undecodable += 1
            elif repo_root is not None and observation.resource.repo_root != repo_root:
                # The event is scoped to this tree but the resource belongs to another one.
                # A worktree shares every repo-relative path with its repository, so counting
                # it here would answer a question about one tree with a read from the other.
                undecodable += 1
            elif at.timestamp() >= read_cutoff:
                accumulator.reads.append(observation)
        elif event.kind is EventKind.WRITE_INTENT:
            intent = decode_write_intent(event.payload)
            if intent is None:
                undecodable += 1
            else:
                intents.append(intent)
        elif event.kind is EventKind.DECISION:
            decision = decode_decision(event.payload)
            if decision is None:
                undecodable += 1
            else:
                decisions[decision.id] = decision
        elif event.kind in (EventKind.LEASE_ACQUIRE, EventKind.LEASE_RELEASE):
            lease = decode_lease(event.payload)
            if lease is None:
                undecodable += 1
            else:
                leases[lease.resource] = (lease, event.kind is EventKind.LEASE_RELEASE)

    projected_agents = tuple(
        AgentState(
            agent_key=accumulator.agent_key,
            identity=accumulator.identity,
            first_seen=accumulator.first_seen,
            last_seen=accumulator.last_seen,
            ended=accumulator.ended,
            live=_agent_is_live(accumulator, heartbeat_cutoff, is_alive),
            dependencies=tuple(collapse_reads(accumulator.reads)),
        )
        for accumulator in sorted(agents.values(), key=lambda a: a.agent_key)
    )

    live_intents = tuple(
        intent
        for intent in close_written(collapse_intents(intents), events)
        if intent.is_live(moment) and _process_not_dead(intent.agent, is_alive)
    )
    active_decisions = tuple(fold_decisions(decisions.values()))
    held_leases = tuple(fold_leases(leases.values(), now=moment))

    return ProjectedState(
        at=moment,
        repo_root=repo_root,
        agents=projected_agents,
        write_intents=live_intents,
        decisions=active_decisions,
        leases=held_leases,
        undecodable=undecodable,
    )


def _agent_is_live(
    accumulator: _AgentAccumulator,
    heartbeat_cutoff: float,
    is_alive: Callable[[int | None, float | None], bool] | None,
) -> bool:
    if accumulator.ended:
        return False
    if accumulator.last_seen.timestamp() < heartbeat_cutoff:
        return False
    return _process_not_dead(accumulator.identity, is_alive)


def _process_not_dead(
    identity: AgentIdentity | None,
    is_alive: Callable[[int | None, float | None], bool] | None,
) -> bool:
    """Whether the owning process is *known* to be gone.

    Absence of evidence is not evidence of absence. With no probe supplied, or no pid, or
    no ``create_time``, the answer is "not known to be dead" and the TTL remains the only
    bound. The ``create_time`` guard is not optional: ``is_alive`` is pid-reuse safe and so
    returns False when it has no creation time to match against, which is the right answer
    to "is this definitely the same process" and the wrong one to "should this claim be
    thrown away". Only a positive "that process is not the one that made this claim"
    removes it.
    """
    if is_alive is None or identity is None:
        return True
    if identity.pid is None or identity.create_time is None:
        return True
    return is_alive(identity.pid, identity.create_time)
