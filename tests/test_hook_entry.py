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
from pathlib import Path
from typing import Any

import pytest

from conftest import (
    CLAUDE_EDIT_PAYLOAD,
    CLAUDE_READ_PAYLOAD,
    T0,
    make_check,
    make_conflict,
    make_invalidation,
    requires_git,
)
from sincelast.config import Config
from sincelast.identity import path_key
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
    assert set(inner) == {"hookEventName", "additionalContext"}
    assert isinstance(inner["additionalContext"], str)


def test_takes_no_permission_decision_even_at_critical(
    monkeypatch: pytest.MonkeyPatch, quiet_store: None
) -> None:
    """This is an observer, not a gate. Denying on evidence this indirect is the fastest
    way to get the tool uninstalled, and "allow" is no better: Claude Code takes it as an
    approval and skips its own question, for exactly the command the warning is about."""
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
    assert inner["additionalContext"]
    assert "permissionDecision" not in out.getvalue()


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
    assert set(parsed["hookSpecificOutput"]) == {"hookEventName", "additionalContext"}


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


def test_a_corrupt_store_exits_zero_and_says_it_could_not_look(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crashed coherence tool must not stop an agent from working -- but silence is not the
    only way to avoid that, and it is the worst one. An agent told nothing infers there was
    nothing to report, which is the silent false negative in its purest form."""
    import sqlite3

    import sincelast.core as core

    def explode(*args: object, **kwargs: object) -> object:
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(core, "open_store", explode)
    out = io.StringIO()
    assert _run(CLAUDE_EDIT_PAYLOAD, out) == 0

    inner = json.loads(out.getvalue())["hookSpecificOutput"]
    assert "permissionDecision" not in inner, "still never blocks, and never approves"
    assert "could NOT verify" in inner["additionalContext"]
    assert "DatabaseError" in inner["additionalContext"]


def test_an_exception_anywhere_still_exits_zero(
    monkeypatch: pytest.MonkeyPatch, quiet_store: None
) -> None:
    from sincelast.cli import hook

    def explode(*args: object, **kwargs: object) -> object:
        raise RuntimeError("nobody predicted this")

    monkeypatch.setattr(hook, "compute_check", explode)
    out = io.StringIO()
    assert _run(CLAUDE_EDIT_PAYLOAD, out) == 0
    assert "permissionDecision" not in json.loads(out.getvalue())["hookSpecificOutput"]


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
        # Not in the provider's WRITE_TOOLS, so it must not be checked here either: a tool
        # that gets a check and never produces a write intent is invisible to collisions.
        ("Update", None, None),
        ("Bash", "ls -la", None),
        ("Bash", "git status", None),
        ("Bash", "git commit -m 'x'", ActionKind.COMMIT),
        ("Bash", "GIT_EDITOR=true git merge main", ActionKind.MERGE),
        ("Bash", "git rebase -i HEAD~3", ActionKind.MERGE),
        ("Bash", "npm run migrate up", ActionKind.MIGRATE),
        ("Bash", "kubectl apply -f deploy.yaml", ActionKind.DEPLOY),
        ("Bash", "git clean -fd", ActionKind.DELETE),
        # A worktree swap moves the tree under every other session (scenario S3). Recorded,
        # and not a reason to warn the agent doing it -- OTHER is not in check_on_actions.
        ("Bash", "git checkout main", ActionKind.OTHER),
        ("Bash", "git reset --hard origin/main", ActionKind.OTHER),
        ("Bash", "git stash", ActionKind.OTHER),
    ],
)
def test_action_classification(tool: str, command: str | None, expected: object) -> None:
    from sincelast.cli import hook

    payload: dict[str, Any] = {"tool_name": tool}
    if command is not None:
        payload["tool_input"] = {"command": command}
    assert hook.action_for_payload(payload) is expected


@pytest.mark.parametrize(
    "command",
    [
        'rg "' + "drop" + " " + 'table" src/',
        "grep -r migrate docs/",
        "npm run build -- --out src/migrate.js",
        "cat deploy.md",
    ],
)
def test_a_search_never_triggers_a_coherence_check(command: str) -> None:
    """A substring table here once classified a ripgrep as DELETE and a grep as MIGRATE, so
    both ran the whole check on the agent's critical path -- for a read. Word boundaries live
    in the provider's classifier, which is now the only one."""
    from sincelast.cli import hook

    assert (
        hook.action_for_payload({"tool_name": "Bash", "tool_input": {"command": command}}) is None
    )


def test_there_is_exactly_one_classifier() -> None:
    """Two tables that must agree drift, and the drift showed up as spurious checks."""
    from sincelast.cli import hook
    from sincelast.providers import hookspec

    source = Path(hook.__file__).read_text(encoding="utf-8")
    assert "_COMMAND_ACTIONS" not in source, "the local command table must not come back"
    assert "_EDIT_TOOLS" not in source, "the local tool set must not come back"

    resolved = hook._classifier()
    assert resolved is not None
    write_tools, shell_tools, _ = resolved
    assert write_tools == frozenset(hookspec.WRITE_TOOLS)
    assert shell_tools == frozenset(hookspec.SHELL_TOOLS)


def test_classification_is_safe_when_the_provider_layer_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No fallback table: if providers cannot be imported, translate_hook is not capturing
    either, so there is nothing to check against and a warning would rest on no evidence."""
    from sincelast.cli import hook

    monkeypatch.setattr(hook, "_classifier", lambda: None)
    assert hook.action_for_payload({"tool_name": "Edit"}) is None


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


# ------------------------------------------------------------------ capture


def test_capture_is_the_single_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """``providers.capture`` is enrich-then-translate as one call.

    Doing it in two here meant the entry point could skip enrichment, and ``translate_hook``
    -- pure, and so unable to read a file -- then recorded observations with no revision,
    which the store refuses. Reads are the product, so that emptied the whole tool while
    every hook fired correctly. One call leaves no ordering to get wrong.
    """
    import sincelast.providers as providers

    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(providers, "capture", lambda config, payload: seen.append(payload) or [])
    _run(CLAUDE_READ_PAYLOAD, io.StringIO())
    assert seen == [CLAUDE_READ_PAYLOAD]


def test_the_entry_point_never_calls_translate_hook_directly() -> None:
    """The ordering must stay unexpressible, not merely currently correct."""
    from sincelast.cli import hook

    source = Path(hook.__file__).read_text(encoding="utf-8")
    assert "providers.capture(" in source
    assert "providers.translate_hook(" not in source
    assert "translate_hook(config" not in source
    assert "enrich_payload(" not in source


def test_capture_is_a_plain_import_not_a_getattr_shim() -> None:
    """It is in ``providers.__all__`` now, so the defensive lookup is gone."""
    import sincelast.providers as providers
    from sincelast.cli import hook

    assert "capture" in providers.__all__
    assert "enrich_payload" in providers.__all__
    source = Path(hook.__file__).read_text(encoding="utf-8")
    assert 'getattr(providers_module, "enrich_payload"' not in source
    assert 'getattr(providers_module, "claude"' not in source


def test_evidence_is_recorded_even_when_nothing_translates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`doctor` distinguishes "installed" from "working" from this file and nothing else. A
    payload that produces no event still proves the hook ran, so recording only on success
    would leave doctor reporting not-firing forever on a machine where hooks work."""
    import sincelast.providers as providers
    from sincelast.providers import install

    monkeypatch.setenv("SINCELAST_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(providers, "translate_hook", lambda config, payload: [])

    config = Config()
    project = str(tmp_path)
    payload = {**CLAUDE_READ_PAYLOAD, "cwd": project}
    assert install.read_evidence(config, project) is None

    _run(payload, io.StringIO())
    evidence = install.read_evidence(config, project)
    assert evidence is not None, "no evidence recorded, so doctor can never report FIRING"
    assert evidence.get("events", {}).get("PostToolUse") == 1


@requires_git
def test_evidence_is_filed_under_the_same_key_doctor_asks_about(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Evidence is keyed on the canonical project path. Record under the raw cwd while doctor
    asks about the repository root and the two never meet."""
    from sincelast.cli import hook
    from sincelast.providers import install

    monkeypatch.setenv("SINCELAST_HOME", str(tmp_path / "state"))
    nested = git_repo / "src"
    payload = {**CLAUDE_READ_PAYLOAD, "cwd": str(nested)}

    assert hook.project_dir_for(payload) == path_key(str(git_repo))
    _run(payload, io.StringIO())
    assert install.read_evidence(Config(), str(git_repo)) is not None


@requires_git
def test_the_base_commit_is_stamped_on_capture(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`changes_since` detects a moved base by comparing HEAD against a revision under the
    reserved "." key, and that key can only arrive as an observation. Nothing else records
    it, so without this scenario S3 is undetectable end to end."""
    monkeypatch.setenv("SINCELAST_HOME", str(tmp_path / "state"))
    core = pytest.importorskip("sincelast.core")
    gitscan = pytest.importorskip("sincelast.gitscan")

    payload = {
        "session_id": "sess-claude-1",
        "cwd": str(git_repo),
        "hook_event_name": "PostToolUse",
        "tool_name": "Read",
        "tool_use_id": "toolu_read_1",
        "tool_input": {"file_path": str(git_repo / "src" / "auth.ts")},
    }
    _run(payload, io.StringIO())

    store = core.open_store(Config())
    try:
        observations = store.observations(
            "claude:sess-claude-1:-", repo_root=path_key(str(git_repo)), since_s=7200
        )
    finally:
        store.close()

    bases = [o for o in observations if o.resource.path == gitscan.REPO_RESOURCE_PATH]
    assert bases, 'no base recorded, so `known["."]` is empty and a checkout is invisible'
    assert bases[0].revision.value


@requires_git
def test_the_base_is_not_stamped_at_pre_tool_use(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stamping the base immediately before a check would overwrite the baseline with the
    value it is about to be compared against, and the alarm could never fire."""
    monkeypatch.setenv("SINCELAST_HOME", str(tmp_path / "state"))
    core = pytest.importorskip("sincelast.core")
    gitscan = pytest.importorskip("sincelast.gitscan")

    payload = {
        "session_id": "sess-claude-1",
        "cwd": str(git_repo),
        "hook_event_name": "PreToolUse",
        "tool_name": "Edit",
        "tool_use_id": "toolu_edit_1",
        "tool_input": {"file_path": str(git_repo / "src" / "auth.ts")},
    }
    _run(payload, io.StringIO())

    store = core.open_store(Config())
    try:
        events = list(store.read_since(0))
    finally:
        store.close()
    bases = [
        e
        for e in events
        if e.kind.value == "observe"
        and e.payload.get("resource", {}).get("path") == gitscan.REPO_RESOURCE_PATH
    ]
    assert bases == []


def test_only_the_newest_read_of_a_resource_is_used() -> None:
    """A later read is the Refresh. Classifying against the superseded one reports a staleness
    the agent has already resolved: a false alarm at full severity. The newest counts even when
    the hooks of parallel calls were stored in the wrong order."""
    from datetime import timedelta

    from conftest import REPO, T0, make_event, make_observation, make_resource, make_revision
    from sincelast.core.state import project_knowledge
    from sincelast.events import EventKind

    old = make_observation(revision=make_revision("v1"), at=T0)
    new = make_observation(revision=make_revision("v2"), at=T0 + timedelta(minutes=5))
    other = make_observation(resource=make_resource("src/cache.ts"), at=T0)

    for order in ([old, new, other], [new, old, other], [other, new, old]):
        events = [
            make_event(EventKind.OBSERVE, payload=o.to_json(), idempotency_key=str(n))
            for n, o in enumerate(order)
        ]
        known = project_knowledge(events, old.agent.key, REPO)
        assert len(known) == 2
        assert known["src/auth.ts"].observation.revision == make_revision("v2")


def test_a_collision_between_two_other_agents_is_not_reported() -> None:
    """``build_check`` says plainly that the caller selects which findings belong to the
    agent. Skipping that told one agent about two *others* colliding on a file it was not
    touching -- and the same list feeds additionalContext, so it spent that agent's own
    context window on it."""
    from conftest import make_agent, make_resource, make_write_intent
    from sincelast import relevance
    from sincelast.cli import hook

    me = make_agent("sess-D")
    b, c = make_agent("sess-B"), make_agent("sess-C")
    intents = [
        make_write_intent(me, make_resource("src/auth.ts")),
        make_write_intent(b, make_resource("src/cache.ts")),
        make_write_intent(c, make_resource("src/cache.ts")),
    ]

    unfiltered = relevance.detect_collisions(intents, T0)
    assert unfiltered, "the engine does see the foreign collision"

    mine = hook.collisions_for_agent(relevance, me.key, intents, T0)
    assert mine == [], "and it must not reach an agent that is not a party to it"


def test_a_collision_i_am_party_to_is_still_reported() -> None:
    """Filtering must not become suppression."""
    from conftest import make_agent, make_resource, make_write_intent
    from sincelast import relevance
    from sincelast.cli import hook

    me, peer = make_agent("sess-D"), make_agent("sess-B")
    intents = [
        make_write_intent(me, make_resource("src/auth.ts")),
        make_write_intent(peer, make_resource("src/auth.ts")),
    ]
    (found,) = hook.collisions_for_agent(relevance, me.key, intents, T0)
    assert "src/auth.ts" in found.subjects


def test_an_agent_with_no_intents_hears_about_no_collisions() -> None:
    from conftest import make_agent, make_resource, make_write_intent
    from sincelast import relevance
    from sincelast.cli import hook

    intents = [
        make_write_intent(make_agent("sess-B"), make_resource("src/cache.ts")),
        make_write_intent(make_agent("sess-C"), make_resource("src/cache.ts")),
    ]
    assert hook.collisions_for_agent(relevance, "claude:sess-D:-", intents, T0) == []


# ------------------------------------------------------------------ the decision ledger


def test_a_proposal_that_contradicts_a_decision_is_caught() -> None:
    """The ledger recorded faithfully and nothing consulted it: a decision conflict needs a
    *proposal*, and hooks report tool calls while git reports content. Neither is one."""
    from conftest import make_decision
    from sincelast import relevance
    from sincelast.cli import hook

    decision = make_decision("Do not cache refresh tokens.", scope=("src/**",))
    found = hook.decision_conflicts(
        relevance,
        [decision],
        "Please cache refresh tokens in the auth layer",
        ["src/auth.ts"],
    )
    assert found, "scenario 4 cannot be exercised at all without this"
    assert any(decision.id in item for item in found[0].evidence)
    assert "src/auth.ts" in found[0].subjects


def test_a_proposal_outside_the_scope_is_not_caught() -> None:
    from conftest import make_decision
    from sincelast import relevance
    from sincelast.cli import hook

    decision = make_decision("Do not cache refresh tokens.", scope=("src/auth/**",))
    assert (
        hook.decision_conflicts(relevance, [decision], "cache refresh tokens", ["docs/README.md"])
        == []
    )


@pytest.mark.parametrize(
    ("decisions", "text", "resources"),
    [([], "cache refresh tokens", ["src/auth.ts"]), (["d"], "", ["src/auth.ts"]), (["d"], "x", [])],
)
def test_a_decision_check_with_nothing_to_compare_says_nothing(
    decisions: list[Any], text: str, resources: list[str]
) -> None:
    from sincelast import relevance
    from sincelast.cli import hook

    assert hook.decision_conflicts(relevance, decisions, text, resources) == []


def test_the_proposal_is_the_agents_most_recent_prompt() -> None:
    from conftest import make_event
    from sincelast.cli import hook
    from sincelast.events import EventKind

    events = [
        make_event(EventKind.TASK, payload={"text": "first"}, idempotency_key="a"),
        make_event(EventKind.OBSERVE, payload={"resource": "x"}, idempotency_key="b"),
        make_event(EventKind.TASK, payload={"text": "most recent"}, idempotency_key="c"),
        make_event(
            EventKind.TASK,
            agent_key="codex:other:-",
            payload={"text": "somebody else"},
            idempotency_key="d",
        ),
    ]
    assert hook.last_task_text(events, "claude:sess-claude-1:-") == "most recent"
    assert hook.last_task_text(events, "claude:nobody:-") == ""
    assert hook.last_task_text([], "claude:sess-claude-1:-") == ""


@requires_git
def test_the_target_of_this_tool_call_counts_as_a_touched_resource(git_repo: Path) -> None:
    """The file about to be edited is in scope for the ledger even before an intent lands."""
    from sincelast import gitscan
    from sincelast.cli import hook

    payload = {"tool_input": {"file_path": str(git_repo / "src" / "auth.ts")}}
    assert hook.target_resource(gitscan, str(git_repo), payload) == "src/auth.ts"
    assert hook.target_resource(gitscan, str(git_repo), {"tool_input": {}}) is None
    assert hook.target_resource(gitscan, str(git_repo), {"tool_input": "no"}) is None
    outside = {"tool_input": {"file_path": "/etc/hosts"}}
    assert hook.target_resource(gitscan, str(git_repo), outside) is None


def test_one_change_yields_its_strongest_explanation_only() -> None:
    """A base move classifies LOW against the repository-root read and CRITICAL against a
    file read. First-match filed the LOW one, ``min_relevance`` dropped it, and the scenario
    S3 warning disappeared with every test still green."""
    from conftest import make_change, make_invalidation, make_observation, make_resource
    from sincelast.cli import hook

    base_read = make_observation(resource=make_resource("."))
    file_read = make_observation(resource=make_resource("src/auth.ts"))
    change = make_change(make_resource("."))

    scored = {
        ".": make_invalidation(resource=make_resource("."), relevance=Relevance.LOW),
        "src/auth.ts": make_invalidation(
            resource=make_resource("src/auth.ts"), relevance=Relevance.CRITICAL
        ),
    }

    class Engine:
        @staticmethod
        def classify(observation: Any, _change: Any) -> Any:
            return scored[observation.resource.path]

    for order in ([base_read, file_read], [file_read, base_read]):
        (found,) = hook.strongest_invalidations(Engine, order, [change])
        assert found.relevance is Relevance.CRITICAL, "order must not decide the answer"


def test_a_change_nothing_explains_produces_nothing() -> None:
    from conftest import make_change, make_observation
    from sincelast.cli import hook

    class Silent:
        @staticmethod
        def classify(_observation: Any, _change: Any) -> Any:
            return None

    assert hook.strongest_invalidations(Silent, [make_observation()], [make_change()]) == []


def test_one_repository_event_is_not_reported_once_per_file_read() -> None:
    """The other ordering reported a single base move once for every file the agent had
    read, which is the same event wearing several names."""
    from conftest import make_change, make_invalidation, make_observation, make_resource
    from sincelast.cli import hook

    reads = [make_observation(resource=make_resource(p)) for p in ("a.ts", "b.ts", "c.ts")]

    class Engine:
        @staticmethod
        def classify(observation: Any, _change: Any) -> Any:
            return make_invalidation(resource=observation.resource)

    assert len(hook.strongest_invalidations(Engine, reads, [make_change()])) == 1


@requires_git
def test_a_read_is_captured_end_to_end(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One real payload, one real repository, one real store. The revision has to survive
    the whole chain or the invalidation engine has nothing to compare against."""
    monkeypatch.setenv("SINCELAST_HOME", str(tmp_path / "state"))
    payload = {
        "session_id": "sess-claude-1",
        "cwd": str(git_repo),
        "hook_event_name": "PostToolUse",
        "tool_name": "Read",
        "tool_use_id": "toolu_read_1",
        "tool_input": {"file_path": str(git_repo / "src" / "auth.ts")},
    }
    assert _run(payload, io.StringIO()) == 0

    core = pytest.importorskip("sincelast.core")
    store = core.open_store(Config())
    try:
        events = list(store.read_since(0))
        if not events:
            pytest.skip("the provider layer is not translating reads yet")
        observations = store.observations(
            "claude:sess-claude-1:-", repo_root=path_key(str(git_repo)), since_s=7200
        )
    finally:
        store.close()

    paths = [o.resource.path for o in observations]
    assert "src/auth.ts" in paths
    read = next(o for o in observations if o.resource.path == "src/auth.ts")
    assert read.revision.value.startswith("sha256:")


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
