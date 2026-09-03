"""Layer 4 -- relevance, collisions, decisions, leases. OWNER: implementation agent 4.

`classify` is a pure function: same inputs, same output, no clock and no I/O. Time-relative
judgements use the ``now`` argument.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from ..model import (
    Change,
    CoherenceCheck,
    Conflict,
    Decision,
    Invalidation,
    Observation,
    WriteIntent,
)

__all__ = ["build_check", "classify", "detect_collisions", "detect_decision_conflicts"]


def classify(observation: Observation, change: Change) -> Invalidation | None:
    """Decide whether a peer change invalidates one observation, and how much it matters.

    Returns None when it does not. Every returned Invalidation carries a ``signal`` and a
    ``reason`` a human can check -- a severity with no explanation is a horoscope, and the
    fastest way to make agents ignore this tool is one confident false alarm.
    """
    raise NotImplementedError


def detect_collisions(intents: Sequence[WriteIntent], now: datetime) -> list[Conflict]:
    """Two live agents intending to write the same resource. Expired intents do not count."""
    raise NotImplementedError


def detect_decision_conflicts(
    decisions: Sequence[Decision], text: str, resources: Sequence[str]
) -> list[Conflict]:
    raise NotImplementedError


def build_check(
    *,
    agent_key: str,
    invalidations: Sequence[Invalidation],
    conflicts: Sequence[Conflict],
    considered: int,
    now: datetime,
    degraded: Sequence[str] = (),
) -> CoherenceCheck:
    """Assemble the answer, ordering by relevance and reporting what was suppressed."""
    raise NotImplementedError
