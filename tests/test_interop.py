"""Interoperability with `rollcall`.

`rollcall` declares an ``ActivityEvent`` type, ships a ``$defs.event`` schema and a
deserialiser for it, and never populates the array. These tests hold `sincelast` to filling
exactly that shape, and to the one-way, no-dependency boundary that makes it safe: neither
project may ever import or declare the other.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

import pytest

from conftest import REPO, make_event
from sincelast.cli import interop
from sincelast.events import Event, EventKind

SCHEMA = json.loads(
    (Path(__file__).resolve().parent.parent / "schemas" / "event.schema.json").read_text(
        encoding="utf-8"
    )
)
ACTIVITY_EVENT = SCHEMA["$defs"]["activity_event"]


def _validate(row: dict[str, object]) -> None:
    """Enough of draft 2020-12 to hold the contract, with no dependency to do it.

    ``additionalProperties: false`` is the sharp edge: an extra key does not degrade the
    event, it fails validation of `rollcall`'s entire snapshot.
    """
    assert ACTIVITY_EVENT["additionalProperties"] is False
    assert set(row) <= set(ACTIVITY_EVENT["properties"]), f"extra keys: {row}"
    for required in ACTIVITY_EVENT["required"]:
        assert required in row, f"missing {required}"
    for key, value in row.items():
        spec = ACTIVITY_EVENT["properties"][key]
        assert spec["type"] == "string"
        assert isinstance(value, str), f"{key} must be a string, got {type(value)}"
        if "pattern" in spec:
            assert re.match(spec["pattern"], value), f"{key}={value!r} fails {spec['pattern']}"


# ------------------------------------------------------------------ the shape


def test_every_kind_exports_the_activity_event_shape() -> None:
    events = [make_event(kind) for kind in EventKind]
    rows = interop.export_rollcall_events(events)
    assert len(rows) == len(list(EventKind))
    for row in rows:
        _validate(row)


def test_keys_are_exactly_the_five_rollcall_declares() -> None:
    (row,) = interop.export_rollcall_events([make_event()])
    assert tuple(row) == interop.ROLLCALL_EVENT_KEYS
    assert tuple(row) == ("at", "kind", "subject", "detail", "source")


def test_at_round_trips_through_rollcalls_deserialiser_contract() -> None:
    """`rollcall` parses ``at`` with ``datetime.fromisoformat``."""
    (row,) = interop.export_rollcall_events([make_event()])
    assert isinstance(datetime.fromisoformat(str(row["at"])), datetime)


def test_source_follows_rollcalls_namespace_convention() -> None:
    """``claude:agents-json``, ``os:process``, ``git`` -- so a reader can tell a hook-derived
    event from a git-derived one with no knowledge of this project."""
    rows = interop.export_rollcall_events(
        [
            make_event(EventKind.OBSERVE, payload={"resource": "src/auth.ts"}),
            make_event(EventKind.CHANGE, payload={"resource": "src/auth.ts"}),
            make_event(EventKind.WRITE_INTENT, payload={"resource": "src/auth.ts"}),
        ]
    )
    assert [r["source"] for r in rows] == [
        "sincelast:hook",
        "sincelast:git",
        "sincelast:declared",
    ]


def test_payload_source_wins_over_the_default() -> None:
    (row,) = interop.export_rollcall_events(
        [make_event(EventKind.OBSERVE, payload={"resource": "a.ts", "source": "inferred"})]
    )
    assert row["source"] == "sincelast:inferred"


def test_kind_is_the_sincelast_event_kind() -> None:
    rows = interop.export_rollcall_events([make_event(k) for k in EventKind])
    assert [r["kind"] for r in rows] == [k.value for k in EventKind]


# ------------------------------------------------------------------ the content


def test_a_read_names_the_resource_and_the_revision() -> None:
    (row,) = interop.export_rollcall_events(
        [
            make_event(
                EventKind.OBSERVE,
                payload={
                    "resource": "src/auth.ts",
                    "revision": {"value": "sha256:abcdef1234", "kind": "content"},
                },
            )
        ]
    )
    assert row["subject"] == "src/auth.ts"
    assert "read src/auth.ts at abcdef1" in str(row["detail"])


def test_the_canonical_payload_shape_is_what_is_read() -> None:
    """A payload is the model type's own ``to_json()``: ``resource`` is an object, not a
    path string, and the actor is a nested identity."""
    from conftest import make_agent, make_change, make_observation

    observation = make_observation()
    change = make_change(by=make_agent("sess-codex-9", provider="codex", label="payments"))
    rows = interop.export_rollcall_events(
        [
            make_event(EventKind.OBSERVE, payload=observation.to_json(), idempotency_key="a"),
            make_event(EventKind.CHANGE, payload=change.to_json(), idempotency_key="b"),
        ]
    )
    assert rows[0]["subject"] == "src/auth.ts"
    assert "claude/sess-cla read src/auth.ts" in str(rows[0]["detail"])
    assert rows[1]["subject"] == "src/auth.ts"
    assert "codex/payments changed src/auth.ts" in str(rows[1]["detail"])
    for row in rows:
        _validate(row)


def test_a_lease_payload_names_its_owner() -> None:
    from conftest import make_lease

    (row,) = interop.export_rollcall_events(
        [make_event(EventKind.LEASE_ACQUIRE, payload=make_lease().to_json())]
    )
    assert row["subject"] == "db-migration"
    assert "acquired the db-migration lease" in str(row["detail"])


def test_a_decision_payload_names_its_author_and_scope() -> None:
    from conftest import make_decision

    (row,) = interop.export_rollcall_events(
        [make_event(EventKind.DECISION, payload=make_decision().to_json())]
    )
    assert row["subject"] == "dec-1"
    assert "src/auth/**" in str(row["detail"])


def test_an_unattributed_change_says_so_rather_than_guessing() -> None:
    """A peer with no hook surface, a shell command or an editor leaves no attribution, and
    an unattributed change still invalidates."""
    (row,) = interop.export_rollcall_events(
        [
            Event(
                kind=EventKind.CHANGE,
                at=make_event().at,
                agent_key="",
                repo_root=REPO,
                payload={
                    "resource": "src/auth.ts",
                    "before": {"value": "sha256:aaa1111"},
                    "after": {"value": "sha256:bbb2222"},
                    "by": None,
                },
                idempotency_key="k",
            )
        ]
    )
    assert "unattributed" in str(row["detail"])
    _validate(row)


def test_peer_names_are_recovered_from_session_start() -> None:
    """So the export reads well with no `rollcall` installed at all."""
    events = [
        make_event(
            EventKind.SESSION_START,
            agent_key="codex:sess-9:-",
            payload={"display": "codex/payments", "cwd": REPO},
            idempotency_key="a",
        ),
        make_event(
            EventKind.CHANGE,
            agent_key="codex:sess-9:-",
            payload={"resource": "src/auth.ts"},
            idempotency_key="b",
        ),
    ]
    rows = interop.export_rollcall_events(events)
    assert "codex/payments changed src/auth.ts" in str(rows[1]["detail"])


def test_supplied_labels_beat_the_ones_derived_from_the_log() -> None:
    events = [
        make_event(
            EventKind.SESSION_START,
            agent_key="codex:sess-9:-",
            payload={"display": "codex/stale-name"},
            idempotency_key="a",
        ),
        make_event(
            EventKind.OBSERVE,
            agent_key="codex:sess-9:-",
            payload={"resource": "a.ts"},
            idempotency_key="b",
        ),
    ]
    rows = interop.export_rollcall_events(events, labels={"codex:sess-9:-": "codex/payments"})
    assert "codex/payments read a.ts" in str(rows[1]["detail"])


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"resource": None},
        {"revision": "not a dict"},
        {"scope": "not a list"},
        {"ttl_s": "soon"},
    ],
)
def test_a_malformed_payload_still_produces_a_valid_row(payload: dict[str, Any]) -> None:
    """These records come from concurrent hook processes and another layer owns the payload
    contract; an export that dies on one loses all the good ones with it."""
    for kind in EventKind:
        rows = interop.export_rollcall_events([make_event(kind, payload=payload)])
        assert len(rows) == 1
        _validate(rows[0])


def test_a_hostile_record_does_not_lose_the_good_ones() -> None:
    class Hostile:
        kind = EventKind.OBSERVE
        agent_key = "x"
        repo_root = REPO
        payload: ClassVar[dict[str, Any]] = {}

        @property
        def at(self) -> datetime:
            raise ValueError("no clock here")

    events: list[Any] = [make_event(), Hostile(), make_event(idempotency_key="k2")]
    assert len(interop.export_rollcall_events(events)) == 2


def test_long_free_text_is_clipped() -> None:
    (row,) = interop.export_rollcall_events(
        [make_event(EventKind.TASK, payload={"text": "word " * 500})]
    )
    assert len(str(row["detail"])) <= 160


# ------------------------------------------------------------------ the boundary


def test_exporting_never_imports_rollcall() -> None:
    """One-way, optional, over a file format. A dependency in either direction would be a
    mistake: a hook fires in milliseconds and a `rollcall` collect takes seconds."""
    probe = (
        "import sys, json;"
        "from sincelast.cli import interop;"
        "from sincelast.events import Event, EventKind;"
        "from datetime import datetime, timezone;"
        "e=Event(kind=EventKind.OBSERVE, at=datetime.now(timezone.utc), agent_key='a',"
        " repo_root='/r', payload={'resource':'a.ts'}, idempotency_key='k');"
        "interop.export_rollcall_events([e]);"
        "print([m for m in sys.modules if m == 'rollcall' or m.startswith('rollcall.')])"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]"


def test_rollcall_is_not_a_declared_dependency() -> None:
    text = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text(encoding="utf-8")
    assert "dependencies = []" in text
    for line in text.splitlines():
        if line.strip().startswith("#"):
            continue
        assert "rollcall" not in line, f"rollcall must never be declared: {line!r}"


def test_no_source_file_imports_rollcall() -> None:
    root = Path(__file__).resolve().parent.parent / "src"
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "import rollcall" not in text, path
        assert "from rollcall" not in text, path


# ------------------------------------------------------------------ optional enrichment


def test_labels_are_empty_when_rollcall_is_not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Absent, `sincelast` loses labels and nothing else."""
    monkeypatch.setattr(interop.shutil, "which", lambda name: None)
    assert interop.rollcall_labels() == {}


def test_labels_are_read_from_a_rollcall_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = {
        "sessions": [
            {
                "provider": "codex",
                "session_id": "sess-9",
                "name": {"value": "payments", "provenance": "reported"},
            },
            {"provider": "claude", "session_id": "sess-1", "name": "web-api"},
        ]
    }
    monkeypatch.setattr(interop.shutil, "which", lambda name: "/usr/bin/rollcall")
    monkeypatch.setattr(
        interop.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, json.dumps(snapshot), ""),
    )
    assert interop.rollcall_labels() == {
        "codex:sess-9:-": "codex/payments",
        "claude:sess-1:-": "claude/web-api",
    }


@pytest.mark.parametrize(
    "outcome",
    [
        subprocess.CompletedProcess(["rollcall"], 1, "", "boom"),
        subprocess.CompletedProcess(["rollcall"], 0, "not json", ""),
        subprocess.CompletedProcess(["rollcall"], 0, "[]", ""),
        subprocess.CompletedProcess(["rollcall"], 0, '{"sessions": ["not a dict"]}', ""),
    ],
)
def test_a_broken_rollcall_costs_labels_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch, outcome: subprocess.CompletedProcess[str]
) -> None:
    monkeypatch.setattr(interop.shutil, "which", lambda name: "/usr/bin/rollcall")
    monkeypatch.setattr(interop.subprocess, "run", lambda *a, **k: outcome)
    assert interop.rollcall_labels() == {}


def test_a_hanging_rollcall_costs_labels_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def timeout(*args: object, **kwargs: object) -> object:
        raise subprocess.TimeoutExpired(cmd="rollcall", timeout=2.0)

    monkeypatch.setattr(interop.shutil, "which", lambda name: "/usr/bin/rollcall")
    monkeypatch.setattr(interop.subprocess, "run", timeout)
    assert interop.rollcall_labels() == {}


def test_the_enrichment_is_a_subprocess_not_an_import(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def record(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        assert kwargs.get("timeout") is not None, "must never block without a deadline"
        assert kwargs.get("shell") is not True, "no shell"
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(interop.shutil, "which", lambda name: "/usr/bin/rollcall")
    monkeypatch.setattr(interop.subprocess, "run", record)
    interop.rollcall_labels()
    assert seen == [["/usr/bin/rollcall", "--json"]]
