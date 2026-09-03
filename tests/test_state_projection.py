"""Folding the log into current state.

``project_state`` is a pure function of a list of events and a ``now``: no filesystem, no
clock, no process probing. That is what makes these tests fixtures rather than scenarios --
every case below is built with ``conftest``'s builders and asserts on a value.

Process liveness is injected rather than imported for the same reason. ``is_alive`` touches
the machine, and anything that touches the machine cannot be replayed.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta
from pathlib import Path

from conftest import (
    REPO,
    T0,
    make_agent,
    make_decision,
    make_event,
    make_lease,
    make_observation,
    make_write_intent,
)
from sincelast.config import Config
from sincelast.core.state import project_state
from sincelast.events import Event, EventKind
from sincelast.identity import AgentIdentity, content_revision
from sincelast.model import DecisionStatus, Resource, Revision, WriteIntent

CONFIG = Config(state_dir=Path("/home/dev/.local/state/sincelast"))


def event_for(
    kind: EventKind,
    payload: dict[str, object],
    *,
    at: datetime = T0,
    agent: AgentIdentity | None = None,
    key: str = "k",
    repo_root: str = REPO,
) -> Event:
    who = agent or make_agent()
    return make_event(
        kind, at=at, agent_key=who.key, repo_root=repo_root, payload=payload, idempotency_key=key
    )


def observe(
    *,
    at: datetime = T0,
    path: str = "src/auth.ts",
    body: str = "v1",
    agent: AgentIdentity | None = None,
    key: str = "o",
) -> Event:
    who = agent or make_agent()
    observation = make_observation(who, Resource(repo_root=REPO, path=path), _revision(body), at=at)
    return event_for(EventKind.OBSERVE, observation.to_json(), at=at, agent=who, key=key)


def _revision(body: str) -> Revision:
    return Revision(value=content_revision(body.encode()), kind="content")


# --------------------------------------------------------------------------- agents


def test_an_agent_seen_recently_is_live() -> None:
    state = project_state(
        [event_for(EventKind.SESSION_START, {"agent": make_agent().to_json()})],
        now=T0 + timedelta(minutes=1),
        config=CONFIG,
    )
    (agent,) = state.agents
    assert agent.agent_key == make_agent().key
    assert agent.live is True
    assert agent.identity is not None and agent.identity.session_id == "sess-claude-1"
    assert state.live_agents == (agent,)


def test_a_session_that_ended_is_not_live() -> None:
    who = make_agent()
    state = project_state(
        [
            event_for(EventKind.SESSION_START, {"agent": who.to_json()}, key="start"),
            event_for(
                EventKind.SESSION_END,
                {"agent": who.to_json()},
                at=T0 + timedelta(seconds=30),
                key="end",
            ),
        ],
        now=T0 + timedelta(minutes=1),
        config=CONFIG,
    )
    assert state.agents[0].ended is True
    assert state.agents[0].live is False
    assert state.live_agents == ()


def test_an_agent_not_heard_from_within_the_heartbeat_window_is_not_live() -> None:
    state = project_state(
        [event_for(EventKind.SESSION_START, {"agent": make_agent().to_json()})],
        now=T0 + timedelta(hours=1),
        config=CONFIG,
    )
    assert state.agents[0].live is False


def test_a_subagent_is_a_separate_agent_from_its_parent() -> None:
    """Scenario S6: a subagent's payload carries its *parent's* session id. Keyed on session
    alone the two merge, and the parent is then told its own child invalidated its reads."""
    parent = make_agent("sess-claude-1")
    child = make_agent("sess-claude-1", agent_id="agent-77", agent_type="general-purpose")
    assert parent.key != child.key
    state = project_state(
        [
            observe(agent=parent, key="parent-read"),
            observe(agent=child, path="src/cache.ts", key="child-read"),
        ],
        now=T0 + timedelta(minutes=1),
        config=CONFIG,
    )
    assert len(state.agents) == 2
    assert {agent.agent_key for agent in state.agents} == {parent.key, child.key}
    assert [dependency.resource.path for dependency in state.agent(parent.key).dependencies] == [
        "src/auth.ts"
    ]


def test_a_dead_process_is_not_live_even_inside_the_heartbeat_window() -> None:
    """Scenario S5, caught by the probe rather than by waiting out the heartbeat."""
    state = project_state(
        [event_for(EventKind.SESSION_START, {"agent": make_agent().to_json()})],
        now=T0 + timedelta(minutes=1),
        config=CONFIG,
        is_alive=lambda pid, create_time: False,
    )
    assert state.agents[0].live is False


def test_an_agent_with_no_pid_is_not_declared_dead_by_the_probe() -> None:
    """``is_alive`` is pid-reuse safe and so says False when it has nothing to match. That is
    the right answer to 'is this the same process' and the wrong one to 'discard this'."""
    pidless = make_agent(pid=None, create_time=None)
    state = project_state(
        [event_for(EventKind.SESSION_START, {"agent": pidless.to_json()}, agent=pidless)],
        now=T0 + timedelta(minutes=1),
        config=CONFIG,
        is_alive=lambda pid, create_time: False,
    )
    assert state.agents[0].live is True


# --------------------------------------------------------------------------- dependencies


def test_dependencies_are_the_reads_inside_the_ttl() -> None:
    now = T0 + timedelta(hours=4)
    state = project_state(
        [
            observe(at=T0, path="src/old.ts", key="old"),
            observe(at=now - timedelta(minutes=1), path="src/new.ts", key="new"),
        ],
        now=now,
        config=CONFIG,
    )
    assert [d.resource.path for d in state.agents[0].dependencies] == ["src/new.ts"]


def test_repeat_reads_of_one_revision_collapse_to_the_most_recent() -> None:
    state = project_state(
        [observe(at=T0 + timedelta(seconds=i), key=f"r{i}") for i in range(5)],
        now=T0 + timedelta(minutes=1),
        config=CONFIG,
    )
    (dependency,) = state.agents[0].dependencies
    assert dependency.at == T0 + timedelta(seconds=4)


def test_two_revisions_of_one_resource_stay_two_dependencies() -> None:
    state = project_state(
        [
            observe(at=T0, body="v1", key="v1"),
            observe(at=T0 + timedelta(seconds=1), body="v2", key="v2"),
        ],
        now=T0 + timedelta(minutes=1),
        config=CONFIG,
    )
    assert len(state.agents[0].dependencies) == 2


def test_a_refresh_counts_as_a_read() -> None:
    who = make_agent()
    observation = make_observation(who, at=T0 + timedelta(minutes=1))
    state = project_state(
        [
            observe(at=T0, key="read"),
            event_for(
                EventKind.REFRESH,
                observation.to_json(),
                at=T0 + timedelta(minutes=1),
                key="refresh",
            ),
        ],
        now=T0 + timedelta(minutes=2),
        config=CONFIG,
    )
    (dependency,) = state.agents[0].dependencies
    assert dependency.at == T0 + timedelta(minutes=1)


# --------------------------------------------------------------------------- intents


def test_only_live_write_intents_are_projected() -> None:
    now = T0 + timedelta(minutes=30)
    state = project_state(
        [
            event_for(
                EventKind.WRITE_INTENT,
                make_write_intent(at=T0, ttl_s=900).to_json(),
                at=T0,
                key="expired",
            ),
            event_for(
                EventKind.WRITE_INTENT,
                make_write_intent(at=now - timedelta(minutes=1)).to_json(),
                at=now - timedelta(minutes=1),
                key="live",
            ),
        ],
        now=now,
        config=CONFIG,
    )
    assert len(state.write_intents) == 1
    assert state.write_intents[0].at == now - timedelta(minutes=1)


def test_two_agents_intending_to_write_one_resource_both_survive_the_projection() -> None:
    """Acceptance criterion 2 depends on this: the collision is the relevance engine's to
    find, and it can only find it if the projection hands it both claims."""
    first, second = make_agent("sess-a"), make_agent("sess-b")
    state = project_state(
        [
            event_for(
                EventKind.WRITE_INTENT,
                make_write_intent(first).to_json(),
                agent=first,
                key="a",
            ),
            event_for(
                EventKind.WRITE_INTENT,
                make_write_intent(second).to_json(),
                agent=second,
                key="b",
            ),
        ],
        now=T0 + timedelta(minutes=1),
        config=CONFIG,
    )
    assert len(state.write_intents) == 2


def test_an_intent_whose_process_is_gone_is_not_live() -> None:
    state = project_state(
        [event_for(EventKind.WRITE_INTENT, make_write_intent().to_json())],
        now=T0 + timedelta(minutes=1),
        config=CONFIG,
        is_alive=lambda pid, create_time: False,
    )
    assert state.write_intents == ()


def test_one_agent_declaring_twice_produces_one_intent() -> None:
    state = project_state(
        [
            event_for(EventKind.WRITE_INTENT, make_write_intent(at=T0).to_json(), key="first"),
            event_for(
                EventKind.WRITE_INTENT,
                make_write_intent(at=T0 + timedelta(seconds=30)).to_json(),
                at=T0 + timedelta(seconds=30),
                key="second",
            ),
        ],
        now=T0 + timedelta(minutes=1),
        config=CONFIG,
    )
    assert len(state.write_intents) == 1
    assert state.write_intents[0].at == T0 + timedelta(seconds=30)


# --------------------------------------------------------------------------- decisions


def test_active_decisions_are_projected_and_superseded_ones_are_not() -> None:
    active = make_decision("Do not cache refresh tokens.")
    withdrawn = dataclasses.replace(
        make_decision("Cache them after all."), id="dec-2", status=DecisionStatus.SUPERSEDED
    )
    state = project_state(
        [
            event_for(EventKind.DECISION, active.to_json(), key="d1"),
            event_for(EventKind.DECISION, withdrawn.to_json(), key="d2"),
        ],
        now=T0 + timedelta(minutes=1),
        config=CONFIG,
    )
    assert [decision.id for decision in state.decisions] == ["dec-1"]


def test_the_latest_event_for_a_decision_id_wins() -> None:
    original = make_decision("Do not cache refresh tokens.")
    revised = dataclasses.replace(
        original,
        text="Superseded by the token rotation RFC.",
        at=original.at + timedelta(hours=1),
        superseded_by="dec-9",
    )
    state = project_state(
        [
            event_for(EventKind.DECISION, original.to_json(), key="d1"),
            event_for(
                EventKind.DECISION,
                revised.to_json(),
                at=original.at + timedelta(hours=1),
                key="d2",
            ),
        ],
        now=original.at + timedelta(hours=2),
        config=CONFIG,
    )
    assert state.decisions == (), "a decision pointing at its successor is no longer active"


# --------------------------------------------------------------------------- leases


def test_a_held_lease_is_projected_with_its_fencing_token() -> None:
    state = project_state(
        [event_for(EventKind.LEASE_ACQUIRE, make_lease(token=7).to_json())],
        now=T0 + timedelta(minutes=1),
        config=CONFIG,
    )
    (lease,) = state.leases
    assert lease.resource == "db-migration"
    assert lease.token == 7


def test_a_released_lease_is_not_held() -> None:
    state = project_state(
        [
            event_for(EventKind.LEASE_ACQUIRE, make_lease().to_json(), key="acquire"),
            event_for(
                EventKind.LEASE_RELEASE,
                make_lease().to_json(),
                at=T0 + timedelta(minutes=1),
                key="release",
            ),
        ],
        now=T0 + timedelta(minutes=2),
        config=CONFIG,
    )
    assert state.leases == ()


def test_an_expired_lease_is_not_held() -> None:
    state = project_state(
        [event_for(EventKind.LEASE_ACQUIRE, make_lease(ttl_s=60).to_json())],
        now=T0 + timedelta(minutes=5),
        config=CONFIG,
    )
    assert state.leases == ()


# --------------------------------------------------------------------------- scoping


def test_events_from_another_repository_are_excluded_when_a_root_is_given() -> None:
    state = project_state(
        [
            observe(key="mine"),
            event_for(
                EventKind.SESSION_START,
                {"agent": make_agent("sess-elsewhere").to_json()},
                agent=make_agent("sess-elsewhere"),
                key="theirs",
                repo_root="/home/dev/src/other",
            ),
        ],
        now=T0 + timedelta(minutes=1),
        config=CONFIG,
        repo_root=REPO,
    )
    assert [agent.agent_key for agent in state.agents] == [make_agent().key]
    assert state.repo_root == REPO


def test_a_worktree_read_is_not_a_dependency_of_the_primary_tree() -> None:
    """The projection scopes by the resource's tree, matching what the store returns.

    An event scoped to the repository can carry a resource from a worktree of it, because the
    two share every repo-relative path. Counting it here would let a read of one tree answer
    a question about the other.
    """
    who = make_agent()
    elsewhere = make_observation(
        who, Resource(repo_root="/home/dev/src/web-api-wt", path="src/auth.ts"), at=T0
    )
    state = project_state(
        [observe(key="mine"), event_for(EventKind.OBSERVE, elsewhere.to_json(), key="worktree")],
        now=T0 + timedelta(minutes=1),
        config=CONFIG,
        repo_root=REPO,
    )
    assert [d.resource.repo_root for d in state.agents[0].dependencies] == [REPO]
    assert state.undecodable == 1, "and the mismatch is counted, not silently dropped"


def test_an_undecodable_payload_is_counted_rather_than_raised_on() -> None:
    """Silence and 'nothing was wrong' must not look alike."""
    state = project_state(
        [
            event_for(EventKind.OBSERVE, {"resource": "not a mapping"}, key="broken"),
            observe(key="fine"),
        ],
        now=T0 + timedelta(minutes=1),
        config=CONFIG,
    )
    assert state.undecodable == 1
    assert len(state.agents[0].dependencies) == 1


def test_an_empty_log_projects_to_an_empty_state() -> None:
    state = project_state([], now=T0, config=CONFIG)
    assert state.agents == ()
    assert state.write_intents == ()
    assert state.decisions == ()
    assert state.leases == ()
    assert state.undecodable == 0


def test_the_projection_serialises() -> None:
    state = project_state(
        [observe(), event_for(EventKind.WRITE_INTENT, make_write_intent().to_json(), key="i")],
        now=T0 + timedelta(minutes=1),
        config=CONFIG,
    )
    rendered = state.to_json()
    assert rendered["repo_root"] is None
    assert rendered["agents"][0]["live"] is True
    assert isinstance(rendered["write_intents"], list)


def test_naive_timestamps_do_not_break_the_projection() -> None:
    """A producer that forgets a timezone must not take a hook down on a comparison."""
    naive = T0.replace(tzinfo=None)
    intent = WriteIntent(
        agent=make_agent(), resource=Resource(repo_root=REPO, path="src/auth.ts"), at=naive
    )
    state = project_state(
        [event_for(EventKind.WRITE_INTENT, intent.to_json(), at=naive, key="naive")],
        now=T0 + timedelta(minutes=1),
        config=CONFIG,
    )
    assert len(state.write_intents) == 1
