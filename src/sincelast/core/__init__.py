"""Layer 2 -- event store, daemon and coherence state. OWNER: implementation agent 2."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from ..config import Config
from ..events import Event
from ..model import Observation, WriteIntent

__all__ = ["EventStore", "open_store"]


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

    def compact(self, *, keep_s: float) -> int:
        """Drop superseded observations. Reads dominate volume by orders of magnitude."""
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


def open_store(config: Config) -> EventStore:
    raise NotImplementedError
