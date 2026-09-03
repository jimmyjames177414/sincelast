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
    make_event,
    make_live_agent,
    make_observation,
    make_write_intent,
)
from sincelast.config import Config
from sincelast.core import open_store
from sincelast.core.store import SqliteEventStore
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
