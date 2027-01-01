"""Install plan and hook verification.

`verify_hooks` exists because hook failure is silent in at least four ways, and every one of
them leaves a settings file that reads correctly. So the tests here are mostly about the
middle state -- *registered and not firing* -- which is the state a config-reading check
calls healthy and the state in which a coherence tool is quietly protecting nobody.
"""

from __future__ import annotations

import dataclasses
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from sincelast.config import Config
from sincelast.providers import hook_settings, install_plan, verify_hooks
from sincelast.providers.install import (
    evidence_path,
    read_evidence,
    record_hook_fired,
    settings_files,
    summarise_events,
)

HOOK = {"type": "command", "command": "sincelast hook", "timeout": 2}
HOUR_AGO = time.time() - 3600
TOOL_HOOKS = {
    event: entries
    for event, entries in hook_settings(Config())["hooks"].items()
    if event in ("PreToolUse", "PostToolUse")
}


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project directory, with the user's real settings kept firmly out of the way."""
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    directory = tmp_path / "web-api"
    directory.mkdir()
    return directory


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return dataclasses.replace(Config(), state_dir=tmp_path / "state")


def write_settings(path: Path, hooks: dict[str, Any], *, mtime: float | None = HOUR_AGO) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"hooks": hooks}, indent=2), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def installed(project: Path, **kwargs: Any) -> Path:
    return write_settings(
        project / ".claude" / "settings.json",
        {"SessionStart": [{"hooks": [HOOK]}], **TOOL_HOOKS},
        **kwargs,
    )


# --------------------------------------------------------------- the plan


def test_the_plan_writes_nothing(config: Config, project: Path) -> None:
    before = sorted(p.name for p in project.rglob("*"))
    install_plan(config, str(project))
    assert sorted(p.name for p in project.rglob("*")) == before
    assert not (project / ".claude").exists()
    assert not Path(config.state_dir).exists()


def test_the_plan_says_so_out_loud(config: Config, project: Path) -> None:
    text = "\n".join(install_plan(config, str(project)))
    assert "NOTHING BELOW IS WRITTEN FOR YOU" in text


def test_the_plan_states_the_trust_requirement(config: Config, project: Path) -> None:
    text = "\n".join(install_plan(config, str(project)))
    assert "trust" in text.lower()
    assert "claude -p" in text or "`claude -p`" in text
    assert "untrusted directory" in text.lower()


def test_the_plan_names_the_settings_file_and_how_to_prove_it(
    config: Config, project: Path
) -> None:
    text = "\n".join(install_plan(config, str(project)))
    assert str(project / ".claude" / "settings.json") in text
    assert "sincelast doctor" in text


def test_the_plan_lists_every_silent_failure_mode(config: Config, project: Path) -> None:
    text = "\n".join(install_plan(config, str(project))).lower()
    for phrase in ("untrusted directory", "fails validation", 'matcher "*"', "no-ops"):
        assert phrase in text


def test_the_plan_never_emits_a_wildcard_matcher(config: Config, project: Path) -> None:
    lines = install_plan(config, str(project))
    for line in lines:
        assert '"matcher": "*"' not in line
        assert "'matcher': '*'" not in line

    for entries in hook_settings(config)["hooks"].values():
        for entry in entries:
            matcher = entry.get("matcher")
            assert matcher is None or ("*" not in matcher and matcher.split("|"))


def test_the_plan_mentions_where_the_local_log_lives(config: Config, project: Path) -> None:
    text = "\n".join(install_plan(config, str(project)))
    assert str(Path(config.state_dir)) in text
    assert "sent anywhere" in text


# --------------------------------------------------------------- not installed


def test_not_installed_is_reported_as_such(config: Config, project: Path) -> None:
    ok, notes = verify_hooks(config, str(project))
    assert ok is False
    assert any("NOT INSTALLED" in note for note in notes)
    assert any(str(settings_files(str(project))[0]) in note for note in notes)


def test_a_foreign_hook_is_not_mistaken_for_ours(config: Config, project: Path) -> None:
    write_settings(
        project / ".claude" / "settings.json",
        {
            "PostToolUse": [
                {"matcher": "Read", "hooks": [{"type": "command", "command": "prettier"}]}
            ]
        },
    )
    ok, notes = verify_hooks(config, str(project))
    assert ok is False
    assert any("NOT INSTALLED" in note for note in notes)


# --------------------------------------------------------------- installed, not firing


def test_installed_but_never_observed_is_a_failure(config: Config, project: Path) -> None:
    installed(project)
    ok, notes = verify_hooks(config, str(project))
    text = "\n".join(notes)
    assert ok is False
    assert "INSTALLED:" in text
    assert "NOT FIRING" in text
    assert "Registration is not evidence" in text
    assert "trusted interactively" in text


def test_configuration_changed_after_the_last_event_is_unproven(
    config: Config, project: Path
) -> None:
    installed(project, mtime=time.time())
    record_hook_fired(
        config, str(project), "PostToolUse", at=datetime.now(timezone.utc) - timedelta(hours=2)
    )
    ok, notes = verify_hooks(config, str(project))
    assert ok is False
    assert any("UNPROVEN" in note for note in notes)


def test_a_tool_event_that_alone_never_fires_is_the_wildcard_failure_shape(
    config: Config, project: Path
) -> None:
    installed(project)
    record_hook_fired(config, str(project), "SessionStart")
    ok, notes = verify_hooks(config, str(project))
    text = "\n".join(notes)
    assert ok is False
    assert "NOT FIRING (partial)" in text
    assert "PostToolUse" in text


def test_evidence_without_a_registration_is_a_regression(config: Config, project: Path) -> None:
    record_hook_fired(config, str(project), "PostToolUse")
    ok, notes = verify_hooks(config, str(project))
    assert ok is False
    assert any("REGRESSED" in note for note in notes)


# --------------------------------------------------------------- installed by an older version


def test_hooks_of_an_older_version_are_not_called_well(config: Config, project: Path) -> None:
    """They fire and they capture reads, and they never say who finished which write."""
    write_settings(
        project / ".claude" / "settings.json",
        {
            **TOOL_HOOKS,
            "PostToolUse": [{"matcher": "Read|Grep|Glob|NotebookRead", "hooks": [HOOK]}],
        },
    )
    record_hook_fired(config, str(project), "PreToolUse")
    record_hook_fired(config, str(project), "PostToolUse", produced={"observe": 4})
    ok, notes = verify_hooks(config, str(project))
    text = "\n".join(notes)
    assert ok is False
    assert "OUT OF DATE" in text
    assert "PostToolUse for Edit, MultiEdit, NotebookEdit, Write" in text
    assert "sincelast install" in text


def test_the_tools_may_be_spread_over_several_entries_and_files(
    config: Config, project: Path
) -> None:
    (post,) = TOOL_HOOKS["PostToolUse"]
    write_settings(
        project / ".claude" / "settings.json",
        {**TOOL_HOOKS, "PostToolUse": [{"matcher": "Read|Grep|Glob", "hooks": [HOOK]}]},
    )
    write_settings(
        Path.home() / ".claude" / "settings.json",
        {"PostToolUse": [{"matcher": "(Multi|Notebook)?Edit|Write", "hooks": post["hooks"]}]},
    )
    record_hook_fired(config, str(project), "PreToolUse")
    record_hook_fired(config, str(project), "PostToolUse", produced={"observe": 4})
    ok, notes = verify_hooks(config, str(project))
    assert ok is True, notes


# --------------------------------------------------------------- firing


def test_an_observed_event_is_the_only_thing_that_proves_it(config: Config, project: Path) -> None:
    installed(project)
    record_hook_fired(config, str(project), "PreToolUse")
    record_hook_fired(config, str(project), "SessionStart")
    record_hook_fired(config, str(project), "PostToolUse")
    ok, notes = verify_hooks(config, str(project))
    text = "\n".join(notes)
    assert ok is True
    assert "FIRING: 3 event(s)" in text
    assert "PostToolUse=1" in text


def test_a_user_scope_registration_counts(config: Config, project: Path) -> None:
    write_settings(
        Path.home() / ".claude" / "settings.json",
        TOOL_HOOKS,
    )
    record_hook_fired(config, str(project), "PreToolUse")
    record_hook_fired(config, str(project), "PostToolUse")
    ok, notes = verify_hooks(config, str(project))
    assert ok is True, notes


# --------------------------------------------------------------- settings problems


def test_a_settings_file_that_cannot_be_parsed_is_called_out(config: Config, project: Path) -> None:
    path = project / ".claude" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"hooks": {"PostToolUse": [},}', encoding="utf-8")
    ok, notes = verify_hooks(config, str(project))
    text = "\n".join(notes)
    assert ok is False
    assert "not valid JSON" in text
    assert "silently disabled" in text


def test_a_wildcard_matcher_in_the_users_settings_is_called_out(
    config: Config, project: Path
) -> None:
    write_settings(
        project / ".claude" / "settings.json",
        {**TOOL_HOOKS, "PostToolUse": [{"matcher": "*", "hooks": [HOOK]}]},
    )
    record_hook_fired(config, str(project), "PreToolUse")
    record_hook_fired(config, str(project), "PostToolUse")
    ok, notes = verify_hooks(config, str(project))
    text = "\n".join(notes)
    assert ok is True, "it is firing -- but the wildcard is still reported"
    assert 'matcher "*"' in text
    assert "explicit alternation" in text


# --------------------------------------------------------------- evidence file


def test_evidence_accumulates_and_stays_readable(config: Config, project: Path) -> None:
    for _ in range(3):
        record_hook_fired(config, str(project), "PostToolUse")
    record_hook_fired(config, str(project), "Stop")
    evidence = read_evidence(config, str(project))
    assert evidence is not None
    assert evidence["count"] == 4
    assert evidence["events"] == {"PostToolUse": 3, "Stop": 1}
    assert evidence["first_seen"] <= evidence["last_seen"]
    assert not list(evidence_path(config, str(project)).parent.glob(".evidence-*"))


def test_evidence_waits_for_another_process_that_has_it_open(
    config: Config, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows refuses to replace a file that somebody is reading."""
    real, refused = os.replace, [PermissionError(5, "Access is denied")] * 2

    def replace(source: Any, target: Any) -> None:
        if refused:
            raise refused.pop()
        real(source, target)

    monkeypatch.setattr(os, "replace", replace)
    record_hook_fired(config, str(project), "PostToolUse")
    evidence = read_evidence(config, str(project))
    assert evidence is not None and evidence["count"] == 1


def test_evidence_is_keyed_per_project(config: Config, project: Path, tmp_path: Path) -> None:
    other = tmp_path / "billing"
    other.mkdir()
    assert evidence_path(config, str(project)) != evidence_path(config, str(other))
    record_hook_fired(config, str(project), "PostToolUse")
    assert read_evidence(config, str(other)) is None


def test_missing_or_corrupt_evidence_degrades_quietly(config: Config, project: Path) -> None:
    assert read_evidence(config, str(project)) is None
    path = evidence_path(config, str(project))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert read_evidence(config, str(project)) is None


# --------------------------------------------------------------- read capture


def test_summarise_counts_incomplete_observations_separately() -> None:
    from conftest import make_event
    from sincelast.events import EventKind

    events = [
        make_event(EventKind.OBSERVE, idempotency_key="a"),
        make_event(EventKind.OBSERVE, idempotency_key="b", payload={"incomplete": "no revision"}),
        make_event(EventKind.WRITE_INTENT, idempotency_key="c"),
    ]
    assert summarise_events(events) == {"observe": 2, "observe_incomplete": 1, "write_intent": 1}
    assert summarise_events([]) == {}


def test_hooks_firing_while_no_read_is_captured_is_a_failure(config: Config, project: Path) -> None:
    """The fifth silent failure. Every other check passes in this state, and the coherence
    check reports COHERENT because it has no dependencies to test."""
    installed(project)
    record_hook_fired(config, str(project), "PreToolUse")
    record_hook_fired(config, str(project), "SessionStart", produced={"session_start": 1})
    record_hook_fired(config, str(project), "PostToolUse", produced={})
    ok, notes = verify_hooks(config, str(project))
    text = "\n".join(notes)
    assert ok is False
    assert "NOT CAPTURING READS" in text
    assert "COHERENT" in text, "the note must say what the user would otherwise be shown"


def test_reads_that_all_arrive_without_a_revision_are_a_failure(
    config: Config, project: Path
) -> None:
    installed(project)
    record_hook_fired(config, str(project), "PreToolUse")
    record_hook_fired(config, str(project), "SessionStart", produced={"session_start": 1})
    record_hook_fired(
        config, str(project), "PostToolUse", produced={"observe": 3, "observe_incomplete": 3}
    )
    ok, notes = verify_hooks(config, str(project))
    text = "\n".join(notes)
    assert ok is False
    assert "NOT CAPTURING READS" in text
    assert "enrich_payload" in text


def test_some_reads_without_a_revision_pass_with_a_warning(config: Config, project: Path) -> None:
    installed(project)
    record_hook_fired(config, str(project), "PreToolUse")
    record_hook_fired(config, str(project), "SessionStart", produced={"session_start": 1})
    record_hook_fired(
        config, str(project), "PostToolUse", produced={"observe": 10, "observe_incomplete": 2}
    )
    ok, notes = verify_hooks(config, str(project))
    text = "\n".join(notes)
    assert ok is True
    assert "CAPTURING READS: 10" in text
    assert "2 of them carried no revision" in text


def test_captured_reads_report_cleanly(config: Config, project: Path) -> None:
    installed(project)
    record_hook_fired(config, str(project), "PreToolUse")
    record_hook_fired(config, str(project), "SessionStart", produced={"session_start": 1})
    record_hook_fired(config, str(project), "PostToolUse", produced={"observe": 4})
    ok, notes = verify_hooks(config, str(project))
    assert ok is True
    assert "CAPTURING READS: 4 observation(s) recorded" in "\n".join(notes)


def test_an_entry_point_that_reports_nothing_says_so_rather_than_passing_silently(
    config: Config, project: Path
) -> None:
    """The current state of cli/hook.py. Reporting UNVERIFIED keeps doctor honest without
    failing a setup that may be working fine."""
    installed(project)
    record_hook_fired(config, str(project), "PreToolUse")
    record_hook_fired(config, str(project), "SessionStart")
    record_hook_fired(config, str(project), "PostToolUse")
    ok, notes = verify_hooks(config, str(project))
    text = "\n".join(notes)
    assert ok is True
    assert "UNVERIFIED (reads)" in text
    assert "summarise_events" in text
