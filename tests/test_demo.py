"""The bundled synthetic fixture.

Two jobs. First, prove the fixture round-trips through the real model types, so a change to
the shared contract breaks it loudly instead of leaving it describing a shape that no longer
exists. Second, prove it actually exercises the scenarios the product claims -- a read, a
write-only peer's change, a HIGH invalidation, a MEDIUM test-file one, a suppressed count, a
live collision, a decision conflict and a degraded reason -- because a demo that shows only
the happy path is marketing rather than a fixture.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sincelast.cli import demo
from sincelast.events import EventKind
from sincelast.model import (
    ActionKind,
    ConflictKind,
    Relevance,
    RelevanceSignal,
    Source,
)

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = json.loads((ROOT / "schemas" / "event.schema.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def document() -> dict[str, object]:
    return demo.load_document()


# ------------------------------------------------------------------ round-trip


def test_the_check_round_trips_through_the_real_model(document: dict[str, object]) -> None:
    """``to_json()`` reproduces the file exactly, derived fields included -- so if the file
    claims ``coherent: false`` and ``worst: HIGH``, the real type has to agree."""
    assert demo.demo_check().to_json() == document["check"]


def test_every_event_round_trips(document: dict[str, object]) -> None:
    source = document["events"]
    assert isinstance(source, list)
    assert [event.to_json() for event in demo.demo_events()] == source


def test_agents_round_trip(document: dict[str, object]) -> None:
    agents = document["agents"]
    assert isinstance(agents, dict)
    loaded = {a.key: a for a in (demo.agent_from_json(v) for v in agents.values())}
    assert loaded.keys() == set(demo.demo_agents())
    for raw in agents.values():
        assert demo.agent_from_json(raw).to_json() == raw


def test_events_validate_against_the_shipped_schema(document: dict[str, object]) -> None:
    events = document["events"]
    assert isinstance(events, list)
    kinds = SCHEMA["$defs"]["event_kind"]["enum"]
    for raw in events:
        assert set(raw) <= set(SCHEMA["properties"]), f"unknown key in {raw}"
        for required in SCHEMA["required"]:
            assert required in raw
        assert raw["kind"] in kinds
        assert isinstance(raw["payload"], dict)
        assert raw["idempotency_key"]


def test_sequence_numbers_are_ordered_and_unique() -> None:
    events = demo.demo_events()
    seqs = [e.seq for e in events]
    assert seqs == sorted(seqs) == list(range(1, len(events) + 1))
    assert len({e.idempotency_key for e in events}) == len(events)
    assert [e.at for e in events] == sorted(e.at for e in events)


# ------------------------------------------------------------------ it is labelled


def test_the_fixture_says_it_is_synthetic(document: dict[str, object]) -> None:
    assert document["demo"] is True
    assert "DEMO DATA" in str(document["label"])
    assert "SYNTHETIC" in str(document["$comment"]).upper()


def test_the_fixture_is_the_only_place_data_is_invented() -> None:
    """Every other module derives what it shows; only this file states it."""
    assert demo.DEMO_PATH.name == "demo-events.json"
    assert demo.DEMO_PATH.is_file()


# ------------------------------------------------------------------ what it exercises


def test_it_contains_a_claude_read() -> None:
    reads = [
        e
        for e in demo.demo_events()
        if e.kind is EventKind.OBSERVE and e.agent_key.startswith("claude:")
    ]
    assert reads
    assert all(e.payload["source"] == "hook" for e in reads)


def test_every_payload_is_the_model_types_own_serialisation() -> None:
    """The store decodes ``payload['agent']`` and ``payload['resource']['path']``; a fixture
    in any other shape would round-trip through the model types and still be invisible to
    ``core``, which is exactly the defect this asserts against."""
    required = SCHEMA["$defs"]["payload_for_kind"]
    for event in demo.demo_events():
        ref = required[event.kind.value]
        spec = SCHEMA["$defs"][ref.rsplit("/", 1)[-1]]
        for key in spec.get("required", ()):
            assert key in event.payload, f"{event.kind.value} payload is missing {key}"

    for event in demo.demo_events():
        if event.kind is EventKind.OBSERVE:
            observation = demo.observation_from_json(event.payload)
            assert observation is not None
            assert observation.to_json() == event.payload
        if event.kind is EventKind.WRITE_INTENT:
            intent = demo.write_intent_from_json(event.payload)
            assert intent is not None
            assert intent.to_json() == event.payload
        if event.kind is EventKind.CHANGE:
            assert demo.change_from_json(event.payload).to_json() == event.payload


def test_the_fixture_decodes_through_the_real_store_contract() -> None:
    """The authoritative decoder lives in ``core``. Skipped rather than failed while that
    layer is still being written: a red test there would say nothing about this fixture."""
    state = pytest.importorskip("sincelast.core.state")
    for event in demo.demo_events():
        if event.kind is EventKind.OBSERVE:
            assert state.decode_observation(event.payload) is not None, event.payload
        elif event.kind is EventKind.WRITE_INTENT:
            assert state.decode_write_intent(event.payload) is not None, event.payload
        elif event.kind is EventKind.DECISION:
            assert state.decode_decision(event.payload) is not None, event.payload
        elif event.kind is EventKind.LEASE_ACQUIRE:
            assert state.decode_lease(event.payload) is not None, event.payload


def test_it_names_only_writers_that_a_live_run_could_name() -> None:
    """Codex publishes no hook surface, so its writes arrive through git with no name on them.
    A demo that showed "changed by codex/..." would promise what no real run can print."""
    named = [i.change.by for i in demo.demo_check().invalidations if i.change.by is not None]
    assert named
    assert {by.provider for by in named} == {"claude"}
    assert not [e for e in demo.demo_events() if e.agent_key.startswith("codex:")]


def test_it_contains_a_high_same_resource_invalidation() -> None:
    check = demo.demo_check()
    (high,) = [i for i in check.invalidations if i.resource.path == "src/auth.ts"]
    assert high.relevance is Relevance.HIGH
    assert high.signal is RelevanceSignal.SAME_RESOURCE
    assert high.observed != high.current
    assert high.change.by is not None and high.change.by.display == "claude/payments"
    assert high.change.source is Source.GIT
    assert high.reason.strip()


def test_it_contains_an_unattributed_invalidation() -> None:
    """The git layer never attributes: attribution only happens when a hook CHANGE event can
    be correlated against one. A peer with no hook surface, a shell command or a human in an
    editor therefore produces real, invalidating changes with no known author -- the common
    case for exactly the peers this project exists to report."""
    check = demo.demo_check()
    (orphan,) = [i for i in check.invalidations if i.change.by is None]
    assert orphan.relevance is Relevance.HIGH, "an unattributed change invalidates just as much"
    assert "author unknown" in orphan.reason
    assert "None" not in orphan.reason


def test_it_contains_a_medium_test_file_invalidation() -> None:
    """Same-file-different-symbol and test-adjacency are reported as MEDIUM with the reason
    stated. The false-alarm rate is what decides whether agents keep reading these."""
    check = demo.demo_check()
    (medium,) = [i for i in check.invalidations if i.relevance is Relevance.MEDIUM]
    assert medium.signal is RelevanceSignal.TEST_FOR_RESOURCE
    assert medium.resource.path.startswith("tests/")
    assert "test" in medium.reason


def test_it_reports_a_suppressed_count() -> None:
    assert demo.demo_check().suppressed > 0


def test_it_contains_a_live_write_collision() -> None:
    check = demo.demo_check()
    (collision,) = [c for c in check.conflicts if c.kind is ConflictKind.WRITE_COLLISION]
    assert collision.subjects
    assert len(collision.evidence) == 2

    now = demo.demo_now()
    intents = [i for i in demo.demo_write_intents() if i.resource.path in collision.subjects]
    assert len(intents) == 2
    assert all(i.is_live(now) for i in intents), "an expired intent is not a collision"
    assert len({i.agent.key for i in intents}) == 2


def test_it_contains_a_decision_conflict() -> None:
    check = demo.demo_check()
    (conflict,) = [c for c in check.conflicts if c.kind is ConflictKind.DECISION_CONFLICT]
    decisions = [e for e in demo.demo_events() if e.kind is EventKind.DECISION]
    assert decisions
    assert decisions[0].payload["id"] in conflict.subjects


def test_it_contains_exactly_one_degraded_reason() -> None:
    """A confident COHERENT from a system that cannot see is the worst possible output, so
    the fixture must show what degradation looks like."""
    (reason,) = demo.demo_check().degraded
    assert "write-only" in reason


def test_it_contains_an_unattributed_change() -> None:
    """A shell command, an editor or a peer with no hook surface leaves no attribution, and
    an unattributed change still invalidates."""
    changes = [e for e in demo.demo_events() if e.kind is EventKind.CHANGE]
    assert [c for c in changes if c.payload.get("by") is None]


def test_the_check_is_not_coherent_and_names_its_worst() -> None:
    check = demo.demo_check()
    assert check.coherent is False
    assert check.worst is Relevance.HIGH
    assert check.action is ActionKind.EDIT


# ------------------------------------------------------------------ derived views


def test_observations_rebuild_as_real_model_objects() -> None:
    observations = demo.demo_observations()
    assert len(observations) == 3
    assert {o.resource.path for o in observations} == {
        "src/auth.ts",
        "src/cache.ts",
        "src/config.ts",
    }
    assert all(o.source is Source.HOOK for o in observations)
    assert all(o.agent.provider == "claude" for o in observations)
    assert all(o.tool_use_id for o in observations)


def test_write_intents_rebuild_as_real_model_objects() -> None:
    intents = demo.demo_write_intents()
    assert len(intents) == 2
    assert all(i.expires_at() > i.at for i in intents)


def test_doctor_shows_the_interesting_failure() -> None:
    """Hooks configured and reads not arriving is the case that matters: the tool looks
    installed and is silently not running."""
    ok, reasons = demo.demo_doctor()
    assert ok is False
    assert reasons
    assert any("fired 0 times" in r for r in reasons)


def test_repo_root_and_now_are_usable() -> None:
    assert demo.demo_repo_root() == "/home/dev/src/web-api"
    assert demo.demo_now().tzinfo is not None


# ------------------------------------------------------------------ public repo hygiene


# Reversed so the guard can scan the file that defines it without tripping on its own
# parameter list. These are the private identifiers of the environment this was written in.
BANNED = ("erutnecca", "tsyhtema", "eniyks", "rellimasemaj")


@pytest.mark.parametrize("reversed_word", BANNED)
def test_no_private_identifiers_anywhere_in_the_source(reversed_word: str) -> None:
    """Public repository. Neutral names only: /home/dev, web-api, payments."""
    banned = reversed_word[::-1]
    targets = [
        *(ROOT / "src").rglob("*.py"),
        *(ROOT / "src").rglob("*.json"),
        *(ROOT / "schemas").rglob("*.json"),
        *(Path(__file__).resolve().parent.glob("test_cli.py")),
        *(Path(__file__).resolve().parent.glob("test_demo.py")),
        *(Path(__file__).resolve().parent.glob("test_hook_entry.py")),
        *(Path(__file__).resolve().parent.glob("test_interop.py")),
        *(Path(__file__).resolve().parent.glob("test_render.py")),
    ]
    assert targets
    for path in targets:
        assert banned not in path.read_text(encoding="utf-8").lower(), path


def test_the_fixture_uses_neutral_paths(document: dict[str, object]) -> None:
    text = json.dumps(document)
    assert "/home/dev/" in text
    assert "web-api" in text
    for real_home in ("/Users/", "C:\\\\Users", "/home/runner"):
        assert real_home not in text
