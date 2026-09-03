"""Time-bounded exclusive claims with a fencing token.

**None of this is novel.** Leases, expiry and fencing tokens are 1970s distributed-systems
primitives; they are here because the tool needs one for ``db-migration``-shaped work, not
because anything about them is new. NOVELTY.md lists "novel leases" among the claims this
project must never make, and docs/relevance.md repeats it.

The one property worth stating: **a holder that resumes after expiry is rejected.** An agent
that acquires a lease, stalls past the TTL, and wakes up believing it still owns the resource
is the exact failure a fencing token exists to catch. The token is monotonic per resource, so
whoever acquired next holds a strictly higher one, and the stale holder's token is refused by
:func:`check_fence` rather than being allowed to write over its successor.

Pure: every function decides against the ``now`` handed in and returns a value. Nothing here
stores a lease -- persistence belongs to the store layer.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime

from ..identity import AgentIdentity
from ..model import Conflict, ConflictKind, Lease, Relevance, RelevanceSignal

DEFAULT_TTL_S = 600.0


@dataclasses.dataclass(frozen=True)
class LeaseOutcome:
    """The answer to an acquire, renew, release or fence check.

    ``reason`` is mandatory prose for the same purpose it serves on ``Invalidation``: a
    refusal a caller cannot explain to a human is a refusal the human will work around.
    """

    granted: bool
    lease: Lease | None
    reason: str
    conflict: Conflict | None = None

    def to_json(self) -> dict[str, object]:
        return {
            "granted": self.granted,
            "lease": self.lease.to_json() if self.lease else None,
            "reason": self.reason,
            "conflict": self.conflict.to_json() if self.conflict else None,
        }


def _owns(lease: Lease, agent: AgentIdentity) -> bool:
    """Ownership is the full identity, never the session.

    A subagent may not act on its parent's lease: it is a distinct actor with its own
    context, and the two share a ``session_id`` only because of how hook payloads are shaped.
    """
    return lease.owner.key == agent.key


def next_token(held: Lease | None, last_token: int = 0) -> int:
    """The token the next acquisition should carry.

    ``last_token`` is the highest token ever issued for this resource and is supplied by the
    caller, because a token derived from the currently-held lease alone would reset to 1 the
    moment an expired lease is dropped from the store -- and a fencing token that can go
    backwards fences nothing.
    """
    return max(last_token, held.token if held else 0) + 1


def acquire(
    resource: str,
    agent: AgentIdentity,
    now: datetime,
    *,
    held: Lease | None = None,
    last_token: int = 0,
    ttl_s: float = DEFAULT_TTL_S,
) -> LeaseOutcome:
    """Take the lease, or explain who is holding it.

    Re-acquiring a lease you already hold is idempotent and keeps your token: an agent that
    asks twice has not lost its epoch, and bumping the token there would invalidate work the
    agent is legitimately in the middle of.
    """
    if held is not None and held.is_live(now):
        if _owns(held, agent):
            return LeaseOutcome(
                granted=True,
                lease=held,
                reason=(
                    f"you already hold {resource} with token {held.token} until "
                    f"{held.expires_at().isoformat()}; re-acquiring does not move the token"
                ),
            )
        return LeaseOutcome(
            granted=False,
            lease=held,
            reason=(
                f"{held.owner.display} holds {resource} with token {held.token} until "
                f"{held.expires_at().isoformat()}; wait for it to expire or take it over "
                f"once it has"
            ),
            conflict=Conflict(
                kind=ConflictKind.LEASE_CONTENTION,
                relevance=Relevance.HIGH,
                summary=f"{resource} is leased by {held.owner.display}",
                reason=(
                    f"the lease was acquired at {held.acquired_at.isoformat()} with a TTL of "
                    f"{held.ttl_s}s and is still live at {now.isoformat()}"
                ),
                subjects=(resource,),
                evidence=(held.owner.key, f"token:{held.token}"),
                # Stated rather than defaulted. A lease is contended on a *name* --
                # "db-migration", "deploy:prod" -- which need not be a resource at all, so
                # none of the relevance signals is evidence about anything here. Reaching
                # for SAME_RESOURCE to avoid an empty-looking field would be a claim.
                signal=RelevanceSignal.NO_SIGNAL,
            ),
        )

    token = next_token(held, last_token)
    granted = Lease(resource=resource, owner=agent, token=token, acquired_at=now, ttl_s=ttl_s)
    if held is None:
        reason = f"{resource} was unheld; granted to {agent.display} with token {token}"
    else:
        reason = (
            f"{held.owner.display}'s lease on {resource} expired at "
            f"{held.expires_at().isoformat()}; granted to {agent.display} with token "
            f"{token}, which fences the previous holder out at token {held.token}"
        )
    return LeaseOutcome(granted=True, lease=granted, reason=reason)


def renew(
    held: Lease | None, agent: AgentIdentity, now: datetime, *, ttl_s: float | None = None
) -> LeaseOutcome:
    """Extend a lease you still hold. An expired lease cannot be renewed.

    That refusal is the whole point: renewing after expiry would hand the resource back to an
    agent that may already have been superseded, and would do it without the token moving,
    so nothing downstream could tell the two epochs apart.
    """
    if held is None:
        return LeaseOutcome(granted=False, lease=None, reason="there is no lease to renew")
    if not _owns(held, agent):
        return LeaseOutcome(
            granted=False,
            lease=held,
            reason=(
                f"{held.owner.display} holds this lease, not {agent.display}; only the owner "
                f"may renew"
            ),
        )
    if not held.is_live(now):
        return LeaseOutcome(
            granted=False,
            lease=held,
            reason=(
                f"your lease on {held.resource} expired at {held.expires_at().isoformat()} "
                f"and it is now {now.isoformat()}; acquire again rather than resuming, "
                f"because token {held.token} may already have been fenced out"
            ),
        )
    extended = dataclasses.replace(
        held, acquired_at=now, ttl_s=held.ttl_s if ttl_s is None else ttl_s
    )
    return LeaseOutcome(
        granted=True,
        lease=extended,
        reason=(
            f"renewed {held.resource} for {agent.display} until "
            f"{extended.expires_at().isoformat()}; token {held.token} is unchanged, because "
            f"a renewal continues the same epoch"
        ),
    )


def release(held: Lease | None, agent: AgentIdentity, now: datetime) -> LeaseOutcome:
    """Give the lease up. Releasing one that has already expired is allowed and is a no-op."""
    if held is None:
        return LeaseOutcome(granted=False, lease=None, reason="there is no lease to release")
    if not _owns(held, agent):
        return LeaseOutcome(
            granted=False,
            lease=held,
            reason=(
                f"{held.owner.display} holds {held.resource}, not {agent.display}; only the "
                f"owner may release"
            ),
        )
    if not held.is_live(now):
        return LeaseOutcome(
            granted=True,
            lease=None,
            reason=(
                f"your lease on {held.resource} had already expired at "
                f"{held.expires_at().isoformat()}; released as a no-op"
            ),
        )
    return LeaseOutcome(
        granted=True,
        lease=None,
        reason=f"{agent.display} released {held.resource} at {now.isoformat()}",
    )


def check_fence(
    held: Lease | None, agent: AgentIdentity, token: int, now: datetime
) -> LeaseOutcome:
    """May this agent act on this resource with this token?

    Refuses the resumed-after-expiry holder in both shapes it takes: the lease has lapsed and
    nobody replaced it, or somebody did and now carries a higher token.
    """
    if held is None:
        return LeaseOutcome(
            granted=False,
            lease=None,
            reason=f"no lease is held, so token {token} authorises nothing",
        )
    if token < held.token:
        return LeaseOutcome(
            granted=False,
            lease=held,
            reason=(
                f"token {token} is behind the current token {held.token} on {held.resource}; "
                f"you were fenced out while you were away and {held.owner.display} holds it "
                f"now"
            ),
        )
    if token > held.token:
        return LeaseOutcome(
            granted=False,
            lease=held,
            reason=(
                f"token {token} was never issued for {held.resource}; the current token is "
                f"{held.token}"
            ),
        )
    if not _owns(held, agent):
        return LeaseOutcome(
            granted=False,
            lease=held,
            reason=(f"token {token} belongs to {held.owner.display}, not to {agent.display}"),
        )
    if not held.is_live(now):
        return LeaseOutcome(
            granted=False,
            lease=held,
            reason=(
                f"your lease on {held.resource} expired at {held.expires_at().isoformat()}; "
                f"a holder that resumes after expiry is rejected, which is what the token is "
                f"for"
            ),
        )
    return LeaseOutcome(
        granted=True,
        lease=held,
        reason=f"{agent.display} holds {held.resource} with the current token {token}",
    )
