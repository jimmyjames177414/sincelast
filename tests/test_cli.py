"""The command line.

The contract under test is small and load-bearing: every command runs against the bundled
fixture with no store and no repository; exit codes mean what the documentation says they
mean, so ``sincelast check`` can sit in a pre-commit hook; a missing or broken layer degrades
the answer rather than producing a traceback; and nothing is written to disk without asking.
"""

from __future__ import annotations

import importlib
import inspect
import io
import json
import os
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

import sincelast.cli as cli
from conftest import requires_git
from sincelast.events import Event, EventKind
from sincelast.identity import path_key

# Imported by name, never as ``from sincelast.cli import main``: the package attribute
# ``cli.main`` is the public *function*, and this is the *module* beside it.
main_module = importlib.import_module("sincelast.cli.main")

DEMO_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("check",),
    ("check", "--action", "commit"),
    ("check", "--action", "merge"),
    ("check", "--action", "deploy"),
    ("check", "--action", "migrate"),
    ("check", "--action", "delete"),
    ("diff",),
    ("status",),
    ("doctor",),
    ("install",),
    ("decisions", "list"),
    ("lease", "list"),
    ("events",),
    ("events", "--since", "5"),
    ("export", "--format", "rollcall"),
)


def run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main_module.main(list(argv), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


@pytest.fixture(autouse=True)
def isolated_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Never touch the developer's own event log while testing."""
    home = tmp_path / "state"
    monkeypatch.setenv("SINCELAST_HOME", str(home))
    monkeypatch.delenv("NO_COLOR", raising=False)
    return home


# ------------------------------------------------------------------ every command runs


@pytest.mark.parametrize("argv", DEMO_COMMANDS, ids=lambda a: " ".join(a))
def test_every_command_runs_against_the_demo(argv: Sequence[str]) -> None:
    code, out, err = run("--demo", *argv)
    assert code in (0, 2), err
    assert out.strip()
    assert "Traceback" not in out + err


@pytest.mark.parametrize("argv", DEMO_COMMANDS, ids=lambda a: " ".join(a))
def test_every_read_command_emits_json(argv: Sequence[str]) -> None:
    code, out, err = run("--demo", "--json", *argv)
    assert code in (0, 2), err
    parsed = json.loads(out)
    assert parsed is not None


@pytest.mark.parametrize("argv", DEMO_COMMANDS, ids=lambda a: " ".join(a))
def test_json_output_is_never_coloured(argv: Sequence[str]) -> None:
    _, out, _ = run("--demo", "--json", *argv)
    assert "\033[" not in out


def test_demo_is_accepted_before_or_after_the_subcommand() -> None:
    """argparse subparsers overwrite the parent namespace unless the parent's defaults are
    suppressed; both orders have to work or `sincelast --demo diff` silently runs live."""
    before = run("--demo", "diff")
    after = run("diff", "--demo")
    assert before[1] == after[1]
    assert "DEMO DATA" in before[1]


def test_a_live_command_carries_no_demo_banner() -> None:
    _, out, _ = run("diff")
    assert "DEMO DATA" not in out


def test_no_subcommand_prints_help() -> None:
    code, out, _ = run()
    assert code == 0
    assert "usage: sincelast" in out


# ------------------------------------------------------------------ exit codes


def test_findings_exit_two_so_a_pre_commit_hook_can_use_it() -> None:
    assert run("--demo", "check")[0] == 2
    assert run("--demo", "diff")[0] == 2


def test_a_clean_check_exits_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    from conftest import make_check

    monkeypatch.setattr(main_module.demo_module, "demo_check", make_check)
    assert run("--demo", "check")[0] == 0
    assert run("--demo", "diff")[0] == 0


def test_a_usage_error_exits_one_not_argparses_two() -> None:
    """argparse uses 2 for a usage error; this project reserves 2 for 'needs attention'."""
    assert run("bogus-command")[0] == 1
    assert run("export")[0] == 1
    assert run("check", "--action", "not-an-action")[0] == 1
    assert run("lease")[0] == 0  # bare `lease` lists


def test_help_and_version_exit_zero() -> None:
    for argv in (["--help"], ["--version"], ["check", "--help"]):
        code, _, _ = run(*argv)
        assert code == 0


def test_doctor_exits_two_when_hooks_are_not_proven() -> None:
    """A coherence tool that is silently not running is worse than none."""
    code, out, _ = run("--demo", "doctor")
    assert code == 2
    assert "HOOKS NOT PROVEN" in out


def test_doctor_exits_zero_when_hooks_are_proven(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        main_module.demo_module, "demo_doctor", lambda: (True, ["PostToolUse[Read] fired 12 times"])
    )
    code, out, _ = run("--demo", "doctor")
    assert code == 0
    assert "HOOKS FIRING" in out


# ------------------------------------------------------------------ degradation


def _break_store(monkeypatch: pytest.MonkeyPatch) -> None:
    import sincelast.core as core

    def explode(*args: object, **kwargs: object) -> object:
        raise RuntimeError("unable to open database file")

    monkeypatch.setattr(core, "open_store", explode)


@pytest.mark.parametrize("command", ["check", "diff", "status", "events", "decisions"])
def test_a_broken_store_degrades_rather_than_crashing(
    monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    _break_store(monkeypatch)
    code, out, err = run(command)
    assert code in (0, 2, 3), err
    assert "Traceback" not in out + err
    assert "unable to open database file" in out


def test_a_degraded_check_never_claims_coherent(monkeypatch: pytest.MonkeyPatch) -> None:
    _break_store(monkeypatch)
    _, out, _ = run("check")
    assert "COHERENT" not in out
    assert "UNVERIFIED" in out
    assert "DEGRADED" in out


def test_a_degraded_check_does_not_exit_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """UNVERIFIED is not a pass. A `sincelast check` in a pre-commit hook on a machine where
    the hooks never fired would otherwise succeed silently, which is the specific reason
    someone would put it there, defeated."""
    _break_store(monkeypatch)
    for command in ("check", "diff"):
        code, out, _ = run(command)
        assert code == main_module.EXIT_UNVERIFIED
        assert code != 0
        assert "UNVERIFIED" in out or "DEGRADED" in out


def test_unverified_is_a_distinct_code_from_needs_attention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`2` means "I looked and found something"; `3` means "I could not look". A script has
    to be able to tell them apart."""
    assert main_module.EXIT_UNVERIFIED == 3
    assert main_module.EXIT_ATTENTION == 2
    assert run("--demo", "check")[0] == main_module.EXIT_ATTENTION
    _break_store(monkeypatch)
    assert run("check")[0] == main_module.EXIT_UNVERIFIED


def test_findings_outrank_degradation_in_the_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """Something concrete to act on beats "could not tell"."""
    from conftest import make_check, make_invalidation

    monkeypatch.setattr(
        main_module.demo_module,
        "demo_check",
        lambda: make_check(invalidations=[make_invalidation()], degraded=["half blind"]),
    )
    assert run("--demo", "check")[0] == main_module.EXIT_ATTENTION


def test_a_degraded_check_still_reports_the_suppressed_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _break_store(monkeypatch)
    _, out, _ = run("diff")
    assert "0 peer events suppressed as irrelevant" in out


def test_a_broken_git_layer_degrades(monkeypatch: pytest.MonkeyPatch) -> None:
    import sincelast.gitscan as gitscan

    def explode(*args: object, **kwargs: object) -> object:
        raise RuntimeError("git is not on PATH")

    monkeypatch.setattr(gitscan, "repo_root_for", explode)
    code, out, err = run("status")
    assert code == 0, err
    assert "Traceback" not in out + err
    assert path_key(os.getcwd()) in out


def test_an_unexpected_exception_becomes_a_message_not_a_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def explode(*args: object, **kwargs: object) -> int:
        raise ValueError("something nobody predicted")

    monkeypatch.setitem(main_module.COMMANDS, "status", explode)
    code, out, err = run("status")
    assert code == 1
    assert "Traceback" not in out + err
    assert "something nobody predicted" in err


# ------------------------------------------------------------------ nothing written silently


def test_install_prints_and_never_writes(tmp_path: Path) -> None:
    project = tmp_path / "web-api"
    (project / ".claude").mkdir(parents=True)
    code, out, _ = run("install", "--repo", str(project))
    assert code == 0
    assert "sincelast hook" in out
    assert "PostToolUse" in out
    assert not list((project / ".claude").iterdir()), "install must not create settings"
    assert "changed nothing" in out


def test_install_prints_one_settings_block_and_every_hook_in_it() -> None:
    """Two blocks with different matchers and timeouts leave the reader to guess which to
    paste, and the shorter one did not record who wrote a file."""
    _, out, _ = run("install")
    assert out.count('"hooks": {') == 1
    settings, _ = json.JSONDecoder().raw_decode(out[out.index("{") :])
    _, as_json, _ = run("--json", "install")
    assert json.loads(as_json)["settings"] == settings
    (post,) = settings["hooks"]["PostToolUse"]
    writes = {"Edit", "MultiEdit", "NotebookEdit", "Write"}
    assert set(post["matcher"].split("|")) == {"Read", "Grep", "Glob", *writes}


def test_install_never_registers_a_wildcard_matcher() -> None:
    """A hook configured with matcher '*' produced nothing across hundreds of tool calls in
    a live session while others in the same file fired normally."""
    from sincelast.config import Config
    from sincelast.providers import hook_settings

    settings = hook_settings(Config())["hooks"]
    matchers = [
        entry.get("matcher")
        for entries in settings.values()
        for entry in entries
        if "matcher" in entry
    ]
    assert matchers
    assert "*" not in matchers
    assert all(m and m != "*" for m in matchers)


def test_install_tells_you_to_prove_it_afterwards() -> None:
    _, out, _ = run("install")
    assert "sincelast doctor" in out


def test_reset_refuses_in_demo_mode() -> None:
    code, _, err = run("--demo", "reset")
    assert code == 1
    assert "read-only" in err


def test_reset_says_so_when_there_is_nothing_to_delete(isolated_state: Path) -> None:
    code, out, _ = run("reset", "--yes")
    assert code == 0
    assert "nothing to delete" in out
    assert not isolated_state.exists()


def test_reset_will_not_delete_without_confirmation(
    isolated_state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    isolated_state.mkdir(parents=True)
    (isolated_state / "events.db").write_text("data")
    monkeypatch.setattr(main_module.sys, "stdin", io.StringIO(""))
    code, _, err = run("reset")
    assert code == 1
    assert "--yes" in err
    assert (isolated_state / "events.db").exists()


def test_reset_deletes_when_confirmed(isolated_state: Path) -> None:
    isolated_state.mkdir(parents=True)
    (isolated_state / "events.db").write_text("data")
    code, out, _ = run("reset", "--yes")
    assert code == 0
    assert "deleted" in out
    assert not isolated_state.exists()


@pytest.mark.parametrize("dangerous", ["home", "root"])
def test_reset_refuses_a_directory_that_is_obviously_not_ours(
    monkeypatch: pytest.MonkeyPatch, dangerous: str
) -> None:
    target = Path.home() if dangerous == "home" else Path(Path.home().resolve().anchor)
    monkeypatch.setenv("SINCELAST_HOME", str(target))
    code, _, err = run("reset", "--yes")
    assert code == 1
    assert "refusing to delete" in err


def test_write_commands_refuse_demo_mode() -> None:
    for argv in (
        ["--demo", "decisions", "add", "no", "--scope", "src/**"],
        ["--demo", "lease", "acquire", "db-migration"],
        ["--demo", "lease", "release", "db-migration"],
    ):
        code, _, err = run(*argv)
        assert code == 1
        assert "read-only" in err


def test_a_decision_needs_text_and_a_scope() -> None:
    assert run("decisions", "add", "text", "--scope")[0] == 1
    code, _, err = run("decisions", "add", "some", "text")
    assert code == 1
    assert "--scope" in err


def test_a_write_that_cannot_be_recorded_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Silence is right for a read that degrades and wrong for a write that did not land."""
    _break_store(monkeypatch)
    code, out, err = run("decisions", "add", "no caching", "--scope", "src/auth/**")
    assert code == 1
    assert "error" in err
    assert out.strip() == ""


# ------------------------------------------------------------------ whose coherence


def _log(*events: Any) -> None:
    """Put real events in the real store, so these exercise the shape the store decodes.

    ``isolated_state`` has already pointed ``SINCELAST_HOME`` at a temporary directory.
    """
    from sincelast import core
    from sincelast.config import Config

    store = core.open_store(Config())
    try:
        store.append(list(events))
    finally:
        store.close()


def _observe_event(agent: Any, path: str, *, key: str, repo_root: str | None = None) -> Any:
    from conftest import REPO, make_observation, make_resource

    root = path_key(repo_root or REPO)  # the form the CLI looks up; not REPO on Windows
    # Stamped now: a read from the fixture epoch is history, not a live one.
    observation = make_observation(
        agent=agent, resource=make_resource(path, repo_root=root), at=datetime.now(timezone.utc)
    )
    return Event(
        kind=EventKind.OBSERVE,
        at=observation.at,
        agent_key=agent.key,
        repo_root=root,
        payload=observation.to_json(),
        idempotency_key=key,
    )


def _intent_event(agent: Any, path: str, *, key: str, repo_root: str | None = None) -> Any:
    from conftest import REPO, make_resource, make_write_intent

    root = path_key(repo_root or REPO)  # the form the CLI looks up; not REPO on Windows
    # Stamped now, not at the fixture epoch: an expired intent is correctly ignored, which
    # would make these tests pass for the wrong reason.
    intent = make_write_intent(
        agent, make_resource(path, repo_root=root), at=datetime.now(timezone.utc)
    )
    return Event(
        kind=EventKind.WRITE_INTENT,
        at=intent.at,
        agent_key=agent.key,
        repo_root=root,
        payload=intent.to_json(),
        idempotency_key=key,
    )


def test_an_agent_that_read_something_is_preferred_over_one_that_merely_acted() -> None:
    """A peer with no reads has no dependencies, so answering for it yields a confident
    COHERENT that means only 'this agent never looked at anything'."""
    from conftest import REPO, make_agent

    reader = make_agent("sess-claude-1", label="web-api")
    writer = make_agent("sess-codex-9", provider="codex", label="payments")
    _log(
        _observe_event(reader, "src/auth.ts", key="r1"),
        Event(
            kind=EventKind.NOTE,
            at=datetime.now(timezone.utc),
            agent_key=writer.key,
            repo_root=path_key(REPO),
            payload={"agent": writer.to_json(), "text": "later than the read"},
            idempotency_key="n1",
        ),
    )
    _, out, _ = run("check", "--repo", REPO)
    assert "claude/web-api" in out
    assert "codex/payments" not in out


def test_two_readers_produce_a_degraded_note_naming_the_choice() -> None:
    from conftest import REPO, make_agent

    _log(
        _observe_event(make_agent("sess-claude-1", label="web-api"), "src/auth.ts", key="r1"),
        _observe_event(
            make_agent("sess-codex-9", provider="codex", label="payments"),
            "src/cache.ts",
            key="r2",
        ),
    )
    _, out, _ = run("check", "--repo", REPO)
    assert "2 agents have live reads here" in out
    assert "--agent" in out


def test_agent_can_be_named_explicitly() -> None:
    from conftest import REPO, make_agent

    _log(
        _observe_event(make_agent("sess-claude-1", label="web-api"), "src/auth.ts", key="r1"),
        _observe_event(
            make_agent("sess-codex-9", provider="codex", label="payments"),
            "src/cache.ts",
            key="r2",
        ),
    )
    _, out, _ = run("check", "--repo", REPO, "--agent", "codex:sess-codex-9:-")
    assert "codex/payments" in out


def _fire(root: Path, session: str, event: str, tool: str, use: str, **tool_input: str) -> str:
    """One hook call, the way Claude Code makes it. Returns what the hook printed."""
    from sincelast.cli import hook

    payload = {
        "session_id": session,
        "cwd": str(root),
        "hook_event_name": event,
        "tool_name": tool,
        "tool_use_id": use,
        "tool_input": tool_input,
    }
    out = io.StringIO()
    hook.run(json.dumps(payload), stdout=out, budget_s=30)
    return out.getvalue()


def _edit(root: Path, session: str, path: str, text: str, use: str) -> str:
    """A whole Edit: the hook before it, the write itself, the hook after it."""
    target = str(root / path)
    said = _fire(root, session, "PreToolUse", "Edit", use, file_path=target)
    (root / path).write_text(text)
    _fire(root, session, "PostToolUse", "Edit", use, file_path=target)
    return said


@requires_git
def test_a_peer_with_hooks_is_named_as_the_writer(git_repo: Path) -> None:
    _fire(git_repo, "sess-A", "PostToolUse", "Read", "r1", file_path=str(git_repo / "src/auth.ts"))
    _edit(git_repo, "sess-B", "src/auth.ts", "// B's version\n", "w1")

    code, out, _ = run("--json", "diff", "--repo", str(git_repo), "--agent", "claude:sess-A:-")
    assert code == main_module.EXIT_ATTENTION
    (found,) = json.loads(out)["invalidations"]
    assert found["change"]["by"]["session_id"] == "sess-B"
    assert "claude/sess-B changed it" in found["reason"]

    # Somebody else wrote over it afterwards: B's name must not stay on that.
    (git_repo / "src/auth.ts").write_text("// a script's version\n")
    _, out, _ = run("--json", "diff", "--repo", str(git_repo), "--agent", "claude:sess-A:-")
    (found,) = json.loads(out)["invalidations"]
    assert found["change"]["by"] is None


@requires_git
def test_a_changed_test_of_a_file_that_was_read_is_reported(git_repo: Path) -> None:
    from conftest import _git

    (git_repo / "tests").mkdir()
    (git_repo / "tests/auth.test.ts").write_text("// first\n")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-qm", "tests")
    _fire(git_repo, "sess-A", "PostToolUse", "Read", "r1", file_path=str(git_repo / "src/auth.ts"))
    later = datetime.now(timezone.utc).timestamp() + 5
    (git_repo / "tests/auth.test.ts").write_text("// a peer's version\n")
    os.utime(git_repo / "tests/auth.test.ts", (later, later))

    code, out, _ = run("diff", "--repo", str(git_repo), "--agent", "claude:sess-A:-")
    assert code == main_module.EXIT_ATTENTION
    assert "MEDIUM" in out and "tests/auth.test.ts" in out


@requires_git
def test_a_finished_write_is_no_longer_a_collision(git_repo: Path) -> None:
    """The warning says neither write has landed. Once B's has, it would be untrue."""
    target = str(git_repo / "src/auth.ts")
    _fire(git_repo, "sess-B", "PreToolUse", "Edit", "w1", file_path=target)
    said = _fire(git_repo, "sess-A", "PreToolUse", "Edit", "w2", file_path=target)
    assert "write_collision" in said, "B has only announced its write: a real collision"

    (git_repo / "src/auth.ts").write_text("// B's version\n")
    _fire(git_repo, "sess-B", "PostToolUse", "Edit", "w1", file_path=target)
    said = _fire(git_repo, "sess-A", "PreToolUse", "Edit", "w3", file_path=target)
    assert "write_collision" not in said

    _, out, _ = run("--json", "status", "--repo", str(git_repo))
    assert [i["agent"]["session_id"] for i in json.loads(out)["write_intents"]] == ["sess-A"]

    # B starts again on the same file: that is a new intent, and a collision again.
    _fire(git_repo, "sess-B", "PreToolUse", "Edit", "w4", file_path=target)
    said = _fire(git_repo, "sess-A", "PreToolUse", "Edit", "w5", file_path=target)
    assert "write_collision" in said


@requires_git
def test_an_agents_own_edit_is_not_reported_back_to_it(git_repo: Path) -> None:
    _fire(git_repo, "sess-A", "PostToolUse", "Read", "r1", file_path=str(git_repo / "src/auth.ts"))
    assert _edit(git_repo, "sess-A", "src/auth.ts", "// one\n", "w1") == ""
    assert _edit(git_repo, "sess-A", "src/auth.ts", "// two\n", "w2") == ""
    code, out, _ = run("check", "--repo", str(git_repo))
    assert code == main_module.EXIT_OK, out


@requires_git
@pytest.mark.parametrize("also_uses_read", [False, True])
def test_a_file_read_with_cat_is_never_an_all_clear(git_repo: Path, also_uses_read: bool) -> None:
    """The hooks cannot see what `cat` showed. The file has changed since, `check` cannot know
    it, and so the answer is UNVERIFIED and exit 3, not COHERENT and exit 0."""
    if also_uses_read:
        cache = str(git_repo / "src" / "cache.ts")
        _fire(git_repo, "sess-A", "PostToolUse", "Read", "t1", file_path=cache)
    _fire(git_repo, "sess-A", "PreToolUse", "Bash", "t2", command="cat src/auth.ts")
    (git_repo / "src" / "auth.ts").write_text("// a peer's version\n")

    code, out, _ = run("check", "--repo", str(git_repo))
    assert code == main_module.EXIT_UNVERIFIED
    assert "COHERENT" not in out
    assert "cat" in out


@requires_git
def test_a_check_with_only_tracked_reads_is_still_an_all_clear(git_repo: Path) -> None:
    auth = str(git_repo / "src" / "auth.ts")
    _fire(git_repo, "sess-A", "PostToolUse", "Read", "t1", file_path=auth)
    _fire(git_repo, "sess-A", "PreToolUse", "Bash", "t2", command="npm test 2>&1 | tail -5")
    code, out, _ = run("check", "--repo", str(git_repo))
    assert code == main_module.EXIT_OK, out


def _hours_pass(hours: float) -> None:
    """Make everything in the log that much older."""
    import contextlib
    import sqlite3
    from datetime import timedelta

    from sincelast.config import Config

    with contextlib.closing(sqlite3.connect(Config().state_dir / "events.db")) as db, db:
        rows = db.execute("SELECT seq, at, payload FROM events").fetchall()
        for seq, at, raw in rows:
            older = datetime.fromisoformat(at) - timedelta(hours=hours)
            payload = json.loads(raw)
            if "at" in payload:
                payload["at"] = older.isoformat()
            db.execute(
                "UPDATE events SET at = ?, at_epoch = ?, payload = ? WHERE seq = ?",
                (older.isoformat(), older.timestamp(), json.dumps(payload), seq),
            )


@requires_git
def test_a_look_at_a_file_outside_the_repository_changes_nothing(
    git_repo: Path, tmp_path: Path
) -> None:
    auth = str(git_repo / "src" / "auth.ts")
    _fire(git_repo, "sess-A", "PostToolUse", "Read", "t1", file_path=auth)
    outside = (tmp_path / "test-output.txt").as_posix()
    _fire(git_repo, "sess-A", "PreToolUse", "Bash", "t2", command=f"tail -5 {outside}")
    code, out, _ = run("check", "--repo", str(git_repo))
    assert code == main_module.EXIT_OK, out


@requires_git
def test_whoever_commits_the_next_day_is_not_stopped(git_repo: Path) -> None:
    from conftest import _git

    for who in ("sess-A", "sess-B"):
        auth = str(git_repo / "src" / "auth.ts")
        _fire(git_repo, who, "PostToolUse", "Read", f"r{who}", file_path=auth)
        _fire(git_repo, who, "PreToolUse", "Bash", f"c{who}", command="cat src/cache.ts")
    _hours_pass(20)
    _fire(git_repo, "sess-C", "SessionStart", "", "s1")
    _git(git_repo, "commit", "-q", "--allow-empty", "-m", "the person's first commit")
    (git_repo / "src" / "auth.ts").write_text("// the person's own work\n")

    code, out, _ = run("check", "--repo", str(git_repo))
    assert code == main_module.EXIT_OK, out
    assert "NOTHING TO COMPARE" in out and "COHERENT" not in out
    assert "did nothing in the last 120 minutes" in out
    assert "sincelast doctor" in out, "hooks that stopped firing would look the same"


@requires_git
def test_an_agent_that_only_used_the_shell_and_left_stops_nobody(git_repo: Path) -> None:
    _fire(git_repo, "sess-A", "PreToolUse", "Bash", "c1", command="cat src/auth.ts")
    assert run("check", "--repo", str(git_repo))[0] == main_module.EXIT_UNVERIFIED
    _hours_pass(20)
    assert run("check", "--repo", str(git_repo))[0] == main_module.EXIT_OK
    unknown = run("check", "--repo", str(git_repo), "--agent", "claude:mistyped:-")
    assert unknown[0] == main_module.EXIT_UNVERIFIED


@requires_git
def test_old_reads_of_an_agent_at_work_are_a_doubt_only_when_the_files_changed(
    git_repo: Path,
) -> None:
    auth = str(git_repo / "src" / "auth.ts")
    _fire(git_repo, "sess-A", "PostToolUse", "Read", "r1", file_path=auth)
    _hours_pass(3)
    _fire(git_repo, "sess-A", "PreToolUse", "Bash", "c1", command="git commit -m x")
    assert run("check", "--repo", str(git_repo))[0] == main_module.EXIT_OK

    (git_repo / "src" / "auth.ts").write_text("// a peer's version\n")
    code, out, _ = run("check", "--repo", str(git_repo))
    assert code == main_module.EXIT_UNVERIFIED
    assert "src/auth.ts" in out


@requires_git
def test_an_agent_that_only_used_the_shell_is_not_hidden_by_one_that_left(git_repo: Path) -> None:
    auth = str(git_repo / "src" / "auth.ts")
    _fire(git_repo, "sess-A", "PostToolUse", "Read", "r1", file_path=auth)
    _hours_pass(20)
    _fire(git_repo, "sess-B", "PreToolUse", "Bash", "c1", command="cat src/auth.ts")
    code, out, _ = run("check", "--repo", str(git_repo))
    assert code == main_module.EXIT_UNVERIFIED
    assert "claude/sess-B" in out


@requires_git
def test_the_base_commit_stays_known_however_long_the_agent_works_on_it(git_repo: Path) -> None:
    from conftest import _git

    def base_moved() -> bool:
        return "the repository base moved" in " ".join(run("diff", "-C", str(git_repo))[1].split())

    def read(use: str) -> None:
        target = str(git_repo / "src" / "auth.ts")
        _fire(git_repo, "sess-A", "PostToolUse", "Read", use, file_path=target)

    read("r1")
    _hours_pass(3)
    read("r2")
    code, out, _ = run("check", "--repo", str(git_repo))
    assert code == main_module.EXIT_OK, out

    _git(git_repo, "commit", "-q", "--allow-empty", "-m", "a peer's commit")
    assert base_moved()
    read("r3")
    assert not base_moved()
    _git(git_repo, "reset", "-q", "--hard", "HEAD~1")
    assert base_moved()
    read("r4")
    assert not base_moved(), "the agent has read since it moved back"


def test_events_of_a_folder_without_git_are_found_under_another_spelling(tmp_path: Path) -> None:
    """Events are filed under the canonical path. A symlink is another name for the same folder,
    as upper and lower case are on Windows."""
    folder, link = tmp_path / "plain", tmp_path / "link"
    folder.mkdir()
    try:
        link.symlink_to(folder, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks need a privilege on Windows")
    (folder / "a.py").write_text("one\n")
    _fire(folder, "sess-A", "PostToolUse", "Read", "t1", file_path=str(folder / "a.py"))
    code, out, _ = run("status", "--repo", str(link))
    assert code == 0
    assert "sess-A" in out


def test_a_recorded_decision_reads_back_through_the_store() -> None:
    """The payload has to be the shape ``core`` decodes, or it is written and never read."""
    state = pytest.importorskip("sincelast.core.state")
    assert run("decisions", "add", "no caching", "--scope", "src/auth/**")[0] == 0
    code, out, _ = run("--json", "decisions", "list")
    assert code == 0
    recorded = json.loads(out)
    assert len(recorded) == 1
    decision = state.decode_decision(recorded[0]["payload"])
    assert decision is not None
    assert decision.text == "no caching"
    assert decision.scope == ("src/auth/**",)
    assert decision.author.provider == "cli"


def test_a_recorded_lease_reads_back_through_the_store() -> None:
    state = pytest.importorskip("sincelast.core.state")
    assert run("lease", "acquire", "db-migration", "--ttl", "60")[0] == 0
    code, out, _ = run("--json", "lease", "list")
    assert code == 0
    rows = json.loads(out)
    assert rows[0]["resource"] == "db-migration"
    assert rows[0]["token"] == 1

    _, raw, _ = run("--json", "events")
    payloads = [e["payload"] for e in json.loads(raw) if e["kind"] == "lease_acquire"]
    lease = state.decode_lease(payloads[0])
    assert lease is not None
    assert lease.token == 1
    assert lease.ttl_s == 60.0


def test_a_second_acquire_by_the_same_holder_takes_the_next_token() -> None:
    """Re-acquiring your own lease renews it; the token still advances so a holder that
    resumed after expiry can be fenced off."""
    assert run("lease", "acquire", "db-migration")[0] == 0
    assert run("lease", "acquire", "db-migration")[0] == 0
    _, out, _ = run("--json", "lease", "list")
    assert json.loads(out)[0]["token"] == 2


def test_a_second_agent_contending_for_a_held_lease_is_told_so() -> None:
    """Reporting success here would hand two agents the same exclusive claim, and the
    fencing token could never adjudicate between them."""
    assert run("lease", "acquire", "db-migration", "--agent", "claude:sess-A:-")[0] == 0
    code, out, _ = run("lease", "acquire", "db-migration", "--agent", "claude:sess-B:-")
    assert code == main_module.EXIT_ATTENTION
    assert "CONTENDED" in out
    assert "claude/sess-A" in out

    _, listed, _ = run("--json", "lease", "list")
    rows = json.loads(listed)
    assert len(rows) == 1, "the contender must not have taken the lease as well"
    assert rows[0]["token"] == 1


def test_the_holder_may_reacquire_its_own_lease() -> None:
    assert run("lease", "acquire", "db-migration", "--agent", "claude:sess-A:-")[0] == 0
    assert run("lease", "acquire", "db-migration", "--agent", "claude:sess-A:-")[0] == 0


def test_you_cannot_release_someone_elses_lease() -> None:
    assert run("lease", "acquire", "db-migration", "--agent", "claude:sess-A:-")[0] == 0
    code, _, err = run("lease", "release", "db-migration", "--agent", "claude:sess-B:-")
    assert code == main_module.EXIT_USAGE
    assert "held by claude/sess-A" in err
    assert len(json.loads(run("--json", "lease", "list")[1])) == 1


def test_a_free_lease_is_acquired_without_complaint() -> None:
    assert run("lease", "acquire", "db-migration", "--agent", "claude:sess-A:-")[0] == 0
    assert run("lease", "acquire", "deploy:prod", "--agent", "claude:sess-B:-")[0] == 0
    assert len(json.loads(run("--json", "lease", "list")[1])) == 2


def test_releasing_a_lease_removes_it_from_the_list() -> None:
    assert run("lease", "acquire", "db-migration")[0] == 0
    assert run("lease", "release", "db-migration")[0] == 0
    _, out, _ = run("--json", "lease", "list")
    assert json.loads(out) == []


# ------------------------------------------------------------------ output shape


@requires_git
def test_a_task_can_be_checked_against_the_decision_ledger(git_repo: Path) -> None:
    """`check --task` is the CLI route to scenario 4. Without a proposal the ledger records
    faithfully and nothing ever consults it -- hooks report tool calls, git reports content,
    and neither is a proposal."""
    from conftest import make_agent

    root = path_key(str(git_repo))
    agent = make_agent("sess-D", label="web-api")
    _log(
        _observe_event(agent, "src/auth.ts", key="r1", repo_root=root),
        _intent_event(agent, "src/auth.ts", key="i1", repo_root=root),
    )
    assert (
        run("decisions", "add", "Do not cache refresh tokens.", "--scope", "src/**", "-C", root)[0]
        == 0
    )

    code, out, err = run(
        "check",
        "--repo",
        root,
        "--agent",
        "claude:sess-D:-",
        "--task",
        "Please cache refresh tokens in the auth layer",
    )
    assert code == main_module.EXIT_ATTENTION, err + out
    assert "decision_conflict" in out


@requires_git
def test_a_task_within_the_rules_raises_no_decision_conflict(git_repo: Path) -> None:
    from conftest import make_agent

    root = path_key(str(git_repo))
    agent = make_agent("sess-D", label="web-api")
    _log(
        _observe_event(agent, "src/auth.ts", key="r1", repo_root=root),
        _intent_event(agent, "src/auth.ts", key="i1", repo_root=root),
    )
    assert (
        run("decisions", "add", "Do not cache refresh tokens.", "--scope", "src/**", "-C", root)[0]
        == 0
    )
    _, out, _ = run(
        "check", "--repo", root, "--agent", "claude:sess-D:-", "--task", "rename a local variable"
    )
    assert "decision_conflict" not in out


@requires_git
def test_a_ledger_with_nothing_to_scope_against_is_reported(git_repo: Path) -> None:
    """A proposal with no live write intent has no resource to test decisions against.
    Skipping quietly is the same silence the degraded field exists to break."""
    from conftest import make_agent

    root = path_key(str(git_repo))
    _log(
        _observe_event(
            make_agent("sess-D", label="web-api"), "src/auth.ts", key="r1", repo_root=root
        )
    )
    assert (
        run("decisions", "add", "Do not cache refresh tokens.", "--scope", "src/**", "-C", root)[0]
        == 0
    )
    _, out, _ = run(
        "check", "--repo", root, "--agent", "claude:sess-D:-", "--task", "cache refresh tokens"
    )
    assert "no live write intent" in out


@requires_git
def test_an_unchecked_ledger_is_reported_rather_than_ignored(git_repo: Path) -> None:
    """Silently not consulting active decisions is the same shape as reporting COHERENT
    without looking."""
    from conftest import make_agent

    root = path_key(str(git_repo))
    _log(
        _observe_event(
            make_agent("sess-D", label="web-api"), "src/auth.ts", key="r1", repo_root=root
        )
    )
    assert run("decisions", "add", "No caching.", "--scope", "src/**", "-C", root)[0] == 0

    _, out, _ = run("check", "--repo", root, "--agent", "claude:sess-D:-")
    assert "1 active decision(s) were not checked" in out
    assert "--task" in out


def test_export_emits_a_json_array_of_activity_events() -> None:
    _, out, _ = run("--demo", "export", "--format", "rollcall")
    rows = json.loads(out)
    assert isinstance(rows, list)
    assert rows
    for row in rows:
        assert set(row) == {"at", "kind", "subject", "detail", "source"}


def test_check_json_is_the_models_own_serialisation() -> None:
    _, out, _ = run("--demo", "--json", "check")
    payload = json.loads(out)
    assert payload["coherent"] is False
    assert payload["worst"] == "HIGH"
    assert payload["suppressed"] == 28
    assert len(payload["degraded"]) == 1
    assert payload["action"] == "edit"


def test_the_action_reaches_the_rendered_check() -> None:
    _, out, _ = run("--demo", "check", "--action", "migrate")
    assert "migrate" in out
    _, payload, _ = run("--demo", "--json", "check", "--action", "migrate")
    assert json.loads(payload)["action"] == "migrate"


def test_status_reports_agents_dependencies_and_intents() -> None:
    _, out, _ = run("--demo", "status")
    assert "AGENTS" in out
    assert "DEPENDENCIES" in out
    assert "WRITE INTENTS" in out
    assert "claude/web-api" in out
    assert "claude/payments" in out
    assert "src/auth.ts" in out


def test_a_long_display_name_never_runs_into_the_next_column() -> None:
    """A subagent carries its type in its display name -- ``claude/sess-A[general-purpose]``
    -- which is longer than the column, and plain ljust glued it to the next value."""
    assert main_module._column("claude/sess-A[general-purpose]", 20) == (
        "claude/sess-A[general-purpose] "
    )
    assert main_module._column("short", 20) == "short".ljust(20)
    for width in (20, 24, 28, 34):
        padded = main_module._column("x" * (width + 5), width)
        assert padded.endswith(" "), "an over-long value must still be separated"
        assert len(padded) == width + 6


def test_status_json_carries_the_typed_objects() -> None:
    _, out, _ = run("--demo", "--json", "status")
    payload = json.loads(out)
    assert payload["demo"] is True
    assert len(payload["agents"]) == 2
    assert payload["dependencies"][0]["resource"]["path"] == "src/auth.ts"
    assert payload["write_intents"][0]["ttl_s"] == 900.0


def test_events_since_filters_by_seq() -> None:
    _, everything, _ = run("--demo", "--json", "events")
    _, tail, _ = run("--demo", "--json", "events", "--since", "10")
    assert len(json.loads(tail)) < len(json.loads(everything))
    assert all(e["seq"] > 10 for e in json.loads(tail))


def test_limit_shows_the_worst_and_counts_the_rest() -> None:
    _, out, _ = run("--demo", "diff", "--limit", "1")
    assert "... and 2 more invalidations" in out


def test_no_colour_when_not_a_tty() -> None:
    _, out, _ = run("--demo", "diff")
    assert "\033[" not in out


def test_no_color_flag_and_env_are_both_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    args = main_module.build_parser().parse_args(["--no-color", "diff"])

    class Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    assert main_module._use_color(args, Tty()) is False
    plain = main_module.build_parser().parse_args(["diff"])
    assert main_module._use_color(plain, Tty()) is True
    monkeypatch.setenv("NO_COLOR", "1")
    assert main_module._use_color(plain, Tty()) is False


def test_output_survives_a_console_that_cannot_encode_it() -> None:
    """Windows consoles still default to cp1252 in places; a warning that raises instead of
    printing is a warning that never arrives."""

    class Ascii(io.StringIO):
        encoding = "ascii"

        def write(self, text: str) -> int:
            text.encode("ascii")  # raises if anything non-ASCII slipped through
            return super().write(text)

    out = Ascii()
    code = main_module.main(["--demo", "diff"], stdout=out, stderr=io.StringIO())
    assert code == 2
    assert "WHAT CHANGED SINCE YOU LAST ACTED" in out.getvalue()


# ------------------------------------------------------------------ the hook subcommand


def test_hook_subcommand_reads_stdin_and_exits_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    from conftest import CLAUDE_READ_PAYLOAD

    monkeypatch.setattr(main_module.sys, "stdin", io.StringIO(json.dumps(CLAUDE_READ_PAYLOAD)))
    from sincelast.cli import hook

    monkeypatch.setattr(hook.sys, "stdin", io.StringIO(json.dumps(CLAUDE_READ_PAYLOAD)))
    assert run("hook")[0] == 0


def test_hook_subcommand_exits_zero_on_garbage(monkeypatch: pytest.MonkeyPatch) -> None:
    from sincelast.cli import hook

    monkeypatch.setattr(hook.sys, "stdin", io.StringIO("}{"))
    assert run("hook")[0] == 0


# ------------------------------------------------------------------ the declared contract


def test_the_public_signatures_are_the_ones_the_contract_declares() -> None:
    """These four are the layer's whole public surface and other layers may call them."""
    assert str(inspect.signature(cli.main)) == "(argv: 'Sequence[str] | None' = None) -> 'int'"
    for name in ("render_check", "render_diff"):
        assert (
            str(inspect.signature(getattr(cli, name)))
            == "(check: 'object', *, color: 'bool' = True) -> 'str'"
        )
    assert (
        str(inspect.signature(cli.export_rollcall_events))
        == "(events: 'Sequence[object]') -> 'list[dict[str, object]]'"
    )
    assert sorted(cli.__all__) == [
        "export_rollcall_events",
        "main",
        "render_check",
        "render_diff",
    ]


def test_the_public_functions_delegate_to_the_real_ones() -> None:
    from sincelast.cli import demo as demo_mod

    check = demo_mod.demo_check()
    assert cli.render_check(check, color=False).startswith("NEEDS ATTENTION")
    assert cli.render_diff(check, color=False).startswith("WHAT CHANGED SINCE YOU LAST ACTED")
    rows = cli.export_rollcall_events(demo_mod.demo_events())
    assert rows and set(rows[0]) == {"at", "kind", "subject", "detail", "source"}


def test_the_public_main_survives_the_submodule_of_the_same_name() -> None:
    """``cli/main.py`` and the package attribute ``cli.main`` collide: importing the
    submodule binds it onto the package, so a lazily-imported delegate would replace the
    public function with a module on the first call and raise on the second."""
    importlib.import_module("sincelast.cli.main")
    assert callable(cli.main)
    assert cli.main(["--version"]) == 0
    assert cli.main(["--version"]) == 0
    assert callable(cli.main)


def test_the_console_script_entry_point_resolves() -> None:
    text = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text(encoding="utf-8")
    assert 'sincelast = "sincelast.cli:main"' in text
    assert callable(cli.main)
    assert isinstance(cli.main(["--version"]), int)


def test_importing_the_cli_does_not_import_the_other_layers() -> None:
    import subprocess
    import sys

    probe = (
        "import sys, sincelast.cli;"
        "print([m for m in ('sincelast.core','sincelast.gitscan',"
        "'sincelast.relevance','sincelast.providers') if m in sys.modules])"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]"


def test_help_lists_every_command(capsys: pytest.CaptureFixture[str]) -> None:
    # argparse's own --help action writes to sys.stdout, not to the stream `run` passes in.
    assert run("--help")[0] == 0
    printed = capsys.readouterr().out
    for command in main_module.COMMANDS:
        assert command in printed


def test_no_command_handler_is_missing_from_the_parser() -> None:
    parser = main_module.build_parser()
    actions: list[Any] = [a for a in parser._subparsers._group_actions if hasattr(a, "choices")]
    declared = set(actions[0].choices)
    assert declared == set(main_module.COMMANDS)
