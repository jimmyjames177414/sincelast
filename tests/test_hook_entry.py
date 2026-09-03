"""The hook entry point.

This code runs inside a live agent's critical path, so the tests that matter most are the
ones about what it must *never* do: block, hang, deny, or emit output that looks like a
decision and silently is not.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import time
from typing import Any

import pytest

from conftest import (
    CLAUDE_EDIT_PAYLOAD,
    CLAUDE_READ_PAYLOAD,
    make_check,
    make_conflict,
    make_invalidation,
)
from sincelast.config import Config
from sincelast.model import ActionKind, Relevance


@pytest.fixture
def quiet_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop capture from touching a real store; these tests are about the emission."""
    from sincelast.cli import hook

    monkeypatch.setattr(hook, "_record", lambda config, payload: None)


def _run(payload: object, stdout: io.StringIO, **kwargs: Any) -> int:
    from sincelast.cli import hook

    text = payload if isinstance(payload, str) else json.dumps(payload)
    return hook.run(text, stdout=stdout, **kwargs)


# ------------------------------------------------------------------ the emission


def test_emits_the_documented_wrapper(monkeypatch: pytest.MonkeyPatch, quiet_store: None) -> None:
    """A bare {"permissionDecision": ...} with no hookSpecificOutput wrapper silently
    no-ops (anthropics/claude-code#76727), which makes a malformed emission
    indistinguishable from no protection at all."""
    from sincelast.cli import hook

    monkeypatch.setattr(
        hook, "compute_check", lambda *a, **k: make_check(invalidations=[make_invalidation()])
    )
    out = io.StringIO()
    assert _run(CLAUDE_EDIT_PAYLOAD, out) == 0

    emitted = json.loads(out.getvalue())
    assert set(emitted) == {"hookSpecificOutput"}
    inner = emitted["hookSpecificOutput"]
    assert inner["hookEventName"] == "PreToolUse"
    assert inner["permissionDecision"] == "allow"
    assert isinstance(inner["additionalContext"], str)


def test_defaults_to_allow_even_at_critical(
    monkeypatch: pytest.MonkeyPatch, quiet_store: None
) -> None:
    """This is an observer, not a gate. Denying on evidence this indirect is the fastest
    way to get the tool uninstalled."""
    from sincelast.cli import hook

    monkeypatch.setattr(
        hook,
        "compute_check",
        lambda *a, **k: make_check(
            invalidations=[make_invalidation(relevance=Relevance.CRITICAL)],
            conflicts=[make_conflict(relevance=Relevance.CRITICAL)],
        ),
    )
    out = io.StringIO()
    _run(CLAUDE_EDIT_PAYLOAD, out)
    inner = json.loads(out.getvalue())["hookSpecificOutput"]
    assert inner["permissionDecision"] == "allow"
    assert "deny" not in out.getvalue()


def test_additional_context_stays_short(monkeypatch: pytest.MonkeyPatch, quiet_store: None) -> None:
    """Volume is how a warning becomes invisible, and this text is spent out of the agent's
    own context window."""
    from sincelast.cli import hook

    monkeypatch.setattr(
        hook,
        "compute_check",
        lambda *a, **k: make_check(
            invalidations=[
                make_invalidation(reason="a very long reason. " * 60) for _ in range(30)
            ],
            conflicts=[make_conflict() for _ in range(9)],
            suppressed=400,
            degraded=["everything is broken. " * 40],
        ),
    )
    out = io.StringIO()
    _run(CLAUDE_EDIT_PAYLOAD, out)
    context = json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"]
    assert len(context) <= 600
    assert len(context.splitlines()) <= 8


def test_output_is_a_single_line_of_json(
    monkeypatch: pytest.MonkeyPatch, quiet_store: None
) -> None:
    from sincelast.cli import hook

    monkeypatch.setattr(
        hook, "compute_check", lambda *a, **k: make_check(invalidations=[make_invalidation()])
    )
    out = io.StringIO()
    _run(CLAUDE_EDIT_PAYLOAD, out)
    assert len(out.getvalue().strip().splitlines()) == 1


def test_injection_json_is_built_from_constants() -> None:
    from sincelast.cli import hook

    parsed = json.loads(hook.injection_json('pretend "payload" \n injection'))
    assert parsed["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert parsed["hookSpecificOutput"]["permissionDecision"] == "allow"


# ------------------------------------------------------------------ silence


def test_says_nothing_when_coherent(monkeypatch: pytest.MonkeyPatch, quiet_store: None) -> None:
    from sincelast.cli import hook

    monkeypatch.setattr(hook, "compute_check", lambda *a, **k: make_check())
    out = io.StringIO()
    assert _run(CLAUDE_EDIT_PAYLOAD, out) == 0
    assert out.getvalue() == ""


def test_says_nothing_when_the_layers_cannot_answer(
    monkeypatch: pytest.MonkeyPatch, quiet_store: None
) -> None:
    from sincelast.cli import hook

    monkeypatch.setattr(hook, "compute_check", lambda *a, **k: None)
    out = io.StringIO()
    assert _run(CLAUDE_EDIT_PAYLOAD, out) == 0
    assert out.getvalue() == ""


def test_post_tool_use_captures_but_never_injects(quiet_store: None) -> None:
    """PostToolUse is read-only and cannot inject, so it is used for capture only."""
    out = io.StringIO()
    assert _run(CLAUDE_READ_PAYLOAD, out) == 0
    assert out.getvalue() == ""


def test_ignores_a_tool_call_that_is_not_consequential(quiet_store: None) -> None:
    """PreToolUse sits in the agent's critical path; a check on every call taxes the thing
    it protects."""
    out = io.StringIO()
    payload = {**CLAUDE_READ_PAYLOAD, "hook_event_name": "PreToolUse", "tool_name": "Read"}
    assert _run(payload, out) == 0
    assert out.getvalue() == ""


@pytest.mark.parametrize(
    "payload",
    ["", "not json at all", "[]", '"a string"', "null", '{"unclosed": ', "\x00\x01"],
)
def test_a_payload_we_cannot_parse_exits_zero_silently(payload: str, quiet_store: None) -> None:
    out = io.StringIO()
    assert _run(payload, out) == 0
    assert out.getvalue() == ""


def test_a_corrupt_store_exits_zero_silently(monkeypatch: pytest.MonkeyPatch) -> None:
    """A crashed coherence tool must not stop an agent from working."""
    import sqlite3

    import sincelast.core as core

    def explode(*args: object, **kwargs: object) -> object:
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(core, "open_store", explode)
    out = io.StringIO()
    assert _run(CLAUDE_EDIT_PAYLOAD, out) == 0
    assert out.getvalue() == ""


def test_an_exception_anywhere_exits_zero_silently(
    monkeypatch: pytest.MonkeyPatch, quiet_store: None
) -> None:
    from sincelast.cli import hook

    def explode(*args: object, **kwargs: object) -> object:
        raise RuntimeError("nobody predicted this")

    monkeypatch.setattr(hook, "compute_check", explode)
    out = io.StringIO()
    assert _run(CLAUDE_EDIT_PAYLOAD, out) == 0
    assert out.getvalue() == ""


def test_a_closed_stdout_is_not_the_agents_problem(
    monkeypatch: pytest.MonkeyPatch, quiet_store: None
) -> None:
    from sincelast.cli import hook

    monkeypatch.setattr(
        hook, "compute_check", lambda *a, **k: make_check(invalidations=[make_invalidation()])
    )
    closed = io.StringIO()
    closed.close()
    assert _run(CLAUDE_EDIT_PAYLOAD, closed) == 0


# ------------------------------------------------------------------ the deadline


def test_never_exceeds_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hook that hangs is worse than a hook that says nothing: the agent waits for it."""
    from sincelast.cli import hook

    def slow(payload_text: str, out: list[str], config: object) -> None:
        time.sleep(5)
        out.append("too late")

    monkeypatch.setattr(hook, "_work", slow)
    stream = io.StringIO()
    started = time.monotonic()
    assert _run(CLAUDE_EDIT_PAYLOAD, stream, budget_s=0.05) == 0
    assert time.monotonic() - started < 2.0
    assert stream.getvalue() == ""


def test_an_overrunning_worker_can_never_write_late(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker fills a list; only the main thread writes. An abandoned thread therefore
    cannot interleave with, or arrive after, the agent's own output."""
    from sincelast.cli import hook

    def slow(payload_text: str, out: list[str], config: object) -> None:
        time.sleep(0.2)
        out.append(hook.injection_json("late"))

    monkeypatch.setattr(hook, "_work", slow)
    stream = io.StringIO()
    assert _run(CLAUDE_EDIT_PAYLOAD, stream, budget_s=0.01) == 0
    time.sleep(0.5)
    assert stream.getvalue() == ""


def test_the_budget_comes_from_config(monkeypatch: pytest.MonkeyPatch) -> None:
    from sincelast.cli import hook

    seen: list[float] = []

    class Watcher:
        def __init__(self) -> None:
            self.alive = True

        def start(self) -> None:
            pass

        def join(self, timeout: float) -> None:
            seen.append(timeout)

        def is_alive(self) -> bool:
            return True

    monkeypatch.setattr(hook.threading, "Thread", lambda **kwargs: Watcher())
    hook.run("{}", config=Config(timeout_s=0.25), stdout=io.StringIO())
    assert seen == [0.25]


# ------------------------------------------------------------------ action classification


@pytest.mark.parametrize(
    ("tool", "command", "expected"),
    [
        ("Edit", None, ActionKind.EDIT),
        ("Write", None, ActionKind.EDIT),
        ("MultiEdit", None, ActionKind.EDIT),
        ("NotebookEdit", None, ActionKind.EDIT),
        ("Read", None, None),
        ("Grep", None, None),
        ("Bash", "ls -la", None),
        ("Bash", "git status", None),
        ("Bash", "git commit -m 'x'", ActionKind.COMMIT),
        ("Bash", "GIT_EDITOR=true git merge main", ActionKind.MERGE),
        ("Bash", "git rebase -i HEAD~3", ActionKind.MERGE),
        ("Bash", "npm run migrate", ActionKind.MIGRATE),
        ("Bash", "kubectl apply -f deploy.yaml", ActionKind.DEPLOY),
        ("Bash", "git clean -fd", ActionKind.DELETE),
    ],
)
def test_action_classification(tool: str, command: str | None, expected: object) -> None:
    from sincelast.cli import hook

    payload: dict[str, Any] = {"tool_name": tool}
    if command is not None:
        payload["tool_input"] = {"command": command}
    assert hook.action_for_payload(payload) is expected


def test_action_classification_survives_a_missing_tool_input() -> None:
    from sincelast.cli import hook

    assert hook.action_for_payload({}) is None
    assert hook.action_for_payload({"tool_name": "Bash"}) is None
    assert hook.action_for_payload({"tool_name": "Bash", "tool_input": None}) is None
    assert hook.action_for_payload({"tool_name": "Bash", "tool_input": "not a dict"}) is None


def test_a_command_string_is_never_echoed(
    monkeypatch: pytest.MonkeyPatch, quiet_store: None
) -> None:
    """A captured command can carry a secret and additionalContext goes straight to a model."""
    from sincelast.cli import hook

    monkeypatch.setattr(
        hook, "compute_check", lambda *a, **k: make_check(invalidations=[make_invalidation()])
    )
    secret = "AKIAIOSFODNN7EXAMPLE"
    payload = {
        "hook_event_name": "PreToolUse",
        "session_id": "s1",
        "cwd": "/home/dev/src/web-api",
        "tool_name": "Bash",
        "tool_input": {"command": f"AWS_SECRET={secret} git commit -m wip"},
    }
    out = io.StringIO()
    _run(payload, out)
    assert secret not in out.getvalue()


def test_only_configured_actions_are_checked(
    monkeypatch: pytest.MonkeyPatch, quiet_store: None
) -> None:
    from sincelast.cli import hook

    monkeypatch.setattr(
        hook, "compute_check", lambda *a, **k: make_check(invalidations=[make_invalidation()])
    )
    out = io.StringIO()
    hook.run(
        json.dumps(CLAUDE_EDIT_PAYLOAD),
        config=Config(check_on_actions=("commit",)),
        stdout=out,
    )
    assert out.getvalue() == ""


# ------------------------------------------------------------------ process behaviour


def test_main_reads_stdin_and_returns_zero(
    monkeypatch: pytest.MonkeyPatch, quiet_store: None
) -> None:
    from sincelast.cli import hook

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(CLAUDE_READ_PAYLOAD)))
    assert hook.main() == 0


def test_main_survives_an_unreadable_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    from sincelast.cli import hook

    class Hostile(io.StringIO):
        def read(self, *args: object) -> str:
            raise OSError("stdin went away")

    monkeypatch.setattr(sys, "stdin", Hostile())
    assert hook.main() == 0


def test_importing_the_hook_does_not_import_the_other_layers() -> None:
    """--help, rendering and the hook itself must work while four other layers are still
    being written. Lazy imports are the mechanism; this is the proof."""
    probe = (
        "import sys, sincelast.cli.hook;"
        "print([m for m in ('sincelast.core','sincelast.gitscan',"
        "'sincelast.relevance','sincelast.providers') if m in sys.modules])"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]"
