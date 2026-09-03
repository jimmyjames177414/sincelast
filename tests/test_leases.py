"""Leases and fencing tokens.

Nothing here is novel -- these are 1970s primitives and docs/relevance.md says so. What is
worth testing is the one property they exist for: **a holder that resumes after expiry is
rejected**, in both shapes that takes.
"""

from __future__ import annotations

from datetime import timedelta

from conftest import T0, make_agent, make_lease, make_live_agent
from sincelast.model import ConflictKind, Relevance, RelevanceSignal
from sincelast.relevance.leases import acquire, check_fence, next_token, release, renew

MID = T0 + timedelta(minutes=5)
AFTER = T0 + timedelta(minutes=20)

OWNER = make_agent()
PEER = make_agent("sess-codex-1", provider="codex")
SUBAGENT = make_agent(agent_id="agent-77", agent_type="general-purpose")


# ------------------------------------------------------------------------- acquire


def test_an_unheld_resource_is_granted_with_the_first_token() -> None:
    outcome = acquire("db-migration", OWNER, T0)
    assert outcome.granted
    assert outcome.lease is not None
    assert outcome.lease.token == 1
    assert outcome.lease.owner == OWNER
    assert outcome.conflict is None
    assert outcome.reason.strip()


def test_a_live_lease_held_by_a_peer_is_refused_with_a_contention_conflict() -> None:
    outcome = acquire("db-migration", PEER, MID, held=make_lease(agent=OWNER))
    assert not outcome.granted
    assert outcome.conflict is not None
    assert outcome.conflict.kind is ConflictKind.LEASE_CONTENTION
    assert outcome.conflict.relevance is Relevance.HIGH
    assert outcome.conflict.subjects == ("db-migration",)
    assert outcome.conflict.signal is RelevanceSignal.NO_SIGNAL, (
        "a lease is contended on a name, not on evidence about a resource"
    )


def test_re_acquiring_your_own_live_lease_keeps_the_token() -> None:
    held = make_lease(agent=OWNER, token=4)
    outcome = acquire("db-migration", OWNER, MID, held=held, last_token=4)
    assert outcome.granted
    assert outcome.lease is not None
    assert outcome.lease.token == 4, "an agent that asks twice has not lost its epoch"


def test_an_expired_lease_is_taken_over_with_a_higher_token() -> None:
    held = make_lease(agent=OWNER, token=7)
    outcome = acquire("db-migration", PEER, AFTER, held=held, last_token=7)
    assert outcome.granted
    assert outcome.lease is not None
    assert outcome.lease.token == 8
    assert outcome.lease.owner == PEER
    assert "fences the previous holder out" in outcome.reason


def test_the_token_never_goes_backwards_when_an_expired_lease_was_dropped() -> None:
    """The store may forget an expired lease. A token derived from the held lease alone would
    reset to 1, and a fencing token that can go backwards fences nothing."""
    assert next_token(None, last_token=12) == 13
    assert acquire("db-migration", PEER, AFTER, held=None, last_token=12).lease.token == 13  # type: ignore[union-attr]


def test_a_subagent_may_not_reuse_its_parents_lease() -> None:
    held = make_lease(agent=OWNER)
    outcome = acquire("db-migration", SUBAGENT, MID, held=held)
    assert not outcome.granted, "ownership is the full identity, never the session"


# --------------------------------------------------------------------------- renew


def test_the_owner_can_renew_a_live_lease_and_the_token_is_unchanged() -> None:
    held = make_lease(agent=OWNER, token=3)
    outcome = renew(held, OWNER, MID)
    assert outcome.granted
    assert outcome.lease is not None
    assert outcome.lease.token == 3
    assert outcome.lease.acquired_at == MID
    assert outcome.lease.is_live(MID)


def test_an_expired_lease_cannot_be_renewed() -> None:
    """The resumed holder. Renewing here would hand the resource back to an agent that may
    already have been superseded, without the token moving."""
    outcome = renew(make_lease(agent=OWNER), OWNER, AFTER)
    assert not outcome.granted
    assert "expired" in outcome.reason


def test_a_peer_cannot_renew_someone_elses_lease() -> None:
    assert not renew(make_lease(agent=OWNER), PEER, MID).granted


def test_there_is_nothing_to_renew_when_no_lease_is_held() -> None:
    assert not renew(None, OWNER, MID).granted


# ------------------------------------------------------------------------- release


def test_the_owner_can_release_a_live_lease() -> None:
    outcome = release(make_lease(agent=OWNER), OWNER, MID)
    assert outcome.granted
    assert outcome.lease is None


def test_releasing_an_already_expired_lease_is_a_no_op() -> None:
    outcome = release(make_lease(agent=OWNER), OWNER, AFTER)
    assert outcome.granted
    assert outcome.lease is None
    assert "no-op" in outcome.reason


def test_a_peer_cannot_release_someone_elses_lease() -> None:
    assert not release(make_lease(agent=OWNER), PEER, MID).granted


def test_there_is_nothing_to_release_when_no_lease_is_held() -> None:
    assert not release(None, OWNER, MID).granted


# ---------------------------------------------------------------------- fencing


def test_the_current_holder_with_the_current_token_may_act() -> None:
    held = make_lease(agent=OWNER, token=5)
    assert check_fence(held, OWNER, 5, MID).granted


def test_a_holder_that_resumes_after_expiry_is_rejected() -> None:
    """Shape one: the lease lapsed and nobody replaced it. The agent believes it still owns
    the resource; it does not."""
    held = make_lease(agent=OWNER, token=5)
    outcome = check_fence(held, OWNER, 5, AFTER)
    assert not outcome.granted
    assert "resumes after expiry is rejected" in outcome.reason


def test_a_stale_token_is_fenced_out_by_the_successor() -> None:
    """Shape two: somebody did replace it, and now carries a higher token."""
    successor = make_lease(agent=PEER, token=6, at=MID)
    outcome = check_fence(successor, OWNER, 5, MID)
    assert not outcome.granted
    assert "fenced out" in outcome.reason


def test_a_token_that_was_never_issued_is_rejected() -> None:
    held = make_lease(agent=OWNER, token=5)
    assert not check_fence(held, OWNER, 6, MID).granted


def test_a_token_belonging_to_someone_else_is_rejected() -> None:
    held = make_lease(agent=OWNER, token=5)
    outcome = check_fence(held, PEER, 5, MID)
    assert not outcome.granted
    assert "belongs to" in outcome.reason


def test_no_lease_means_no_token_authorises_anything() -> None:
    assert not check_fence(None, OWNER, 1, MID).granted


# ------------------------------------------------------------------------ end to end


def test_the_full_takeover_sequence_fences_the_original_holder() -> None:
    first = acquire("deploy:prod", OWNER, T0)
    assert first.granted and first.lease is not None

    stalled = check_fence(first.lease, OWNER, first.lease.token, AFTER)
    assert not stalled.granted, "the original holder stalled past its TTL"

    second = acquire("deploy:prod", PEER, AFTER, held=first.lease, last_token=first.lease.token)
    assert second.granted and second.lease is not None
    assert second.lease.token > first.lease.token

    resumed = check_fence(second.lease, OWNER, first.lease.token, AFTER)
    assert not resumed.granted
    assert "fenced out" in resumed.reason

    assert check_fence(second.lease, PEER, second.lease.token, AFTER).granted


def test_every_outcome_explains_itself() -> None:
    held = make_lease(agent=OWNER, token=2)
    outcomes = [
        acquire("db-migration", OWNER, T0),
        acquire("db-migration", PEER, MID, held=held),
        renew(held, OWNER, MID),
        renew(held, OWNER, AFTER),
        release(held, OWNER, MID),
        release(None, OWNER, MID),
        check_fence(held, OWNER, 2, MID),
        check_fence(held, OWNER, 1, MID),
        check_fence(None, OWNER, 1, MID),
    ]
    for outcome in outcomes:
        assert outcome.reason.strip()
        assert outcome.to_json()["reason"] == outcome.reason


# ------------------------------------------------------------------------- liveness


def test_lease_expiry_is_ttl_only_and_never_a_process_check() -> None:
    """``Lease.is_live`` is ``now < acquired_at + ttl``. A holder whose process is genuinely
    running is expired by its TTL exactly like one whose pid exists nowhere, and the fencing
    token -- not a liveness probe -- is what stops the stale holder acting."""
    running = make_live_agent("sess-holder")
    held = make_lease(agent=running, token=3)
    assert check_fence(held, running, 3, MID).granted
    assert not check_fence(held, running, 3, AFTER).granted
    assert not renew(held, running, AFTER).granted

    ghost = make_agent("sess-holder", pid=4242, create_time=1_788_000_000.0)
    ghost_held = make_lease(agent=ghost, token=3)
    assert check_fence(ghost_held, ghost, 3, MID).granted, (
        "a dead pid must not shorten the lease; only the TTL does"
    )
