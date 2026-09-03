"""Codex adapter -- a write-only peer, and the tests exist mostly to keep it honest.

Codex publishes no hook surface and no live tool-call stream, so its reads are UNAVAILABLE.
The temptation is to return an empty list from a read API and move on; that is the one thing
this must not do, because "read nothing" and "cannot see what was read" lead to opposite
answers about whether a peer is affected by a change.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from sincelast.errors import ProviderUnsupported
from sincelast.identity import path_key
from sincelast.providers import codex
from sincelast.providers.codex import (
    CAPABILITIES,
    CodexSession,
    codex_home,
    codex_sessions,
    observe_reads,
)
from sincelast.providers.hookspec import Capability

REPO = "/home/dev/src/web-api"
OTHER = "/home/dev/src/billing"


def meta_record(
    session_id: str,
    *,
    cwd: str = REPO,
    timestamp: str = "2026-09-03T12:00:00Z",
    nested: bool = True,
    branch: str = "main",
) -> dict[str, Any]:
    body = {
        "id": session_id,
        "timestamp": timestamp,
        "cwd": cwd,
        "cli_version": "0.44.0",
        "model_provider": "openai",
        "originator": "codex_cli_rs",
        "git": {"branch": branch, "commit_hash": "0" * 40},
    }
    return {"type": "session_meta", "payload": body} if nested else {"session_meta": body}


def write_rollout(
    home: Path, name: str, records: list[dict[str, Any]], *, day: str = "2026/09/03"
) -> Path:
    directory = home / "sessions" / day
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"rollout-{name}.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def codex_dir(tmp_path: Path) -> Path:
    home = tmp_path / "codex-home"
    home.mkdir()
    return home


# --------------------------------------------------------------- the honest negative


def test_reads_are_declared_unavailable_not_empty() -> None:
    assert CAPABILITIES.reads is Capability.UNAVAILABLE
    assert CAPABILITIES.writes is Capability.GIT
    assert CAPABILITIES.read_only_peer is True
    with pytest.raises(ProviderUnsupported, match="no hook surface"):
        observe_reads()


def test_a_payload_claiming_to_be_codex_is_refused_not_parsed() -> None:
    """Codex has no hook surface, so a payload naming it is not a Codex hook -- and parsing
    it as Claude's would invent a read surface for a provider that has none."""
    from sincelast.config import Config
    from sincelast.providers import HOOK_PROVIDERS, identity_from_payload, translate_hook

    assert codex.PROVIDER not in HOOK_PROVIDERS
    claiming = {
        "provider": codex.PROVIDER,
        "session_id": "sess-codex-9",
        "cwd": REPO,
        "hook_event_name": "PostToolUse",
        "tool_name": "Read",
        "tool_use_id": "toolu_x",
        "tool_input": {"file_path": f"{REPO}/src/auth.ts"},
    }
    assert identity_from_payload(claiming) is None
    assert translate_hook(Config(), claiming) == []


# --------------------------------------------------------------- session discovery


def test_a_session_is_read_from_its_rollout_meta(codex_dir: Path) -> None:
    path = write_rollout(
        codex_dir, "2026-09-03T12-00-00-sess-codex-1", [meta_record("sess-codex-1")]
    )
    (session,) = codex_sessions(home=codex_dir)
    assert isinstance(session, CodexSession)
    assert session.identity.provider == "codex"
    assert session.identity.session_id == "sess-codex-1"
    assert session.cwd == path_key(REPO)
    assert session.started_at == datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
    assert session.branch == "main"
    assert session.cli_version == "0.44.0"
    assert session.rollout_path == str(path)


def test_the_flat_meta_shape_is_read_too(codex_dir: Path) -> None:
    """The exact nesting was never verified byte-for-byte, so both shapes are accepted --
    guessing one and being wrong yields an adapter that silently finds no sessions."""
    write_rollout(codex_dir, "a", [meta_record("sess-codex-flat", nested=False)])
    (session,) = codex_sessions(home=codex_dir)
    assert session.identity.session_id == "sess-codex-flat"


def test_the_model_comes_from_turn_context(codex_dir: Path) -> None:
    records: list[dict[str, Any]] = [meta_record("sess-codex-2")]
    records.extend({"type": "event_msg", "payload": {"n": i}} for i in range(5))
    records.append({"type": "turn_context", "payload": {"model": "a-model", "cwd": REPO}})
    write_rollout(codex_dir, "b", records)
    (session,) = codex_sessions(home=codex_dir)
    assert session.model == "a-model"


def test_only_the_head_of_a_rollout_is_read(codex_dir: Path) -> None:
    records: list[dict[str, Any]] = [meta_record("sess-codex-3")]
    records.extend({"type": "event_msg", "payload": {"n": i}} for i in range(400))
    records.append({"type": "turn_context", "payload": {"model": "too-late"}})
    write_rollout(codex_dir, "c", records)
    (session,) = codex_sessions(home=codex_dir)
    assert session.model is None, "a transcript can be megabytes; only the head is scanned"


def test_identity_never_borrows_the_start_time_as_a_process_create_time(codex_dir: Path) -> None:
    write_rollout(codex_dir, "d", [meta_record("sess-codex-4")])
    (session,) = codex_sessions(home=codex_dir)
    assert session.identity.pid is None
    assert session.identity.create_time is None, "session start is not process create_time"
    assert session.started_at is not None


def test_sessions_come_back_newest_first(codex_dir: Path) -> None:
    write_rollout(codex_dir, "old", [meta_record("sess-old", timestamp="2026-09-01T08:00:00Z")])
    write_rollout(codex_dir, "new", [meta_record("sess-new", timestamp="2026-09-03T17:30:00Z")])
    ids = [s.identity.session_id for s in codex_sessions(home=codex_dir)]
    assert ids == ["sess-new", "sess-old"]


def test_sessions_can_be_filtered_to_one_tree(codex_dir: Path) -> None:
    write_rollout(codex_dir, "here", [meta_record("sess-here", cwd=REPO)])
    write_rollout(codex_dir, "elsewhere", [meta_record("sess-elsewhere", cwd=OTHER)])
    found = codex_sessions(home=codex_dir, repo_root=REPO)
    assert [s.identity.session_id for s in found] == ["sess-here"]


def test_a_limit_bounds_the_work(codex_dir: Path) -> None:
    for i in range(5):
        write_rollout(codex_dir, f"s{i}", [meta_record(f"sess-{i}")])
    assert len(codex_sessions(home=codex_dir, limit=2)) == 2


# --------------------------------------------------------------- degradation


def test_no_codex_directory_is_not_an_error(tmp_path: Path) -> None:
    assert codex_sessions(home=tmp_path / "absent") == []


def test_unreadable_and_half_written_records_are_skipped(codex_dir: Path) -> None:
    directory = codex_dir / "sessions" / "2026/09/03"
    directory.mkdir(parents=True)
    (directory / "rollout-broken.jsonl").write_text("{not json\n", encoding="utf-8")
    (directory / "rollout-empty.jsonl").write_text("", encoding="utf-8")
    (directory / "rollout-nometa.jsonl").write_text('{"type":"event_msg"}\n', encoding="utf-8")
    (directory / "rollout-partial.jsonl").write_text(
        json.dumps(meta_record("sess-good")) + '\n{"type":"event_msg", "pay', encoding="utf-8"
    )
    assert [s.identity.session_id for s in codex_sessions(home=codex_dir)] == ["sess-good"]


def test_a_meta_record_with_no_id_is_dropped(codex_dir: Path) -> None:
    write_rollout(codex_dir, "anon", [{"type": "session_meta", "payload": {"cwd": REPO}}])
    assert codex_sessions(home=codex_dir) == []


# --------------------------------------------------------------- CODEX_HOME


def test_codex_home_is_honoured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "elsewhere"))
    assert codex_home() == tmp_path / "elsewhere"

    write_rollout(tmp_path / "elsewhere", "x", [meta_record("sess-from-env")])
    assert [s.identity.session_id for s in codex_sessions()] == ["sess-from-env"]


def test_an_explicit_home_beats_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "ignored"))
    write_rollout(tmp_path / "ignored", "x", [meta_record("sess-env")])
    write_rollout(tmp_path / "chosen", "x", [meta_record("sess-arg")])
    assert [s.identity.session_id for s in codex_sessions(home=tmp_path / "chosen")] == ["sess-arg"]


def test_codex_home_defaults_under_the_user_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert codex_home() == tmp_path / ".codex"


def test_a_session_serialises_with_its_capability(codex_dir: Path) -> None:
    write_rollout(codex_dir, "j", [meta_record("sess-json")])
    (session,) = codex_sessions(home=codex_dir)
    body = session.to_json()
    assert body["reads"] == "unavailable"
    assert body["identity"]["provider"] == "codex"
    assert json.dumps(body)
