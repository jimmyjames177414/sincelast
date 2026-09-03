"""Appending, reading back, and the two derived queries the rest of the system lives on.

Real SQLite in ``tmp_path`` throughout. A store whose job is surviving concurrent writers
and a crash cannot be tested against a mock of itself.
"""

from __future__ import annotations

import dataclasses
import inspect
import os
import sqlite3
import stat
import types
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from conftest import (
    REPO,
    T0,
    make_agent,
    make_decision,
    make_event,
    make_lease,
    make_live_agent,
    make_observation,
    make_write_intent,
)
from sincelast.config import Config
from sincelast.core import open_store
from sincelast.core.store import SqliteEventStore
from sincelast.errors import StoreUnavailable
from sincelast.events import Event, EventKind
from sincelast.identity import AgentIdentity, content_revision
from sincelast.model import Resource, Revision


def store_at(tmp_path: Path, *, now: datetime = T0) -> SqliteEventStore:
    """A store whose clock is frozen, so every TTL assertion is exact rather than nearly."""
    return SqliteEventStore(Config(state_dir=tmp_path / "state"), clock=lambda: now)


def observe_event(
    *,
    path: str = "src/auth.ts",
    body: str = "v1",
    at: datetime = T0,
    agent: AgentIdentity | None = None,
    key: str = "toolu_1:observe",
    repo_root: str = REPO,
) -> Event:
    who = agent or make_agent()
    observation = make_observation(
        who, Resource(repo_root=repo_root, path=path), _revision(body), at=at
    )
    return Event(
        kind=EventKind.OBSERVE,
        at=at,
        agent_key=who.key,
        repo_root=repo_root,
        payload=observation.to_json(),
        idempotency_key=key,
    )


def unprobeable_agent(session_id: str = "sess-claude-1") -> AgentIdentity:
    """An agent whose process liveness cannot be determined, so only the TTL decides.

    ``conftest.make_agent`` defaults to pid 4242 at a fabricated creation time, which
    describes a process that does not exist on any machine running these tests -- so every
    liveness probe correctly calls it dead and every intent it declares is discarded. That
    is the right answer to the wrong question here: these tests are about TTLs and
    collapsing, and liveness has its own two tests below.
    """
    return make_agent(session_id, pid=None, create_time=None)


def intent_event(
    *,
    path: str = "src/auth.ts",
    at: datetime = T0,
    ttl_s: float = 900.0,
    agent: AgentIdentity | None = None,
    key: str = "toolu_1:intent",
) -> Event:
    who = agent or unprobeable_agent()
    intent = make_write_intent(who, Resource(repo_root=REPO, path=path), at=at, ttl_s=ttl_s)
    return Event(
        kind=EventKind.WRITE_INTENT,
        at=at,
        agent_key=who.key,
        repo_root=REPO,
        payload=intent.to_json(),
        idempotency_key=key,
    )


def _revision(body: str) -> Revision:
    return Revision(value=content_revision(body.encode()), kind="content")


# --------------------------------------------------------------------------- append


def test_append_assigns_sequential_seq_in_batch_order(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    stored = store.append([make_event(idempotency_key=f"k{i}") for i in range(4)])
    assert [event.seq for event in stored] == [1, 2, 3, 4]
    assert [event.idempotency_key for event in stored] == ["k0", "k1", "k2", "k3"]
    store.close()


def test_append_overwrites_a_caller_supplied_seq(tmp_path: Path) -> None:
    """Only the store can order concurrent appends, so a caller's guess is not honoured."""
    store = store_at(tmp_path)
    (stored,) = store.append([dataclasses.replace(make_event(idempotency_key="k"), seq=999)])
    assert stored.seq == 1
    store.close()


def test_append_of_an_empty_batch_writes_nothing(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    assert store.append([]) == []
    assert list(store.read_since(0)) == []
    store.close()


def test_duplicate_key_returns_the_stored_event_and_does_not_duplicate(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    first = store.append([make_event(idempotency_key="toolu_1", payload={"n": 1})])[0]
    second = store.append([make_event(idempotency_key="toolu_1", payload={"n": 2})])[0]
    assert second.seq == first.seq
    assert second.payload == {"n": 1}, "a repeat delivery must not overwrite the stored event"
    assert len(list(store.read_since(0))) == 1
    store.close()


def test_duplicate_key_within_one_batch_collapses(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    stored = store.append(
        [
            make_event(idempotency_key="dup"),
            make_event(idempotency_key="other"),
            make_event(idempotency_key="dup"),
        ]
    )
    assert [event.seq for event in stored] == [1, 2, 1]
    assert len(list(store.read_since(0))) == 2
    store.close()


def test_a_shared_key_within_one_batch_resolves_by_position_not_time(tmp_path: Path) -> None:
    """Within a batch the earlier *position* wins, whatever the timestamps say.

    Inserts run in batch order, so the collision is decided before ``at`` is ever compared.
    Harmless when the duplicate describes the same read twice -- a search listing one file
    twice -- and silently lossy when it does not, which is why a key must distinguish every
    event a producer can emit for one tool call, not merely every kind.
    """
    store = store_at(tmp_path)
    stored = store.append(
        [
            observe_event(path="src/auth.ts", at=T0 + timedelta(seconds=10), key="shared"),
            observe_event(path="src/cache.ts", at=T0, key="shared"),
        ]
    )
    assert [event.seq for event in stored] == [1, 1]
    (row,) = list(store.read_since(0))
    assert row.payload["resource"]["path"] == "src/auth.ts", "first in the batch, latest `at`"
    store.close()


def test_a_search_listing_one_file_twice_loses_nothing(tmp_path: Path) -> None:
    """The benign shape of the same collision, and the one producers actually hit."""
    store = store_at(tmp_path)
    stored = store.append(
        [
            observe_event(path="src/auth.ts", key="observe:g:src/auth.ts"),
            observe_event(path="src/cache.ts", key="observe:g:src/cache.ts"),
            observe_event(path="src/auth.ts", key="observe:g:src/auth.ts"),
        ]
    )
    assert len(stored) == 3, "every caller gets an answer"
    assert {event.payload["resource"]["path"] for event in store.read_since(0)} == {
        "src/auth.ts",
        "src/cache.ts",
    }
    store.close()


def test_stored_event_round_trips_every_field(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    payload = {"nested": {"list": [1, 2, {"deep": True}]}, "unicode": "auth.ts — café"}
    original = make_event(
        EventKind.DECISION,
        at=T0 + timedelta(seconds=7),
        agent_key="claude:sess-2:agent-77",
        repo_root=REPO,
        payload=payload,
        idempotency_key="round-trip",
    )
    (stored,) = store.append([original])
    (read_back,) = list(store.read_since(0))
    for event in (stored, read_back):
        assert event.kind is EventKind.DECISION
        assert event.at == original.at
        assert event.agent_key == original.agent_key
        assert event.repo_root == original.repo_root
        assert event.payload == payload
        assert event.idempotency_key == "round-trip"
        assert event.schema == original.schema
    store.close()


# --------------------------------------------------------------------------- read_since


def test_read_since_returns_events_after_the_given_seq(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    store.append([make_event(idempotency_key=f"k{i}") for i in range(5)])
    assert [event.seq for event in store.read_since(0)] == [1, 2, 3, 4, 5]
    assert [event.seq for event in store.read_since(3)] == [4, 5]
    assert list(store.read_since(5)) == []
    store.close()


def test_read_since_filters_by_repo_root(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    store.append(
        [
            make_event(idempotency_key="a", repo_root=REPO),
            make_event(idempotency_key="b", repo_root="/home/dev/src/other"),
            make_event(idempotency_key="c", repo_root=REPO),
        ]
    )
    assert [e.idempotency_key for e in store.read_since(0, repo_root=REPO)] == ["a", "c"]
    store.close()


def test_read_since_streams_rather_than_materialising(tmp_path: Path) -> None:
    """The log outlives every session that writes to it; loading it whole defeats the point.

    A generator that has not been started cannot have fetched a row, which is the strongest
    statement available from outside the implementation.
    """
    store = store_at(tmp_path)
    store.append([make_event(idempotency_key=f"k{i}") for i in range(50)])
    stream = store.read_since(0)
    assert isinstance(stream, types.GeneratorType)
    assert inspect.getgeneratorstate(stream) == inspect.GEN_CREATED
    assert next(iter(stream)).seq == 1
    stream.close()
    store.close()


def test_appending_into_an_open_stream_feeds_the_stream_its_own_writes(tmp_path: Path) -> None:
    """Documented, because it is surprising and it can build an endless loop.

    The stream is a live cursor on the same connection, so an append made while it is being
    consumed appears in it. A consumer that appends inside a ``read_since`` loop -- deriving
    a change from an observation, say -- will be handed its own event and go round again.
    Collect first, then append.
    """
    store = store_at(tmp_path)
    store.append([make_event(idempotency_key=f"k{index}") for index in range(3)])
    stream = iter(store.read_since(0))
    assert next(stream).idempotency_key == "k0"
    store.append([make_event(idempotency_key="written-mid-stream")])
    assert [event.idempotency_key for event in stream] == ["k1", "k2", "written-mid-stream"]
    store.close()


def test_out_of_order_arrival_is_ordered_by_seq_not_by_at(tmp_path: Path) -> None:
    """Hooks fire from separate processes, so ``at`` is not the log's ordering."""
    store = store_at(tmp_path)
    store.append(
        [
            make_event(idempotency_key="late", at=T0 + timedelta(minutes=10)),
            make_event(idempotency_key="early", at=T0 - timedelta(minutes=10)),
            make_event(idempotency_key="middle", at=T0),
        ]
    )
    read = list(store.read_since(0))
    assert [event.idempotency_key for event in read] == ["late", "early", "middle"]
    assert [event.seq for event in read] == [1, 2, 3]
    ats = [event.at for event in read]
    assert ats != sorted(ats), "the fixture must actually arrive out of order"
    store.close()


def test_reopening_the_store_sees_previously_appended_events(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    store.append([make_event(idempotency_key="durable")])
    store.close()
    reopened = store_at(tmp_path)
    assert [event.idempotency_key for event in reopened.read_since(0)] == ["durable"]
    assert reopened.append([make_event(idempotency_key="next")])[0].seq == 2
    reopened.close()


# --------------------------------------------------------------------------- observations


def test_observations_returns_only_that_agent_in_that_repo(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    mine, theirs = make_agent("sess-a"), make_agent("sess-b")
    store.append(
        [
            observe_event(agent=mine, path="src/auth.ts", key="a"),
            observe_event(agent=theirs, path="src/cache.ts", key="b"),
            observe_event(agent=mine, path="src/other.ts", key="c", repo_root="/home/dev/src/x"),
        ]
    )
    live = store.observations(mine.key, repo_root=REPO, since_s=3600)
    assert [o.resource.path for o in live] == ["src/auth.ts"]
    store.close()


def worktree_observe_event(*, at: datetime, key: str, path: str = "src/auth.ts") -> Event:
    """A read in a *worktree* of this repository, delivered on an event scoped to the primary.

    This is not a contrived payload. A worktree shares every repo-relative path with the
    repository it was cut from, so ``src/auth.ts`` names two different files, and a producer
    that scopes the event by the session's repository while resolving the resource against
    the tree the file actually lives in produces exactly this.
    """
    agent = make_agent()
    observation = make_observation(
        agent, Resource(repo_root="/home/dev/src/web-api-wt", path=path), at=at
    )
    return Event(
        kind=EventKind.OBSERVE,
        at=at,
        agent_key=agent.key,
        repo_root=REPO,
        payload=observation.to_json(),
        idempotency_key=key,
    )


def test_a_worktree_read_does_not_answer_for_the_primary_tree(tmp_path: Path) -> None:
    """The dependency belongs to the tree the *resource* is in, not the one the event names."""
    store = store_at(tmp_path)
    store.append(
        [
            observe_event(at=T0, key="primary"),
            worktree_observe_event(at=T0 + timedelta(seconds=1), key="worktree"),
        ]
    )
    primary = store.observations(make_agent().key, repo_root=REPO, since_s=3600)
    assert [o.resource.repo_root for o in primary] == [REPO]

    worktree = store.observations(
        make_agent().key, repo_root="/home/dev/src/web-api-wt", since_s=3600
    )
    assert [o.resource.repo_root for o in worktree] == ["/home/dev/src/web-api-wt"]
    store.close()


def test_compaction_never_collapses_two_trees_into_one(tmp_path: Path) -> None:
    """The sharper half: the two reads look identical on every column but the tree.

    Grouped by the event's root they collapse, and the survivor is whichever landed later --
    so a live dependency in one tree is destroyed by an unrelated read in another.
    """
    store = store_at(tmp_path)
    store.append(
        [
            observe_event(at=T0, key="primary"),
            worktree_observe_event(at=T0 + timedelta(seconds=1), key="worktree"),
        ]
    )
    assert store.compact(keep_s=10**6) == 0
    assert {event.idempotency_key for event in store.read_since(0)} == {"primary", "worktree"}
    store.close()


def test_observations_applies_the_dependency_ttl(tmp_path: Path) -> None:
    """Four hours ago is history, not something the agent is still reasoning from."""
    now = T0 + timedelta(hours=4)
    store = store_at(tmp_path, now=now)
    store.append(
        [
            observe_event(path="src/old.ts", at=T0, key="old"),
            observe_event(path="src/new.ts", at=now - timedelta(minutes=5), key="new"),
        ]
    )
    live = store.observations(make_agent().key, repo_root=REPO, since_s=7200)
    assert [o.resource.path for o in live] == ["src/new.ts"]
    everything = store.observations(make_agent().key, repo_root=REPO, since_s=10**6)
    assert {o.resource.path for o in everything} == {"src/old.ts", "src/new.ts"}
    store.close()


def test_observations_collapse_repeat_reads_of_the_same_revision(tmp_path: Path) -> None:
    """The main control on volume: an agent re-reads one unchanged file many times a turn."""
    store = store_at(tmp_path)
    store.append(
        [observe_event(body="v1", at=T0 + timedelta(seconds=i), key=f"read-{i}") for i in range(6)]
    )
    live = store.observations(make_agent().key, repo_root=REPO, since_s=3600)
    assert len(live) == 1
    assert live[0].at == T0 + timedelta(seconds=5), "the most recent read is the one kept"
    store.close()


def test_observations_keep_each_distinct_revision_of_one_resource(tmp_path: Path) -> None:
    """A re-read at a *new* revision is a Refresh and closes an invalidation. Collapsing it
    into the earlier read would destroy the only evidence that the refresh happened."""
    store = store_at(tmp_path)
    store.append(
        [
            observe_event(body="v1", at=T0, key="first"),
            observe_event(body="v2", at=T0 + timedelta(minutes=1), key="second"),
        ]
    )
    live = store.observations(make_agent().key, repo_root=REPO, since_s=3600)
    assert len(live) == 2
    assert live[-1].revision == _revision("v2")
    store.close()


def test_a_refresh_supersedes_an_earlier_read_of_the_same_revision(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    observe = observe_event(body="v1", at=T0, key="read")
    refresh = Event(
        kind=EventKind.REFRESH,
        at=T0 + timedelta(minutes=1),
        agent_key=observe.agent_key,
        repo_root=REPO,
        payload=make_observation(at=T0 + timedelta(minutes=1)).to_json(),
        idempotency_key="refresh",
    )
    store.append([observe, refresh])
    live = store.observations(make_agent().key, repo_root=REPO, since_s=3600)
    assert len(live) == 1
    assert live[0].at == T0 + timedelta(minutes=1)
    store.close()


def test_extra_keys_in_a_payload_are_ignored_rather_than_rejected(tmp_path: Path) -> None:
    """Producers carry diagnostic context alongside the entity keys, and must keep being able to.

    Every decoder reads what it needs by name. Tightening this into strict-key validation
    would fail a hook over a harmless extra field, so this test exists to make that a
    promise the code keeps rather than one a docstring makes.
    """
    store = store_at(tmp_path)
    observation = make_observation(at=T0)
    payload: dict[str, object] = dict(observation.to_json())
    payload |= {"tool_name": "Read", "absolute_path": f"{REPO}/src/auth.ts", "truncated": True}
    store.append(
        [
            Event(
                kind=EventKind.OBSERVE,
                at=T0,
                agent_key=make_agent().key,
                repo_root=REPO,
                payload=payload,
                idempotency_key="observe:toolu_extra",
            )
        ]
    )
    (live,) = store.observations(make_agent().key, repo_root=REPO, since_s=3600)
    assert live.resource.path == "src/auth.ts"
    assert live.revision == observation.revision
    (stored,) = list(store.read_since(0))
    assert stored.payload["tool_name"] == "Read", "and the extra context survives the round trip"
    store.close()


def test_observations_skip_a_payload_that_does_not_match_the_contract(tmp_path: Path) -> None:
    """A malformed payload is a producer bug; raising on it inside a hook is a worse one."""
    store = store_at(tmp_path)
    store.append(
        [
            Event(
                kind=EventKind.OBSERVE,
                at=T0,
                agent_key=make_agent().key,
                repo_root=REPO,
                payload={"resource": {"repo_root": REPO, "path": "src/a.ts"}, "revision": None},
                idempotency_key="broken",
            ),
            observe_event(key="good"),
        ]
    )
    live = store.observations(make_agent().key, repo_root=REPO, since_s=3600)
    assert [o.resource.path for o in live] == ["src/auth.ts"]
    assert len(list(store.read_since(0))) == 2, "the malformed event stays in the log"
    store.close()


# --------------------------------------------------------------------------- write intents


def test_write_intents_excludes_expired_ones_when_live_only(tmp_path: Path) -> None:
    now = T0 + timedelta(minutes=30)
    store = store_at(tmp_path, now=now)
    store.append(
        [
            intent_event(path="src/expired.ts", at=T0, ttl_s=900, key="expired"),
            intent_event(path="src/live.ts", at=now - timedelta(minutes=1), key="live"),
        ]
    )
    assert [i.resource.path for i in store.write_intents(repo_root=REPO)] == ["src/live.ts"]
    assert len(store.write_intents(repo_root=REPO, live_only=False)) == 2
    store.close()


def test_write_intents_collapses_repeat_declarations_by_one_agent(tmp_path: Path) -> None:
    """One agent declaring twice on one file has one intention, not a collision with itself."""
    store = store_at(tmp_path)
    store.append(
        [
            intent_event(at=T0, key="first"),
            intent_event(at=T0 + timedelta(seconds=30), key="second"),
        ]
    )
    intents = store.write_intents(repo_root=REPO)
    assert len(intents) == 1
    assert intents[0].at == T0 + timedelta(seconds=30)
    store.close()


def test_write_intents_from_two_agents_on_one_resource_are_both_returned(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    store.append(
        [
            intent_event(agent=unprobeable_agent("sess-a"), key="a"),
            intent_event(agent=unprobeable_agent("sess-b"), key="b"),
        ]
    )
    assert len(store.write_intents(repo_root=REPO)) == 2
    store.close()


def test_write_intents_keeps_a_claim_whose_liveness_cannot_be_determined(tmp_path: Path) -> None:
    """No pid recorded means no evidence the claimant is gone, and the TTL stays in charge."""
    store = store_at(tmp_path)
    store.append([intent_event(agent=make_agent(pid=None, create_time=None), key="pidless")])
    assert len(store.write_intents(repo_root=REPO)) == 1
    store.close()


def test_write_intents_keeps_a_claim_from_a_process_that_is_still_running(tmp_path: Path) -> None:
    pytest.importorskip("psutil")
    store = store_at(tmp_path)
    store.append([intent_event(agent=make_live_agent(), key="running")])
    assert len(store.write_intents(repo_root=REPO)) == 1
    store.close()


def test_write_intents_drops_a_claim_whose_process_is_provably_gone(tmp_path: Path) -> None:
    """Scenario S5: a closed terminal must not hold a file until the TTL runs out.

    The pid is this test's own -- alive -- with a creation time that cannot be its own. The
    process behind that pid is therefore somebody else's, so the claimant is gone.
    """
    pytest.importorskip("psutil")
    store = store_at(tmp_path)
    ghost = make_agent(pid=os.getpid(), create_time=1.0)
    store.append([intent_event(agent=ghost, key="ghost")])
    assert store.write_intents(repo_root=REPO) == []
    assert len(store.write_intents(repo_root=REPO, live_only=False)) == 1
    store.close()


# --------------------------------------------------------------------------- compaction


def test_compact_removes_superseded_reads_and_returns_the_count(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    store.append(
        [observe_event(body="v1", at=T0 + timedelta(seconds=i), key=f"r{i}") for i in range(5)]
    )
    assert store.compact(keep_s=10**6) == 4
    remaining = list(store.read_since(0))
    assert [event.idempotency_key for event in remaining] == ["r4"]
    assert len(store.observations(make_agent().key, repo_root=REPO, since_s=10**6)) == 1
    store.close()


def test_compact_keeps_the_newest_read_of_each_distinct_revision(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    store.append(
        [
            observe_event(body="v1", at=T0, key="v1a"),
            observe_event(body="v1", at=T0 + timedelta(seconds=1), key="v1b"),
            observe_event(body="v2", at=T0 + timedelta(seconds=2), key="v2a"),
        ]
    )
    assert store.compact(keep_s=10**6) == 1
    assert {e.idempotency_key for e in store.read_since(0)} == {"v1b", "v2a"}
    store.close()


def incomplete_observe_event(*, at: datetime, key: str, path: str = "src/auth.ts") -> Event:
    """A read the provider could not revision, because enrichment did not run.

    It carries ``revision: null`` deliberately -- a synthesised hash would differ from every
    real one and report STALE for ever -- so it decodes to None and can never become a false
    dependency. It exists to be the evidence that reads are arriving unenriched.
    """
    observation = make_observation(make_agent(), Resource(repo_root=REPO, path=path), at=at)
    payload = dict(observation.to_json())
    payload["revision"] = None
    payload["incomplete"] = "no revision: enrich_payload did not run"
    return Event(
        kind=EventKind.OBSERVE,
        at=at,
        agent_key=make_agent().key,
        repo_root=REPO,
        payload=payload,
        idempotency_key=key,
    )


def test_a_read_with_no_revision_never_becomes_a_dependency(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    store.append([incomplete_observe_event(at=T0, key="observe:toolu_x:norev")])
    assert store.observations(make_agent().key, repo_root=REPO, since_s=3600) == []
    assert len(list(store.read_since(0))) == 1, "but it stays in the log as evidence"
    store.close()


def test_a_complete_and_an_incomplete_read_must_not_share_an_idempotency_key(
    tmp_path: Path,
) -> None:
    """Both describe one tool call, and the one that matters is always the second.

    A duplicate key returns the *first* row stored, so an incomplete observation landing
    under the same key as its completed form does not merely lose the good one -- it hands
    the caller a success and the wrong event. Keys must separate completeness, not only kind.
    """
    store = store_at(tmp_path)
    incomplete = incomplete_observe_event(at=T0, key="observe:toolu_x")
    complete = observe_event(at=T0 + timedelta(seconds=1), key="observe:toolu_x")

    (alone,) = store.append([complete])
    assert alone.payload["revision"] is not None, "the complete read on its own is fine"

    collided = store_at(tmp_path / "collided")
    collided.append([incomplete])
    (returned,) = collided.append([complete])
    assert returned.payload["revision"] is None, "first write wins, so the good read is lost"
    assert collided.observations(make_agent().key, repo_root=REPO, since_s=3600) == []

    separated = store_at(tmp_path / "separated")
    separated.append(
        [
            incomplete_observe_event(at=T0, key="observe:toolu_x:norev"),
            observe_event(at=T0 + timedelta(seconds=1), key="observe:toolu_x"),
        ]
    )
    assert len(separated.observations(make_agent().key, repo_root=REPO, since_s=3600)) == 1
    for handle in (store, collided, separated):
        handle.close()


def test_compact_collapses_reads_that_arrived_without_a_revision(tmp_path: Path) -> None:
    """When enrichment is misconfigured every read is one of these, at full read volume."""
    store = store_at(tmp_path)
    store.append(
        [
            incomplete_observe_event(at=T0 + timedelta(seconds=index), key=f"norev-{index}")
            for index in range(20)
        ]
    )
    assert store.compact(keep_s=10**6) == 19
    (remaining,) = list(store.read_since(0))
    assert remaining.idempotency_key == "norev-19", "the most recent stays as the marker"
    store.close()


def test_compact_keeps_one_unrevisioned_read_per_resource(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    store.append(
        [
            incomplete_observe_event(at=T0, key="a1", path="src/auth.ts"),
            incomplete_observe_event(at=T0 + timedelta(seconds=1), key="a2", path="src/auth.ts"),
            incomplete_observe_event(at=T0, key="c1", path="src/cache.ts"),
        ]
    )
    assert store.compact(keep_s=10**6) == 1
    assert {e.idempotency_key for e in store.read_since(0)} == {"a2", "c1"}
    store.close()


def test_a_revisioned_read_does_not_erase_the_unrevisioned_marker(tmp_path: Path) -> None:
    """Enrichment can fail intermittently, and hiding that would be the same silent gap."""
    store = store_at(tmp_path)
    store.append(
        [
            incomplete_observe_event(at=T0, key="norev"),
            observe_event(at=T0 + timedelta(seconds=1), key="good"),
        ]
    )
    assert store.compact(keep_s=10**6) == 0
    assert {e.idempotency_key for e in store.read_since(0)} == {"norev", "good"}
    store.close()


def test_compact_removes_everything_past_the_horizon(tmp_path: Path) -> None:
    now = T0 + timedelta(days=2)
    store = store_at(tmp_path, now=now)
    store.append(
        [
            make_event(idempotency_key="ancient", at=T0),
            make_event(idempotency_key="recent", at=now - timedelta(minutes=1)),
        ]
    )
    assert store.compact(keep_s=3600) == 1
    assert [event.idempotency_key for event in store.read_since(0)] == ["recent"]
    store.close()


def test_seq_is_never_reused_after_compaction(tmp_path: Path) -> None:
    """Reusing a freed rowid would let ``read_since`` step over an event forever."""
    store = store_at(tmp_path)
    store.append([make_event(idempotency_key=f"k{i}", at=T0) for i in range(3)])
    assert store.compact(keep_s=-(10**6)) == 3
    assert list(store.read_since(0)) == []
    (fresh,) = store.append([make_event(idempotency_key="after")])
    assert fresh.seq == 4
    store.close()


def test_compact_on_an_empty_store_removes_nothing(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    assert store.compact(keep_s=3600) == 0
    store.close()


# --------------------------------------------------------------------------- on disk


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_state_dir_and_database_are_owner_only(tmp_path: Path) -> None:
    """It records repository paths, branch names and possibly the user's prompt text."""
    store = store_at(tmp_path)
    assert stat.S_IMODE(os.stat(tmp_path / "state").st_mode) == 0o700
    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600
    store.close()


def test_the_schema_has_nowhere_to_put_file_contents(tmp_path: Path) -> None:
    """Hashes only. A column for contents is how a store like this becomes a data breach."""
    store = store_at(tmp_path)
    conn = sqlite3.connect(str(store.path))
    columns = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
    conn.close()
    assert columns == {
        "seq",
        "kind",
        "at",
        "at_epoch",
        "agent_key",
        "repo_root",
        "idempotency_key",
        "schema_version",
        "payload",
        "resource_root",
        "resource_path",
        "revision",
    }
    store.close()


def test_open_store_returns_a_working_store_for_the_default_entry_point(tmp_path: Path) -> None:
    store = open_store(Config(state_dir=tmp_path / "state"))
    assert store.append([make_event(idempotency_key="via-open-store")])[0].seq == 1
    store.close()


def test_observations_and_intents_survive_a_reopen(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    store.append([observe_event(key="o"), intent_event(key="i")])
    store.close()
    reopened = store_at(tmp_path)
    assert len(reopened.observations(make_agent().key, repo_root=REPO, since_s=3600)) == 1
    assert len(reopened.write_intents(repo_root=REPO)) == 1
    reopened.close()


# --------------------------------------------------------------------------- fencing tokens


def test_tokens_are_strictly_increasing_within_a_scope(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    assert [store.next_token("db-migration") for _ in range(4)] == [1, 2, 3, 4]
    store.close()


def test_token_scopes_do_not_interfere(tmp_path: Path) -> None:
    """A token means something to the resource it guards."""
    store = store_at(tmp_path)
    assert store.next_token("db-migration") == 1
    assert store.next_token("deploy:prod") == 1
    assert store.next_token("db-migration") == 2
    store.close()


def test_tokens_survive_compaction(tmp_path: Path) -> None:
    """The counter is its own table for this reason.

    Derived from the log it would reset the moment the events it was derived from were
    compacted away, and start reissuing tokens it had already handed out -- which is the same
    defect as duplicating one, arriving later.
    """
    store = store_at(tmp_path)
    first = [store.next_token("db-migration") for _ in range(3)]
    store.append([make_event(idempotency_key="k", at=T0)])
    assert store.compact(keep_s=-(10**6)) == 1
    assert store.next_token("db-migration") == max(first) + 1
    store.close()


def test_tokens_survive_a_reopen(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    assert store.next_token("db-migration") == 1
    store.close()
    reopened = store_at(tmp_path)
    assert reopened.next_token("db-migration") == 2
    reopened.close()


def test_allocating_a_token_from_a_closed_store_raises(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    store.close()
    with pytest.raises(StoreUnavailable):
        store.next_token("db-migration")


# --------------------------------------------------------------------------- ledgers


def ledger_event(kind: EventKind, payload: dict[str, object], *, key: str) -> Event:
    return Event(
        kind=kind,
        at=T0,
        agent_key=make_agent().key,
        repo_root=REPO,
        payload=payload,
        idempotency_key=key,
    )


def test_decisions_returns_the_latest_event_per_id(tmp_path: Path) -> None:
    """One decoder for a decision payload, so two cannot drift apart."""
    store = store_at(tmp_path)
    original = make_decision("Do not cache refresh tokens.")
    revised = dataclasses.replace(original, text="Rotate them hourly.", at=T0 + timedelta(hours=1))
    store.append(
        [
            ledger_event(EventKind.DECISION, original.to_json(), key="d1"),
            ledger_event(EventKind.DECISION, revised.to_json(), key="d2"),
        ]
    )
    (decision,) = store.decisions(repo_root=REPO)
    assert decision.text == "Rotate them hourly."
    store.close()


def test_decisions_excludes_the_superseded_unless_asked(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    active = make_decision("Do not cache refresh tokens.")
    lifted = dataclasses.replace(make_decision("Cache them."), id="dec-2", superseded_by="dec-9")
    store.append(
        [
            ledger_event(EventKind.DECISION, active.to_json(), key="d1"),
            ledger_event(EventKind.DECISION, lifted.to_json(), key="d2"),
        ]
    )
    assert [d.id for d in store.decisions(repo_root=REPO)] == ["dec-1"]
    assert [d.id for d in store.decisions(repo_root=REPO, active_only=False)] == ["dec-1", "dec-2"]
    store.close()


def test_decisions_are_scoped_to_the_repository(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    mine = ledger_event(EventKind.DECISION, make_decision().to_json(), key="mine")
    store.append(
        [mine, dataclasses.replace(mine, repo_root="/home/dev/src/x", idempotency_key="o")]
    )
    assert len(store.decisions(repo_root=REPO)) == 1
    store.close()


def test_leases_reports_what_is_held(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    store.append(
        [ledger_event(EventKind.LEASE_ACQUIRE, make_lease(token=7).to_json(), key="acquire")]
    )
    (lease,) = store.leases(repo_root=REPO)
    assert (lease.resource, lease.token) == ("db-migration", 7)
    store.close()


def test_a_released_lease_is_not_held(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    store.append(
        [
            ledger_event(EventKind.LEASE_ACQUIRE, make_lease().to_json(), key="acquire"),
            ledger_event(EventKind.LEASE_RELEASE, make_lease().to_json(), key="release"),
        ]
    )
    assert store.leases(repo_root=REPO) == []
    assert len(store.leases(repo_root=REPO, held_only=False)) == 1
    store.close()


def test_an_expired_lease_is_not_held(tmp_path: Path) -> None:
    """Expiry is the mechanism for a lease, where liveness is the one for a write intent.

    A lease is a time-bounded claim whose fencing token makes a late holder rejectable, so it
    does not need the holder to still be running to be safe. A write intent has no token and
    must therefore be released early when its claimant dies.
    """
    store = store_at(tmp_path, now=T0 + timedelta(hours=1))
    store.append(
        [ledger_event(EventKind.LEASE_ACQUIRE, make_lease(ttl_s=60).to_json(), key="acquire")]
    )
    assert store.leases(repo_root=REPO) == []
    store.close()


def test_a_malformed_lease_payload_is_skipped_not_raised_on(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    store.append(
        [
            ledger_event(EventKind.LEASE_ACQUIRE, {"resource": "db-migration"}, key="broken"),
            ledger_event(EventKind.LEASE_ACQUIRE, make_lease().to_json(), key="good"),
        ]
    )
    assert [lease.resource for lease in store.leases(repo_root=REPO)] == ["db-migration"]
    store.close()
