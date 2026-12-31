"""Planned-write collisions: two agents that both intend to write one resource.

Distinct from a stale read in every dimension that matters -- it is detected *before* either
write lands, both parties are affected rather than only the reader, and the resolution is
that one of them defers rather than that anyone re-reads. Keeping the four conflict kinds
apart is the difference between a useful signal and undifferentiated noise.

Pure: liveness is decided against the ``now`` passed in, never against a clock read here.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from ..identity import AgentIdentity
from ..model import Conflict, ConflictKind, Relevance, RelevanceSignal, WriteIntent
from .explain import order_conflicts


def family_key(agent: AgentIdentity) -> str:
    """Provider plus session, deliberately *without* ``agent_id``.

    A subagent's hook payload carries its parent's ``session_id``, so this folds a parent
    and its own children into one claimant. That is right for collisions and wrong for
    invalidation, and the two rules differ for a reason: a parent and its subagent do not
    race each other for a write -- the parent is blocked while the child runs -- but a
    subagent's *completed* write genuinely does invalidate a read the parent made earlier.
    ``rules._is_self`` therefore compares on ``AgentIdentity.key`` while this compares on the
    session, and neither is a shortcut for the other.
    """
    return f"{agent.provider}:{agent.session_id}"


def detect_collisions(intents: Sequence[WriteIntent], now: datetime) -> list[Conflict]:
    """Two live agents intending to write the same resource. Expired intents do not count.

    An expired intent is the dead-claimant case: an agent declares an intent and its
    terminal is closed, and without expiry that intent blocks a live agent forever.
    """
    live_by_resource: dict[str, list[WriteIntent]] = {}
    for intent in intents:
        if not intent.is_live(now):
            continue
        live_by_resource.setdefault(intent.resource.key, []).append(intent)

    conflicts: list[Conflict] = []
    for group in live_by_resource.values():
        families = {family_key(i.agent) for i in group}
        if len(families) < 2:
            continue
        resource = group[0].resource
        claimants = sorted({i.agent.display for i in group})
        conflicts.append(
            Conflict(
                kind=ConflictKind.WRITE_COLLISION,
                relevance=Relevance.HIGH,
                summary=f"{len(families)} agents intend to write {resource.path}",
                reason=(
                    f"{' and '.join(claimants)} each declared a live write intent on "
                    f"{resource.path}; neither write has been seen to land, so one of them should defer "
                    f"rather than both discovering it at merge"
                ),
                subjects=(resource.path,),
                evidence=tuple(sorted(families)),
                signal=RelevanceSignal.WRITE_INTENT_OVERLAP,
            )
        )
    return order_conflicts(conflicts)
