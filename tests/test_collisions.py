"""Planned-write collisions. v0.1 acceptance criterion 2.

Positive and negative for every clause of the rule: live, different agents, one resource.
Drop any one of those three and nothing may fire.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from conftest import T0, make_agent, make_live_agent, make_resource, make_write_intent
from sincelast.identity import AgentIdentity
from sincelast.model import Conflict, ConflictKind, Relevance, RelevanceSignal, WriteIntent
from sincelast.relevance import detect_collisions
from sincelast.relevance.collisions import family_key

WITHIN_TTL = T0 + timedelta(minutes=5)
AFTER_TTL = T0 + timedelta(minutes=20)

CODEX = make_agent("sess-codex-1", provider="codex", pid=99)
GEMINI = make_agent("sess-gemini-1", provider="gemini", pid=77)
SUBAGENT = make_agent(agent_id="agent-77", agent_type="general-purpose")


# ------------------------------------------------------------------------- positive


def test_two_live_intents_from_different_agents_collide() -> None:
    conflicts = detect_collisions([make_write_intent(), make_write_intent(agent=CODEX)], WITHIN_TTL)
    assert len(conflicts) == 1
    assert conflicts[0].kind is ConflictKind.WRITE_COLLISION
    assert conflicts[0].relevance is Relevance.HIGH
    assert conflicts[0].subjects == ("src/auth.ts",)
    assert conflicts[0].signal is RelevanceSignal.WRITE_INTENT_OVERLAP
    assert conflicts[0].reason.strip()


def test_three_agents_on_one_resource_are_one_conflict_naming_all_three() -> None:
    conflicts = detect_collisions(
        [
            make_write_intent(),
            make_write_intent(agent=CODEX),
            make_write_intent(agent=GEMINI),
        ],
        WITHIN_TTL,
    )
    assert len(conflicts) == 1
    assert "3 agents" in conflicts[0].summary
    assert len(conflicts[0].evidence) == 3


def test_collisions_on_separate_resources_are_reported_separately() -> None:
    cache = make_resource("src/cache.ts")
    conflicts = detect_collisions(
        [
            make_write_intent(),
            make_write_intent(agent=CODEX),
            make_write_intent(resource=cache),
            make_write_intent(agent=CODEX, resource=cache),
        ],
        WITHIN_TTL,
    )
    assert [c.subjects for c in conflicts] == [("src/auth.ts",), ("src/cache.ts",)]


# ------------------------------------------------------------------------- negative


def test_expired_intents_do_not_collide() -> None:
    """S5, the dead claimant: an agent declares an intent and its terminal is closed.
    Without expiry that intent blocks a live agent forever."""
    intents = [make_write_intent(), make_write_intent(agent=CODEX)]
    assert detect_collisions(intents, AFTER_TTL) == []
    assert detect_collisions(intents, WITHIN_TTL) != [], (
        "positive control: the identical intents fire before their TTL runs out, so what is "
        "being tested is expiry and not an inert fixture"
    )


def test_one_live_intent_against_one_expired_one_does_not_collide() -> None:
    stale = make_write_intent(ttl_s=60.0)
    fresh = make_write_intent(agent=CODEX, at=WITHIN_TTL)
    assert detect_collisions([stale, fresh], WITHIN_TTL) == []


def test_one_agent_declaring_twice_is_not_a_collision() -> None:
    assert detect_collisions([make_write_intent(), make_write_intent()], WITHIN_TTL) == []


def test_an_agent_and_its_own_subagent_are_not_a_collision() -> None:
    """S6. A subagent's payload carries the parent's session_id, and the two do not race for
    a write -- the parent is blocked while the child runs."""
    assert SUBAGENT.session_id == make_agent().session_id
    assert SUBAGENT.key != make_agent().key
    intents = [make_write_intent(), make_write_intent(agent=SUBAGENT)]
    assert detect_collisions(intents, WITHIN_TTL) == []
    control = [make_write_intent(), make_write_intent(agent=CODEX)]
    assert detect_collisions(control, WITHIN_TTL) != [], (
        "positive control: change only the claimant's session and it fires, so the silence "
        "above is the family rule and not a setup that could never collide"
    )


def test_intents_on_different_resources_do_not_collide() -> None:
    intents = [
        make_write_intent(),
        make_write_intent(agent=CODEX, resource=make_resource("src/cache.ts")),
    ]
    assert detect_collisions(intents, WITHIN_TTL) == []
    control = [make_write_intent(), make_write_intent(agent=CODEX)]
    assert detect_collisions(control, WITHIN_TTL) != [], (
        "positive control: point both at one resource and it fires"
    )


def test_the_same_path_in_a_different_repository_is_a_different_resource() -> None:
    other = make_resource("src/auth.ts", repo_root="/home/dev/src/other-api")
    intents = [make_write_intent(), make_write_intent(agent=CODEX, resource=other)]
    assert detect_collisions(intents, WITHIN_TTL) == []
    control = [make_write_intent(), make_write_intent(agent=CODEX)]
    assert detect_collisions(control, WITHIN_TTL) != [], (
        "positive control: same path under the same root does fire"
    )


def test_no_intents_at_all_is_silent() -> None:
    assert detect_collisions([], WITHIN_TTL) == []


def test_a_single_intent_is_not_a_collision() -> None:
    assert detect_collisions([make_write_intent()], WITHIN_TTL) == []


# ------------------------------------------------------------------------- mechanics


def test_family_key_folds_a_subagent_into_its_parent_and_nothing_else() -> None:
    assert family_key(SUBAGENT) == family_key(make_agent())
    assert family_key(CODEX) != family_key(make_agent())


def test_the_expiry_boundary_is_exclusive() -> None:
    """``WriteIntent.is_live`` is ``now < expires_at``, so the instant of expiry is dead."""
    at_expiry = T0 + timedelta(seconds=900)
    intents = [make_write_intent(), make_write_intent(agent=CODEX)]
    assert detect_collisions(intents, at_expiry - timedelta(seconds=1)) != []
    assert detect_collisions(intents, at_expiry) == []


def test_output_order_is_stable_regardless_of_input_order() -> None:
    cache = make_resource("src/cache.ts")
    forwards = [
        make_write_intent(),
        make_write_intent(agent=CODEX),
        make_write_intent(resource=cache),
        make_write_intent(agent=CODEX, resource=cache),
    ]
    assert detect_collisions(forwards, WITHIN_TTL) == detect_collisions(
        list(reversed(forwards)), WITHIN_TTL
    )


def test_every_conflict_this_layer_produces_explains_itself() -> None:
    """``Conflict.__post_init__`` rejects an empty reason, matching ``Invalidation``. This
    asserts the producer never has to be saved by that guard."""
    conflicts = detect_collisions(
        [make_write_intent(), make_write_intent(agent=CODEX), make_write_intent(agent=GEMINI)],
        WITHIN_TTL,
    )
    for conflict in conflicts:
        assert conflict.reason.strip()
        assert conflict.summary.strip()
        assert conflict.to_json()["signal"] == "write_intent_overlap"


def test_the_model_refuses_a_conflict_with_no_reason() -> None:
    with pytest.raises(ValueError, match="must state its reason"):
        Conflict(
            kind=ConflictKind.WRITE_COLLISION,
            relevance=Relevance.HIGH,
            summary="two agents intend to write src/auth.ts",
            reason="   ",
            subjects=("src/auth.ts",),
        )


# ------------------------------------------------------------------------- liveness

DEAD_PROCESS = {"pid": 4242, "create_time": 1_788_000_000.0}
"""A pid that exists on no machine. ``make_agent``'s default, and a trap for any code that
consults liveness: both claimants would be discarded as dead before ever being compared."""

UNVERIFIABLE = {"pid": None, "create_time": None}
"""The honest common case. A Claude background session exposes no pid at all."""


def _pair(left: AgentIdentity, right: AgentIdentity) -> list[WriteIntent]:
    return [make_write_intent(agent=left), make_write_intent(agent=right)]


def test_collision_detection_is_indifferent_to_process_liveness() -> None:
    """This layer filters on TTL alone and never asks whether a claimant's process exists.

    Pinned rather than asserted in prose, because the failure it guards against is silent: a
    collision test built from two identities carrying a dead pid could pass while the
    comparison never ran, both claimants having been discarded first. Here the same collision
    is built three ways -- a pid that exists nowhere, no pid at all, and a genuinely running
    process -- and all three must produce the identical conflict. If liveness ever leaks into
    this function, the three stop agreeing.
    """
    shapes = [
        _pair(
            make_agent("sess-a", **DEAD_PROCESS),  # type: ignore[arg-type]
            make_agent("sess-b", provider="codex", **DEAD_PROCESS),  # type: ignore[arg-type]
        ),
        _pair(
            make_agent("sess-a", **UNVERIFIABLE),  # type: ignore[arg-type]
            make_agent("sess-b", provider="codex", **UNVERIFIABLE),  # type: ignore[arg-type]
        ),
        _pair(make_live_agent("sess-a"), make_live_agent("sess-b", provider="codex")),
    ]
    results = [detect_collisions(intents, WITHIN_TTL) for intents in shapes]
    assert all(len(found) == 1 for found in results), "every shape must detect the collision"
    assert results[0] == results[1] == results[2]


def test_the_ttl_and_not_the_process_is_what_silences_a_collision() -> None:
    """The negative half. Expiry is the only thing that makes a claimant stop counting, so a
    genuinely running process is silenced by its TTL exactly like a dead one."""
    running = _pair(make_live_agent("sess-a"), make_live_agent("sess-b", provider="codex"))
    assert detect_collisions(running, WITHIN_TTL) != []
    assert detect_collisions(running, AFTER_TTL) == []
