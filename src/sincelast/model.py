"""Shared entity contract. Principal-owned; implementation layers import, never edit.

Frozen dataclasses with no behaviour beyond serialisation and a little arithmetic. Nothing
here touches the filesystem, git, a socket or the clock, which is what lets the relevance
engine and the CLI be tested entirely from fixtures.
"""

from __future__ import annotations

import dataclasses
import enum
from datetime import datetime, timedelta
from typing import Any

from .identity import AgentIdentity

SPEC_VERSION = "sincelast/0.1"


# --------------------------------------------------------------------------- enums


class Source(enum.Enum):
    """How we learned something. The honesty axis for this project.

    An invalidation derived from a hook payload and one guessed from a heuristic must never
    render identically: a false STALE teaches agents to ignore the tool, which is the one
    outcome that makes it worse than useless.
    """

    HOOK = "hook"
    """A provider hook payload. Authoritative for reads -- the only way to see them."""

    GIT = "git"
    """Observed in the repository. Authoritative for changes, and needs no cooperation."""

    PROVIDER = "provider"
    """A provider CLI or session file."""

    DECLARED = "declared"
    """The agent said so: a write intent, a decision. True as a statement of intent, not
    as a statement about the world."""

    INFERRED = "inferred"
    """A heuristic. Always carries a reason and is never rendered as certain."""


class ObservationKind(enum.Enum):
    READ = "read"
    SEARCH = "search"
    """Grep/Glob. Weaker than READ: the agent saw that a file matched, not its contents."""
    LIST = "list"
    WRITE = "write"
    """The agent left this content there itself. Derived from its own writes, never logged."""


class CoherenceState(enum.Enum):
    """The state of one dependency. Four values, deliberately.

    ``OWNED`` belongs to a lease, not to a dependency, and ``INVALID`` is not separable from
    ``STALE`` by any evidence available here -- see COHERENCE-THESIS.md.
    """

    CURRENT = "CURRENT"
    STALE = "STALE"
    CONTESTED = "CONTESTED"
    UNKNOWN = "UNKNOWN"
    """No read record exists. Must never be defaulted to CURRENT: 'we have no record for
    you' and 'your read is still valid' are different answers and only one is safe."""


class Relevance(enum.Enum):
    CRITICAL = "CRITICAL"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    NONE = "NONE"

    @property
    def rank(self) -> int:
        return ["CRITICAL", "HIGH", "MEDIUM", "LOW", "NONE"].index(self.value)


class RelevanceSignal(enum.Enum):
    """Why something was classified as it was. Every classification names one."""

    SAME_RESOURCE = "same_resource"
    SAME_SYMBOL = "same_symbol"
    DIFFERENT_SYMBOL = "different_symbol"
    WRITE_INTENT_OVERLAP = "write_intent_overlap"
    DECISION_SCOPE = "decision_scope"
    TEST_FOR_RESOURCE = "test_for_resource"
    BASE_MOVED = "base_moved"
    NO_SIGNAL = "no_signal"


class ActionKind(enum.Enum):
    """What an agent is about to do. Severity drives how hard the check pushes back."""

    EDIT = "edit"
    COMMIT = "commit"
    MERGE = "merge"
    DEPLOY = "deploy"
    MIGRATE = "migrate"
    DELETE = "delete"
    OTHER = "other"


class ConflictKind(enum.Enum):
    """The four things that look alike and are not. See COHERENCE-THESIS.md."""

    STALE_CONTEXT = "stale_context"
    WRITE_COLLISION = "write_collision"
    DECISION_CONFLICT = "decision_conflict"
    LEASE_CONTENTION = "lease_contention"


class DecisionStatus(enum.Enum):
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    WITHDRAWN = "withdrawn"


# --------------------------------------------------------------------------- entities


@dataclasses.dataclass(frozen=True)
class Revision:
    """What a resource's content was at a moment.

    Never a commit sha alone: a dirty working tree has no commit that describes it, and the
    stale-context problem lives almost entirely in uncommitted state.
    """

    value: str
    """``sha256:...`` for content, or a git blob/commit oid."""
    kind: str = "content"
    """content | blob | commit"""

    def to_json(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


ABSENT = Revision(value="absent", kind="absent")
"""There was no file. Not the same as ``None``, which means that nobody looked."""


@dataclasses.dataclass(frozen=True)
class Resource:
    repo_root: str
    path: str
    """Repo-relative, POSIX separators, from ``identity.resource_key``."""

    @property
    def key(self) -> str:
        return f"{self.repo_root}::{self.path}"

    def to_json(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class Observation:
    """An agent consumed a resource at a revision. The left-hand side of coherence."""

    agent: AgentIdentity
    resource: Resource
    revision: Revision
    at: datetime
    kind: ObservationKind = ObservationKind.READ
    source: Source = Source.HOOK
    tool_use_id: str | None = None
    """Provider-supplied idempotency key. A retried hook must not duplicate the record."""

    def to_json(self) -> dict[str, Any]:
        return {
            "agent": self.agent.to_json(),
            "resource": self.resource.to_json(),
            "revision": self.revision.to_json(),
            "at": self.at.isoformat(),
            "kind": self.kind.value,
            "source": self.source.value,
            "tool_use_id": self.tool_use_id,
        }


@dataclasses.dataclass(frozen=True)
class Change:
    """A resource moved from one revision to another."""

    resource: Resource
    before: Revision | None
    after: Revision | None
    """``None`` on either side means created or deleted. Both None is not a Change."""
    at: datetime
    by: AgentIdentity | None = None
    """``None`` when the change could not be attributed -- a shell command, an editor, a
    peer with no hook surface. Unattributed changes still invalidate."""
    source: Source = Source.GIT
    tool_use_id: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "resource": self.resource.to_json(),
            "before": self.before.to_json() if self.before else None,
            "after": self.after.to_json() if self.after else None,
            "at": self.at.isoformat(),
            "by": self.by.to_json() if self.by else None,
            "source": self.source.value,
            "tool_use_id": self.tool_use_id,
        }


@dataclasses.dataclass(frozen=True)
class WriteIntent:
    """A declared intention to modify, captured before the edit lands."""

    agent: AgentIdentity
    resource: Resource
    at: datetime
    ttl_s: float = 900.0
    source: Source = Source.DECLARED
    note: str | None = None

    def expires_at(self) -> datetime:
        return self.at + timedelta(seconds=self.ttl_s)

    def is_live(self, now: datetime) -> bool:
        return now < self.expires_at()

    def to_json(self) -> dict[str, Any]:
        return {
            "agent": self.agent.to_json(),
            "resource": self.resource.to_json(),
            "at": self.at.isoformat(),
            "ttl_s": self.ttl_s,
            "source": self.source.value,
            "note": self.note,
        }


@dataclasses.dataclass(frozen=True)
class Invalidation:
    """A specific dependency no longer matches reality, with the evidence and the reason.

    ``reason`` is mandatory and is prose a human can check. A relevance level with no
    explanation is a horoscope.
    """

    agent: AgentIdentity
    resource: Resource
    observed: Revision
    current: Revision | None
    change: Change
    relevance: Relevance
    signal: RelevanceSignal
    reason: str
    state: CoherenceState = CoherenceState.STALE
    observed_at: datetime | None = None

    def __post_init__(self) -> None:
        if not self.reason.strip():
            raise ValueError("an Invalidation must state its reason")

    @property
    def id(self) -> str:
        return f"{self.agent.key}|{self.resource.key}|{self.change.at.isoformat()}"

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "agent": self.agent.to_json(),
            "resource": self.resource.to_json(),
            "observed": self.observed.to_json(),
            "current": self.current.to_json() if self.current else None,
            "change": self.change.to_json(),
            "relevance": self.relevance.value,
            "signal": self.signal.value,
            "reason": self.reason,
            "state": self.state.value,
            "observed_at": self.observed_at.isoformat() if self.observed_at else None,
        }


@dataclasses.dataclass(frozen=True)
class Decision:
    """A recorded architectural constraint. Not every model utterance is one."""

    id: str
    text: str
    scope: tuple[str, ...]
    """Glob patterns, repo-relative."""
    author: AgentIdentity
    at: datetime
    evidence: tuple[str, ...] = ()
    status: DecisionStatus = DecisionStatus.ACTIVE
    superseded_by: str | None = None
    source: Source = Source.DECLARED

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "scope": list(self.scope),
            "author": self.author.to_json(),
            "at": self.at.isoformat(),
            "evidence": list(self.evidence),
            "status": self.status.value,
            "superseded_by": self.superseded_by,
            "source": self.source.value,
        }


@dataclasses.dataclass(frozen=True)
class Lease:
    """Time-bounded exclusive claim. Not novel and not claimed to be."""

    resource: str
    """A free-form name -- ``db-migration``, ``deploy:prod`` -- not necessarily a file."""
    owner: AgentIdentity
    token: int
    """Monotonic fencing token. A holder that resumes after expiry must be rejected."""
    acquired_at: datetime
    ttl_s: float = 600.0

    def expires_at(self) -> datetime:
        return self.acquired_at + timedelta(seconds=self.ttl_s)

    def is_live(self, now: datetime) -> bool:
        return now < self.expires_at()

    def to_json(self) -> dict[str, Any]:
        return {
            "resource": self.resource,
            "owner": self.owner.to_json(),
            "token": self.token,
            "acquired_at": self.acquired_at.isoformat(),
            "ttl_s": self.ttl_s,
        }


@dataclasses.dataclass(frozen=True)
class Conflict:
    kind: ConflictKind
    relevance: Relevance
    summary: str
    reason: str
    subjects: tuple[str, ...]
    evidence: tuple[str, ...] = ()
    signal: RelevanceSignal = RelevanceSignal.NO_SIGNAL
    """Why this was raised, in the same vocabulary an Invalidation uses.

    Added after the relevance layer reported that ``WRITE_INTENT_OVERLAP`` -- named as the
    strongest signal in the architecture -- had nowhere to be expressed: ``classify`` sees
    one observation against one change and never sees intents, and ``Conflict`` had no
    field for it. A signal that is documented as strongest and is unreachable in code is a
    specification error, not a limitation.
    """

    def __post_init__(self) -> None:
        if not self.reason.strip():
            raise ValueError("a Conflict must state its reason")

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "relevance": self.relevance.value,
            "summary": self.summary,
            "reason": self.reason,
            "subjects": list(self.subjects),
            "evidence": list(self.evidence),
            "signal": self.signal.value,
        }


@dataclasses.dataclass(frozen=True)
class CoherenceCheck:
    """The answer to 'is it safe for this agent to do this now?'"""

    agent: AgentIdentity
    action: ActionKind
    at: datetime
    invalidations: tuple[Invalidation, ...] = ()
    conflicts: tuple[Conflict, ...] = ()
    suppressed: int = 0
    """Peer events considered and judged irrelevant. Reported as a count so the user can
    see the filter working rather than wonder whether anything ran."""
    degraded: tuple[str, ...] = ()
    """Reasons the answer may be incomplete -- hooks not firing, a provider with no read
    surface. A confident 'COHERENT' from a system that cannot see is the worst output."""
    notes: tuple[str, ...] = ()
    """Why there was nothing to compare, when that is no reason for doubt. Said, never counted
    against the answer."""

    @property
    def coherent(self) -> bool:
        return not self.invalidations and not self.conflicts

    @property
    def worst(self) -> Relevance:
        items = [i.relevance for i in self.invalidations] + [c.relevance for c in self.conflicts]
        return min(items, key=lambda r: r.rank) if items else Relevance.NONE

    def to_json(self) -> dict[str, Any]:
        return {
            "agent": self.agent.to_json(),
            "action": self.action.value,
            "at": self.at.isoformat(),
            "coherent": self.coherent,
            "worst": self.worst.value,
            "invalidations": [i.to_json() for i in self.invalidations],
            "conflicts": [c.to_json() for c in self.conflicts],
            "suppressed": self.suppressed,
            "degraded": list(self.degraded),
            "notes": list(self.notes),
        }
