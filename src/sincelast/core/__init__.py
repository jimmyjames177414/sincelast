"""Layer 2 -- event store and coherence state. OWNER: implementation agent 2.

No daemon, by decision rather than by omission: hook processes open the store and append
directly, the CLI opens it and reads. See ``store.py`` for why, and ``schema.py`` for the
concurrency properties that make it possible.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from ..config import Config
from ..events import Event
from ..model import Decision, Lease, Observation, WriteIntent
from .liveness import Liveness, is_alive, is_dead, probe, psutil_available
from .state import AgentState, ProjectedState, project_state

__all__ = [
    "AgentState",
    "EventStore",
    "Liveness",
    "ProjectedState",
    "is_alive",
    "is_dead",
    "open_store",
    "probe",
    "project_state",
    "psutil_available",
]


class EventStore:
    """Append-only, ordered, idempotent, crash-safe. Concurrent writers are the norm:
    several hook processes append at once, so ``seq`` is assigned here and never by a caller."""

    def append(self, events: Sequence[Event]) -> list[Event]:
        """Assign ``seq`` and persist. Returns what was stored; an event whose
        ``idempotency_key`` is already present is returned unchanged and not duplicated."""
        raise NotImplementedError

    def read_since(self, seq: int, *, repo_root: str | None = None) -> Iterable[Event]:
        raise NotImplementedError

    def observations(self, agent_key: str, *, repo_root: str, since_s: float) -> list[Observation]:
        """Live read dependencies for one agent."""
        raise NotImplementedError

    def write_intents(self, *, repo_root: str, live_only: bool = True) -> list[WriteIntent]:
        raise NotImplementedError

    def next_token(self, scope: str) -> int:
        """Allocate the next fencing token for ``scope``. Strictly increasing, never reused.

        Here for the same reason ``seq`` is: several processes contend and only the store can
        order them. ``max(existing) + 1`` computed by a caller is a read-modify-write race,
        and two holders carrying the same token make the fencing comparison prove nothing."""
        raise NotImplementedError

    def decisions(self, *, repo_root: str, active_only: bool = True) -> list[Decision]:
        """The decision ledger, latest event per id. One decoder, so none can drift."""
        raise NotImplementedError

    def leases(self, *, repo_root: str, held_only: bool = True) -> list[Lease]:
        """Leases, latest acquire or release per resource."""
        raise NotImplementedError

    def compact(self, *, keep_s: float) -> int:
        """Drop superseded observations. Reads dominate volume by orders of magnitude."""
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


def open_store(config: Config) -> EventStore:
    """Open (creating if needed) the event log under ``config.state_dir``.

    Raises :class:`~sincelast.errors.StoreUnavailable` when the directory cannot be created
    or the database is unreadable. Callers on a hook path must catch it and degrade -- a
    hook that dies can interfere with the agent it is meant to protect.
    """
    from .store import SqliteEventStore

    return SqliteEventStore(config)
