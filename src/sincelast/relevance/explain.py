"""Prose and ordering for everything this layer emits. Pure: no clock, no I/O.

Two jobs, both in service of one property -- a human can check the claim.

**Prose.** ``Invalidation.reason`` is mandatory and the shared model's ``__post_init__``
rejects an empty one, so every reason built here names the resource, the revisions on both
sides, who changed it where that is knowable, and the granularity caveat where one applies.
A severity word on its own is a horoscope; the reader must be able to disagree with it.

**Ordering.** A check that shuffles between runs on identical input is untrustworthy for a
different reason: the reader cannot tell a new finding from a reordered one. The sort keys
below are total and built from strings and ints only. ``at`` is compared as ISO text rather
than as a ``datetime`` because a naive and an aware timestamp cannot be compared at all --
raising ``TypeError`` mid-check is a worse failure than a slightly odd order across mixed
offsets, and offsets do not in practice mix within one repository.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from ..identity import AgentIdentity
from ..model import Conflict, Invalidation, ObservationKind, Relevance, Revision

MAX_INVALIDATIONS_SHOWN = 5
"""Default display cap, used when no ``max_shown`` is passed to ``build_check``.

A plain value rather than a read of ``Config.max_invalidations_shown``: this package may not
touch the environment, and ``Config``'s state directory default does. A test asserts the two
defaults agree so they cannot drift apart silently."""

WEAK_OBSERVATION_KINDS = frozenset({ObservationKind.SEARCH, ObservationKind.LIST})
"""A grep or a glob shows that a file *matched*, never what it contains. Any signal derived
from one is capped at LOW."""

GRANULARITY_CAVEAT = (
    "v0.1 tracks whole files, so this may be a change to a part of the file you did not rely on"
)


def describe_agent(agent: AgentIdentity | None) -> str:
    """Who did it, or an explicit statement that nobody could be named.

    ``None`` is common and is not a defect: a shell redirect, an editor save, or a provider
    with no hook surface all produce real changes with no attributable author.
    """
    return agent.display if agent is not None else "an unattributed writer"


def describe_revision(revision: Revision | None) -> str:
    """Short, unambiguous rendering. ``None`` means the resource did not exist on that side."""
    if revision is None:
        return "absent"
    prefix, sep, digest = revision.value.partition(":")
    return f"{prefix}:{digest[:8]}" if sep else revision.value[:8]


def observation_strength(kind: ObservationKind) -> Relevance:
    """The ceiling a signal may reach given how the agent consumed the resource."""
    return Relevance.LOW if kind in WEAK_OBSERVATION_KINDS else Relevance.CRITICAL


def cap(relevance: Relevance, ceiling: Relevance) -> Relevance:
    """Weaken ``relevance`` to ``ceiling`` when the evidence cannot carry it."""
    return relevance if relevance.rank >= ceiling.rank else ceiling


def invalidation_sort_key(item: Invalidation) -> tuple[str | int, ...]:
    """Total order: worst first, then stable on content that cannot vary between runs."""
    return (
        item.relevance.rank,
        item.resource.repo_root,
        item.resource.path,
        item.change.at.isoformat(),
        item.signal.value,
        item.agent.key,
        item.observed.value,
    )


def conflict_sort_key(item: Conflict) -> tuple[str | int, ...]:
    return (
        item.relevance.rank,
        item.kind.value,
        " ".join(item.subjects),
        item.signal.value,
        item.summary,
    )


def meets(relevance: Relevance, floor: Relevance) -> bool:
    """Is ``relevance`` at least as serious as ``floor``?

    Ranks count *down* from CRITICAL, so "at least as serious" is ``<=``. A floor of
    ``Relevance.NONE`` lets everything through, which is the honest way to disable the
    filter rather than a separate flag.
    """
    return relevance.rank <= floor.rank


def order_invalidations(items: Iterable[Invalidation]) -> list[Invalidation]:
    return sorted(items, key=invalidation_sort_key)


def order_conflicts(items: Iterable[Conflict]) -> list[Conflict]:
    return sorted(items, key=conflict_sort_key)


def split_shown(
    items: Sequence[Invalidation], limit: int = MAX_INVALIDATIONS_SHOWN
) -> tuple[list[Invalidation], int]:
    """Ordered head plus the number withheld.

    Volume is how a warning becomes invisible, so the tail is counted rather than printed --
    but it *is* counted, because a filter the user cannot see is indistinguishable from a
    check that never ran.
    """
    ordered = order_invalidations(items)
    if limit < 0:
        return ordered, 0
    return ordered[:limit], max(0, len(ordered) - limit)
