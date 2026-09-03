"""Layer 4 -- relevance, collisions, decisions, leases. OWNER: implementation agent 4.

`classify` is a pure function: same inputs, same output, no clock and no I/O. Time-relative
judgements use the ``now`` argument.

The same holds for everything else in this package. Nothing here reads the clock, the
filesystem, the environment, a socket or a subprocess; ``tests/test_relevance_rules.py``
asserts it by walking the AST of every module in the package against an import allowlist, so
the property is checked rather than promised.

Implementations live beside this file and can be imported directly where the four functions
below are too coarse:

* :mod:`~sincelast.relevance.rules` -- ``classify`` and the test-for-resource mapping
* :mod:`~sincelast.relevance.collisions` -- ``detect_collisions``
* :mod:`~sincelast.relevance.decisions` -- ``detect_decision_conflicts`` and the scope globs
* :mod:`~sincelast.relevance.leases` -- ``acquire`` / ``renew`` / ``release`` / ``check_fence``
* :mod:`~sincelast.relevance.explain` -- ordering and prose

See docs/relevance.md for what v0.1 can and cannot see.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from ..identity import AgentIdentity
from ..model import (
    ActionKind,
    Change,
    CoherenceCheck,
    Conflict,
    Decision,
    Invalidation,
    Observation,
    Relevance,
    WriteIntent,
)
from .collisions import detect_collisions as _detect_collisions
from .decisions import detect_decision_conflicts as _detect_decision_conflicts
from .explain import meets, order_conflicts, split_shown
from .rules import classify as _classify
from .rules import upgrade_for_write_intent

__all__ = ["build_check", "classify", "detect_collisions", "detect_decision_conflicts"]


def classify(observation: Observation, change: Change) -> Invalidation | None:
    """Decide whether a peer change invalidates one observation, and how much it matters.

    Returns None when it does not. Every returned Invalidation carries a ``signal`` and a
    ``reason`` a human can check -- a severity with no explanation is a horoscope, and the
    fastest way to make agents ignore this tool is one confident false alarm.
    """
    return _classify(observation, change)


def detect_collisions(intents: Sequence[WriteIntent], now: datetime) -> list[Conflict]:
    """Two live agents intending to write the same resource. Expired intents do not count."""
    return _detect_collisions(intents, now)


def detect_decision_conflicts(
    decisions: Sequence[Decision], text: str, resources: Sequence[str]
) -> list[Conflict]:
    """Proposed actions that contradict an ACTIVE decision covering the resources touched.

    Deliberately narrow -- see :mod:`~sincelast.relevance.decisions` for the exact rule and
    for what it will not catch.
    """
    return _detect_decision_conflicts(decisions, text, resources)


def _intended_resources(
    agent: AgentIdentity, intents: Sequence[WriteIntent], now: datetime
) -> set[str]:
    """Resource keys this agent holds a *live* write intent on.

    Matched on ``AgentIdentity.key``, so a subagent's intent does not upgrade its parent's
    invalidation. Expired intents are ignored for the same reason they do not collide: an
    agent whose terminal was closed is not about to write anything.
    """
    return {
        intent.resource.key
        for intent in intents
        if intent.agent.key == agent.key and intent.is_live(now)
    }


def build_check(
    *,
    agent: AgentIdentity,
    action: ActionKind,
    invalidations: Sequence[Invalidation],
    conflicts: Sequence[Conflict],
    considered: int,
    now: datetime,
    degraded: Sequence[str] = (),
    intents: Sequence[WriteIntent] = (),
    max_shown: int = 5,
    min_relevance: Relevance = Relevance.MEDIUM,
) -> CoherenceCheck:
    """Assemble the answer: upgrade, filter, order, cap, and count what was removed.

    In that order, and the order is load-bearing. Upgrading first means a finding that would
    have fallen under ``min_relevance`` still surfaces when the agent is about to write the
    resource it read; filtering first would drop it before the strongest signal was applied.

    **Upgrade.** An invalidation on a resource this agent holds a live ``WriteIntent`` on
    becomes ``CRITICAL`` with signal ``WRITE_INTENT_OVERLAP``: having read a thing and being
    about to write it is the strongest case in the ordering. ``classify`` cannot see this --
    it is handed one observation against one change and never sees intents -- so the rule
    lives in :func:`~sincelast.relevance.rules.upgrade_for_write_intent` and is applied here.

    **Filter.** ``min_relevance`` is a floor on both lists, not only invalidations. One rule
    over both is predictable; a floor that silently applies to one of two lists is not.

    **Suppressed** adds the three things the filter removed, because to a reader they mean the
    same thing: peer events considered and judged irrelevant (``considered`` minus what came
    in), findings below the floor, and findings above ``max_shown``. Reporting the count is
    how a user sees the filter working rather than wondering whether anything ran at all.

    **``degraded`` is carried through untouched.** A confident ``COHERENT`` from a system that
    could not see is the worst output this tool can produce, so nothing here may quietly drop
    a reason the answer is incomplete.

    The caller selects which findings belong to ``agent``; this function does not filter by
    identity. Telling agent A about agent B's stale reads is the same class of error as an
    agent invalidating itself, and it is the caller's to avoid.
    """
    intended = _intended_resources(agent, intents, now)
    upgraded = [
        upgrade_for_write_intent(item)
        if item.resource.key in intended and item.agent.key == agent.key
        else item
        for item in invalidations
    ]

    kept_invalidations = [i for i in upgraded if meets(i.relevance, min_relevance)]
    kept_conflicts = order_conflicts(c for c in conflicts if meets(c.relevance, min_relevance))
    below_floor = (len(upgraded) - len(kept_invalidations)) + (len(conflicts) - len(kept_conflicts))

    shown, over_cap = split_shown(kept_invalidations, max_shown)
    judged_irrelevant = max(0, considered - len(invalidations) - len(conflicts))

    return CoherenceCheck(
        agent=agent,
        action=action,
        at=now,
        invalidations=tuple(shown),
        conflicts=tuple(kept_conflicts),
        suppressed=judged_irrelevant + below_floor + over_cap,
        degraded=tuple(degraded),
    )
