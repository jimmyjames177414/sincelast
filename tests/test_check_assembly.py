"""Assembling the answer: the write-intent upgrade, the relevance floor, ordering, the
shown/suppressed split, and honest degradation.

The pipeline order is itself a rule and is tested as one. Upgrade, then filter, then order,
then cap. Filtering before upgrading would drop the strongest finding this tool can produce.
"""

from __future__ import annotations

import dataclasses
from datetime import timedelta

from conftest import (
    T0,
    make_agent,
    make_conflict,
    make_invalidation,
    make_resource,
    make_write_intent,
)
from sincelast.identity import AgentIdentity
from sincelast.model import (
    ActionKind,
    CoherenceCheck,
    Conflict,
    ConflictKind,
    Invalidation,
    Relevance,
    RelevanceSignal,
    WriteIntent,
)
from sincelast.relevance import build_check
from sincelast.relevance.explain import MAX_INVALIDATIONS_SHOWN

NOW = T0 + timedelta(minutes=10)
AGENT = make_agent()
PEER = make_agent("sess-codex-1", provider="codex")
SUBAGENT = make_agent(agent_id="agent-77", agent_type="general-purpose")

AUTH = make_resource("src/auth.ts")


def check(
    *,
    agent: AgentIdentity = AGENT,
    action: ActionKind = ActionKind.EDIT,
    invalidations: list[Invalidation] | None = None,
    conflicts: list[Conflict] | None = None,
    considered: int = 0,
    now: object = NOW,
    degraded: tuple[str, ...] = (),
    intents: list[WriteIntent] | None = None,
    max_shown: int = 5,
    min_relevance: Relevance = Relevance.MEDIUM,
) -> CoherenceCheck:
    return build_check(
        agent=agent,
        action=action,
        invalidations=invalidations or [],
        conflicts=conflicts or [],
        considered=considered,
        now=now,  # type: ignore[arg-type]
        degraded=degraded,
        intents=intents or [],
        max_shown=max_shown,
        min_relevance=min_relevance,
    )


# -------------------------------------------------------------- write-intent upgrade


def test_reading_a_file_you_are_about_to_write_is_critical() -> None:
    """The strongest case in the ordering, and the one `classify` structurally cannot make:
    it sees one observation against one change and never sees intents."""
    result = check(
        invalidations=[make_invalidation(resource=AUTH)],
        intents=[make_write_intent(resource=AUTH)],
    )
    upgraded = result.invalidations[0]
    assert upgraded.relevance is Relevance.CRITICAL
    assert upgraded.signal is RelevanceSignal.WRITE_INTENT_OVERLAP
    assert "about to write" in upgraded.reason
    assert "you read this file at v1" in upgraded.reason, (
        "the original reason is kept, not replaced"
    )


def test_an_intent_on_a_different_resource_does_not_upgrade() -> None:
    result = check(
        invalidations=[make_invalidation(resource=AUTH)],
        intents=[make_write_intent(resource=make_resource("src/cache.ts"))],
    )
    assert result.invalidations[0].relevance is Relevance.HIGH
    assert result.invalidations[0].signal is RelevanceSignal.SAME_RESOURCE


def test_an_expired_intent_does_not_upgrade() -> None:
    """Same reason an expired intent does not collide: an agent whose terminal was closed is
    not about to write anything."""
    stale = make_write_intent(resource=AUTH, ttl_s=60.0)
    result = check(invalidations=[make_invalidation(resource=AUTH)], intents=[stale])
    assert result.invalidations[0].relevance is Relevance.HIGH


def test_a_peers_intent_does_not_upgrade_your_invalidation() -> None:
    result = check(
        invalidations=[make_invalidation(resource=AUTH)],
        intents=[make_write_intent(agent=PEER, resource=AUTH)],
    )
    assert result.invalidations[0].relevance is Relevance.HIGH


def test_a_subagents_intent_does_not_upgrade_its_parents_invalidation() -> None:
    result = check(
        invalidations=[make_invalidation(resource=AUTH)],
        intents=[make_write_intent(agent=SUBAGENT, resource=AUTH)],
    )
    assert result.invalidations[0].relevance is Relevance.HIGH


def test_no_intents_at_all_changes_nothing() -> None:
    result = check(invalidations=[make_invalidation(resource=AUTH)])
    assert result.invalidations[0] == make_invalidation(resource=AUTH)


def test_the_upgrade_rescues_a_finding_that_the_floor_would_have_dropped() -> None:
    """Order is load-bearing: upgrade, then filter. A search-only read of a file the agent is
    about to write is exactly the case that must not be filtered away."""
    weak = make_invalidation(resource=AUTH, relevance=Relevance.LOW)
    assert check(invalidations=[weak]).invalidations == (), "LOW is below the default floor"
    rescued = check(invalidations=[weak], intents=[make_write_intent(resource=AUTH)])
    assert len(rescued.invalidations) == 1
    assert rescued.invalidations[0].relevance is Relevance.CRITICAL


def test_the_upgrade_reorders_a_finding_to_the_front() -> None:
    other = make_invalidation(resource=make_resource("src/cache.ts"), relevance=Relevance.HIGH)
    medium = make_invalidation(resource=AUTH, relevance=Relevance.MEDIUM)
    result = check(invalidations=[other, medium], intents=[make_write_intent(resource=AUTH)])
    assert [i.resource.path for i in result.invalidations] == ["src/auth.ts", "src/cache.ts"]


# --------------------------------------------------------------------- relevance floor


def test_findings_below_the_floor_are_removed_and_counted() -> None:
    result = check(
        invalidations=[
            make_invalidation(resource=make_resource("a.ts"), relevance=Relevance.HIGH),
            make_invalidation(resource=make_resource("b.ts"), relevance=Relevance.LOW),
        ],
        considered=2,
    )
    assert len(result.invalidations) == 1
    assert result.suppressed == 1


def test_the_floor_applies_to_conflicts_as_well_as_invalidations() -> None:
    """One rule over both lists. A floor that silently covers one of two is not predictable."""
    quiet = make_conflict(relevance=Relevance.LOW)
    assert check(conflicts=[quiet], considered=1).conflicts == ()
    assert check(conflicts=[quiet], considered=1).suppressed == 1


def test_a_floor_of_none_lets_everything_through() -> None:
    result = check(
        invalidations=[make_invalidation(relevance=Relevance.LOW)],
        conflicts=[make_conflict(relevance=Relevance.LOW)],
        min_relevance=Relevance.NONE,
    )
    assert len(result.invalidations) == 1
    assert len(result.conflicts) == 1
    assert result.suppressed == 0


def test_a_floor_of_critical_admits_only_critical() -> None:
    result = check(
        invalidations=[
            make_invalidation(resource=make_resource("a.ts"), relevance=Relevance.CRITICAL),
            make_invalidation(resource=make_resource("b.ts"), relevance=Relevance.HIGH),
        ],
        min_relevance=Relevance.CRITICAL,
    )
    assert [i.relevance for i in result.invalidations] == [Relevance.CRITICAL]


def test_the_default_floor_is_medium() -> None:
    assert check(invalidations=[make_invalidation(relevance=Relevance.MEDIUM)]).invalidations != ()
    assert check(invalidations=[make_invalidation(relevance=Relevance.LOW)]).invalidations == ()


# ------------------------------------------------------------------------- ordering


def test_invalidations_are_ordered_worst_first() -> None:
    items = [
        make_invalidation(relevance=Relevance.MEDIUM, resource=make_resource("c.ts")),
        make_invalidation(relevance=Relevance.CRITICAL, resource=make_resource("b.ts")),
        make_invalidation(relevance=Relevance.HIGH, resource=make_resource("d.ts")),
    ]
    result = check(invalidations=items)
    assert [i.relevance for i in result.invalidations] == [
        Relevance.CRITICAL,
        Relevance.HIGH,
        Relevance.MEDIUM,
    ]


def test_the_tiebreak_is_stable_across_input_orders() -> None:
    """A check that shuffles between runs on identical input is untrustworthy: the reader
    cannot tell a new finding from a reordered one."""
    items = [
        make_invalidation(relevance=Relevance.HIGH, resource=make_resource(path))
        for path in ("src/z.ts", "src/a.ts", "src/m.ts")
    ]
    assert (
        check(invalidations=items).invalidations
        == check(invalidations=list(reversed(items))).invalidations
    )


def test_equal_relevance_and_resource_still_orders_deterministically() -> None:
    items = [
        make_invalidation(relevance=Relevance.HIGH, resource=AUTH),
        make_invalidation(
            relevance=Relevance.HIGH, resource=AUTH, signal=RelevanceSignal.BASE_MOVED
        ),
    ]
    ordered = check(invalidations=items).invalidations
    assert [i.signal for i in ordered] == [
        RelevanceSignal.BASE_MOVED,
        RelevanceSignal.SAME_RESOURCE,
    ]
    assert check(invalidations=list(reversed(items))).invalidations == ordered


def test_conflicts_are_ordered_worst_first_and_stably() -> None:
    items = [
        make_conflict(relevance=Relevance.MEDIUM, subjects=("z.ts",)),
        make_conflict(
            ConflictKind.DECISION_CONFLICT, relevance=Relevance.CRITICAL, subjects=("a.ts",)
        ),
    ]
    result = check(conflicts=items)
    assert [c.relevance for c in result.conflicts] == [Relevance.CRITICAL, Relevance.MEDIUM]
    assert check(conflicts=list(reversed(items))).conflicts == result.conflicts


def test_conflicts_with_the_same_kind_and_subjects_break_the_tie_on_signal() -> None:
    base = make_conflict(subjects=("src/auth.ts",))
    scoped = dataclasses.replace(base, signal=RelevanceSignal.DECISION_SCOPE)
    overlap = dataclasses.replace(base, signal=RelevanceSignal.WRITE_INTENT_OVERLAP)
    assert check(conflicts=[overlap, scoped]).conflicts == (scoped, overlap)


# ---------------------------------------------------------------- shown and suppressed


def test_only_the_worst_are_shown_and_the_rest_are_counted() -> None:
    """Volume is how a warning becomes invisible, so the tail is a number rather than a wall
    of text -- but it is a number, not nothing."""
    items = [
        make_invalidation(relevance=Relevance.HIGH, resource=make_resource(f"src/f{i}.ts"))
        for i in range(8)
    ]
    result = check(invalidations=items, considered=len(items))
    assert len(result.invalidations) == 5
    assert result.suppressed == 3


def test_max_shown_is_honoured_when_the_caller_sets_it() -> None:
    items = [
        make_invalidation(relevance=Relevance.HIGH, resource=make_resource(f"src/f{i}.ts"))
        for i in range(4)
    ]
    result = check(invalidations=items, considered=4, max_shown=2)
    assert len(result.invalidations) == 2
    assert result.suppressed == 2


def test_the_default_cap_matches_the_module_constant() -> None:
    """Two places name the same number; this stops them drifting apart silently."""
    items = [
        make_invalidation(relevance=Relevance.HIGH, resource=make_resource(f"src/f{i}.ts"))
        for i in range(MAX_INVALIDATIONS_SHOWN + 1)
    ]
    assert len(check(invalidations=items).invalidations) == MAX_INVALIDATIONS_SHOWN


def test_peer_events_judged_irrelevant_are_counted_as_suppressed() -> None:
    """The whole product is the events that did *not* survive. A user who cannot see that
    number cannot tell a working filter from a check that never ran."""
    result = check(invalidations=[make_invalidation()], conflicts=[make_conflict()], considered=100)
    assert result.suppressed == 98


def test_all_three_kinds_of_suppression_add_up() -> None:
    survivors = [
        make_invalidation(relevance=Relevance.HIGH, resource=make_resource(f"src/f{i}.ts"))
        for i in range(7)
    ]
    dropped = [make_invalidation(resource=make_resource("src/weak.ts"), relevance=Relevance.LOW)]
    result = check(invalidations=survivors + dropped, considered=40, max_shown=5)
    assert len(result.invalidations) == 5
    # 32 never became findings, 1 fell under the floor, 2 fell outside the cap.
    assert result.suppressed == 32 + 1 + 2


def test_a_considered_count_smaller_than_the_findings_never_goes_negative() -> None:
    assert check(invalidations=[make_invalidation()], considered=0).suppressed == 0


def test_nothing_considered_and_nothing_found_is_coherent_and_silent() -> None:
    result = check()
    assert result.coherent
    assert result.suppressed == 0
    assert result.worst is Relevance.NONE


# ------------------------------------------------------------------------ degradation


def test_degraded_reasons_are_carried_through_untouched() -> None:
    """A confident COHERENT from a system that could not see is the worst possible output."""
    reasons = ("hooks are not firing for codex", "git is unavailable")
    result = check(degraded=reasons)
    assert result.degraded == reasons
    assert result.coherent, "degraded is orthogonal to coherent, and both must be reported"
    assert result.to_json()["degraded"] == list(reasons)


# ----------------------------------------------------------------------- the envelope


def test_the_full_identity_is_carried_through() -> None:
    """No reconstruction, so nothing is lost. The fields that a parsed ``provider:session:id``
    key could never have carried -- pid, create_time, agent_type, label -- all survive."""
    rich = make_agent(pid=4242, create_time=1_788_000_000.0, label="refactor-auth")
    result = check(agent=rich)
    assert result.agent is rich
    assert result.agent.pid == 4242
    assert result.agent.create_time == 1_788_000_000.0
    assert result.agent.label == "refactor-auth"


def test_a_subagent_identity_is_carried_through_intact() -> None:
    result = check(agent=SUBAGENT)
    assert result.agent.agent_id == "agent-77"
    assert result.agent.agent_type == "general-purpose"


def test_the_action_is_the_one_the_caller_named() -> None:
    for action in ActionKind:
        assert check(action=action).action is action


def test_the_check_reports_the_moment_it_was_asked() -> None:
    assert check().at == NOW


def test_worst_reflects_the_worst_of_everything_reported() -> None:
    result = check(
        invalidations=[make_invalidation(relevance=Relevance.MEDIUM)],
        conflicts=[make_conflict(relevance=Relevance.CRITICAL)],
    )
    assert result.worst is Relevance.CRITICAL
    assert not result.coherent


def test_a_conflict_alone_makes_the_check_incoherent() -> None:
    assert not check(conflicts=[make_conflict()]).coherent


def test_the_assembled_check_serialises_including_the_conflict_signal() -> None:
    result = check(
        invalidations=[make_invalidation()],
        conflicts=[
            dataclasses.replace(make_conflict(), signal=RelevanceSignal.WRITE_INTENT_OVERLAP)
        ],
        considered=9,
        degraded=("git is unavailable",),
    )
    payload = result.to_json()
    assert payload["coherent"] is False
    assert payload["suppressed"] == 7
    assert payload["action"] == "edit"
    assert payload["conflicts"][0]["signal"] == "write_intent_overlap"  # type: ignore[index]


def test_build_check_does_not_mutate_its_inputs() -> None:
    items = [make_invalidation(relevance=Relevance.MEDIUM), make_invalidation()]
    snapshot = list(items)
    conflicts = [make_conflict()]
    intents = [make_write_intent(resource=AUTH)]
    check(invalidations=items, conflicts=conflicts, considered=5, intents=intents)
    assert items == snapshot
    assert conflicts == [make_conflict()]
    assert intents == [make_write_intent(resource=AUTH)]


def test_an_untouched_finding_is_passed_through_by_identity() -> None:
    original = make_invalidation()
    assert check(invalidations=[original]).invalidations[0] is original
