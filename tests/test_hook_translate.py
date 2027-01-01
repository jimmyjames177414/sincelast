"""Hook payload -> Event translation.

Two properties here are worth more than the rest put together, because both are silent when
wrong. A write filed under the session's ``cwd`` instead of the path it actually landed in
misattributes 29% of writes (anthropics/claude-code#76727) and nothing complains. A
``PreToolUse`` and its matching ``PostToolUse`` sharing one idempotency key make the store
swallow the second as a duplicate, and the change disappears with no error anywhere.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from conftest import (
    CLAUDE_EDIT_PAYLOAD,
    CLAUDE_READ_PAYLOAD,
    CLAUDE_SUBAGENT_PAYLOAD,
    REPO,
    T0,
)
from sincelast.config import Config
from sincelast.events import EventKind
from sincelast.identity import path_key
from sincelast.model import ObservationKind, Source
from sincelast.providers import identity_from_payload, translate_hook
from sincelast.providers.claude import enrich_payload

FIXTURES = Path(__file__).parent / "fixtures" / "hooks"
WORKTREE = "/home/dev/worktrees/feature-x"


def payload(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture
def config() -> Config:
    return Config()


def keys(events: list[Any]) -> set[str]:
    return {event.idempotency_key for event in events}


# --------------------------------------------------------------- every mapped hook event


def test_session_start_maps_to_session_start(config: Config) -> None:
    (event,) = translate_hook(config, payload("claude_session_start"))
    assert event.kind is EventKind.SESSION_START
    assert event.repo_root == path_key(REPO)
    assert event.payload["start_source"] == "startup"
    assert event.at == datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)


def test_user_prompt_submit_maps_to_task(config: Config) -> None:
    (event,) = translate_hook(config, payload("claude_user_prompt_submit"))
    assert event.kind is EventKind.TASK
    assert "validateToken" in event.payload["text"]


def test_task_capture_is_opt_out(config: Config) -> None:
    off = dataclasses.replace(config, capture_task_text=False)
    assert translate_hook(off, payload("claude_user_prompt_submit")) == []


def test_read_maps_to_observe_read(config: Config) -> None:
    (event,) = translate_hook(config, payload("claude_post_read"))
    assert event.kind is EventKind.OBSERVE
    assert event.payload["kind"] == ObservationKind.READ.value
    assert event.payload["resource"] == {"repo_root": path_key(REPO), "path": "src/auth.ts"}
    assert event.payload["revision"]["value"].startswith("sha256:")
    assert event.payload["at"] == event.at.isoformat()
    assert event.payload["source"] == Source.HOOK.value
    assert event.idempotency_key == "observe:toolu_read_1"


def test_grep_maps_to_search_per_matched_file(config: Config) -> None:
    events = translate_hook(config, payload("claude_post_grep"))
    # Three files matched; /etc/hosts is under no known root and is dropped, not invented.
    assert [e.payload["resource"]["path"] for e in events] == ["src/auth.ts", "src/cache.ts"]
    assert all(e.payload["kind"] == ObservationKind.SEARCH.value for e in events)
    assert len(keys(events)) == 2


def test_search_is_weaker_evidence_than_a_read(config: Config) -> None:
    (read,) = translate_hook(config, payload("claude_post_read"))
    search = translate_hook(config, payload("claude_post_grep"))[0]
    assert read.payload["kind"] == ObservationKind.READ.value
    assert search.payload["kind"] == ObservationKind.SEARCH.value


def test_a_search_that_lists_no_files_records_nothing(config: Config) -> None:
    """An observation needs a resource and a revision. A search scope is a directory and has
    neither, so the store would reject it -- silence beats an event that never decodes."""
    assert translate_hook(config, payload("claude_post_glob_scope")) == []


def test_a_read_with_no_captured_revision_lands_marked_rather_than_vanishing(
    config: Config,
) -> None:
    """Drop versus land is not a preference. A dropped read leaves nothing, and the check
    then reports COHERENT because it has no dependencies to test -- a confident all-clear
    from a system that cannot see. This lands where a human can find it, and the store still
    refuses it, so it never becomes a false dependency either."""
    from sincelast.core.state import decode_observation

    raw = payload("claude_post_read")
    del raw["revisions"]
    (event,) = translate_hook(config, raw)

    assert event.kind is EventKind.OBSERVE
    assert event.payload["revision"] is None
    assert "enrich_payload" in event.payload["incomplete"]
    assert decode_observation(event.payload) is None, "it must never become a dependency"


def test_an_incomplete_observation_does_not_collapse_the_complete_one(config: Config) -> None:
    """Both carry the same tool_use_id. Sharing a key would let whichever arrived first
    swallow the other, and the one that matters is always the second."""
    complete = payload("claude_post_read")
    incomplete = payload("claude_post_read")
    del incomplete["revisions"]

    (good,) = translate_hook(config, complete)
    (bad,) = translate_hook(config, incomplete)
    assert good.idempotency_key != bad.idempotency_key
    assert bad.idempotency_key.endswith(":norev")


def test_a_revision_is_still_never_synthesised(config: Config) -> None:
    raw = payload("claude_post_read")
    del raw["revisions"]
    (event,) = translate_hook(config, raw)
    assert event.payload["revision"] is None, "None, never a plausible-looking hash"


def test_search_results_are_capped_and_the_tail_counted(config: Config) -> None:
    raw = payload("claude_post_grep")
    matched = [f"{REPO}/src/mod{i}.ts" for i in range(75)]
    raw["tool_response"]["filenames"] = matched
    raw["revisions"] = {
        path: {"value": f"sha256:{i:064x}", "kind": "content"} for i, path in enumerate(matched)
    }
    events = translate_hook(config, raw)
    assert len(events) == 50
    assert events[0].payload["truncated"] == 25


def test_pre_edit_maps_to_write_intent(config: Config) -> None:
    (event,) = translate_hook(config, payload("claude_pre_edit"))
    assert event.kind is EventKind.WRITE_INTENT
    assert event.payload["resource"] == {"repo_root": path_key(REPO), "path": "src/auth.ts"}
    assert event.payload["at"] == event.at.isoformat()
    assert event.payload["source"] == Source.DECLARED.value
    assert event.payload["ttl_s"] == config.write_intent_ttl_s


def test_notebook_edit_is_a_write_intent_too(config: Config) -> None:
    (event,) = translate_hook(config, payload("claude_pre_notebook_edit"))
    assert event.kind is EventKind.WRITE_INTENT
    assert event.payload["resource"]["path"] == "notebooks/explore.ipynb"


def test_post_edit_maps_to_change(config: Config) -> None:
    (event,) = translate_hook(config, payload("claude_post_edit"))
    assert event.kind is EventKind.CHANGE
    assert event.payload["source"] == Source.HOOK.value
    assert event.payload["by"]["session_id"] == "sess-claude-1", "attribution is what a hook adds"
    assert event.payload["before"] is None, "unknowable after the fact; git supplies it"
    assert event.payload["after"]["value"].startswith("sha256:")


def test_stop_and_subagent_stop_map_to_session_end(config: Config) -> None:
    (stop,) = translate_hook(config, payload("claude_stop"))
    (substop,) = translate_hook(config, payload("claude_subagent_stop"))
    assert stop.kind is EventKind.SESSION_END
    assert substop.kind is EventKind.SESSION_END
    assert stop.agent_key != substop.agent_key


def test_file_changed_is_an_unattributed_change(config: Config) -> None:
    (event,) = translate_hook(config, payload("claude_file_changed"))
    assert event.kind is EventKind.CHANGE
    assert event.payload["resource"]["path"] == "src/cache.ts"
    assert event.payload["by"] is None
    assert event.payload["attributed"] is False
    assert event.payload["source"] == Source.PROVIDER.value


def test_untracked_tool_and_unknown_event_produce_nothing(config: Config) -> None:
    assert translate_hook(config, payload("claude_unknown_tool")) == []
    unknown = payload("claude_post_read") | {"hook_event_name": "PreCompact"}
    assert translate_hook(config, unknown) == []


# --------------------------------------------------------------- identity


def test_subagent_is_not_its_parent() -> None:
    parent = identity_from_payload(CLAUDE_READ_PAYLOAD)
    child = identity_from_payload(CLAUDE_SUBAGENT_PAYLOAD)
    assert parent is not None and child is not None
    assert parent.session_id == child.session_id, "the payloads share a session id by design"
    assert child.agent_id == "agent-77"
    assert parent.key != child.key


def test_subagent_events_are_not_attributed_to_the_parent(config: Config) -> None:
    (parent_event,) = translate_hook(config, payload("claude_post_read"))
    (child_event,) = translate_hook(config, payload("claude_subagent_read"))
    assert parent_event.agent_key != child_event.agent_key
    assert child_event.agent_key.endswith(":agent-77")


# --------------------------------------------------------------- idempotency


def test_duplicate_delivery_of_one_payload_collapses(config: Config) -> None:
    first = translate_hook(config, payload("claude_post_read"))
    second = translate_hook(config, payload("claude_post_read"))
    assert keys(first) == keys(second)
    collapsed = {event.idempotency_key: event for event in [*first, *second]}
    assert len(collapsed) == 1, "a redelivered hook is one event, not two"


def test_write_intent_and_change_share_a_tool_use_id_but_not_a_key(config: Config) -> None:
    (intent,) = translate_hook(config, payload("claude_pre_edit"))
    (change,) = translate_hook(config, payload("claude_post_edit"))
    assert payload("claude_pre_edit")["tool_use_id"] == payload("claude_post_edit")["tool_use_id"]
    assert intent.idempotency_key != change.idempotency_key
    assert intent.idempotency_key.endswith("toolu_edit_1")
    assert change.idempotency_key.endswith("toolu_edit_1")


def test_synthesised_keys_come_from_content_not_time(config: Config) -> None:
    base = payload("claude_post_read")
    del base["tool_use_id"]
    early = translate_hook(config, base | {"timestamp": "2026-09-03T12:00:00Z"})
    later = translate_hook(config, base | {"timestamp": "2026-09-03T18:44:01Z"})
    assert keys(early) == keys(later), "one event delivered twice must collapse"

    other = base | {"tool_input": {"file_path": f"{REPO}/src/cache.ts"}}
    assert keys(translate_hook(config, other)) != keys(early)


def test_translation_is_deterministic(config: Config) -> None:
    once = translate_hook(config, payload("claude_pre_edit"))
    twice = translate_hook(config, payload("claude_pre_edit"))
    assert [e.to_json() for e in once] == [e.to_json() for e in twice]


def test_the_payload_timestamp_is_used_when_no_now_is_given(config: Config) -> None:
    (event,) = translate_hook(config, payload("claude_post_read"))
    assert event.at == datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)


def test_an_explicit_now_wins_over_the_payload_timestamp(config: Config) -> None:
    moment = datetime(2026, 9, 3, 18, 44, 1, tzinfo=timezone.utc)
    (event,) = translate_hook(config, payload("claude_post_read"), now=moment)
    assert event.at == moment
    assert event.payload["at"] == moment.isoformat()


def test_a_payload_with_no_time_and_no_now_is_not_interpretable(config: Config) -> None:
    """There is no wall-clock fallback. A function whose tests treat it as pure must not
    read the clock, so a payload carrying no time is treated the same as one carrying no
    session id: nothing is emitted. enrich_payload stamps the time, or the caller passes it."""
    raw = payload("claude_post_read")
    del raw["timestamp"]
    assert translate_hook(config, raw) == []
    assert len(translate_hook(config, raw, now=datetime.now(timezone.utc))) == 1


# --------------------------------------------------------------- addressing


def test_a_path_outside_any_repo_yields_no_event_not_an_error(config: Config) -> None:
    assert translate_hook(config, payload("claude_read_outside_repo")) == []


def test_absolute_write_into_another_worktree_is_keyed_to_the_target(config: Config) -> None:
    raw = payload("claude_write_other_worktree")
    assert raw["cwd"] == REPO, "the session is in the primary checkout"
    (event,) = translate_hook(config, raw)
    assert event.repo_root == path_key(WORKTREE), "keyed on the write's target, not the cwd"
    assert event.repo_root != path_key(REPO)
    assert event.payload["resource"] == {"repo_root": path_key(WORKTREE), "path": "src/auth.ts"}


def test_a_foreign_target_with_no_known_root_is_dropped_not_misattributed(config: Config) -> None:
    raw = payload("claude_write_other_worktree")
    del raw["repo_roots"]
    assert translate_hook(config, raw) == [], "silence beats filing another tree under this cwd"


def test_the_most_specific_containing_root_wins(config: Config) -> None:
    raw = payload("claude_post_read") | {"repo_roots": ["/home/dev", "/home/dev/src/web-api"]}
    (event,) = translate_hook(config, raw)
    assert event.repo_root == path_key(REPO)
    assert event.payload["resource"]["path"] == "src/auth.ts"


# --------------------------------------------------------------- secrets


def test_a_captured_command_is_redacted_before_it_reaches_an_event(config: Config) -> None:
    (event,) = translate_hook(config, payload("claude_pre_bash_secret"))
    command = event.payload["command"]
    assert "abc123XYZ789tokenvalue" not in command
    assert "wJalrXUtnFEMIabcdEFGHIjkLMNoPQRstUVWxyz" not in command
    assert command.count("[REDACTED]") == 2
    assert "git commit" in command, "redaction must not destroy what the record is for"
    assert event.payload["action"] == "commit"


def test_prompt_text_is_redacted_too(config: Config) -> None:
    (event,) = translate_hook(config, payload("claude_user_prompt_submit"))
    assert "hunter2" not in event.payload["text"]
    assert "src/auth.ts" in event.payload["text"]


@pytest.mark.parametrize(
    ("command", "reader"),
    [
        ("cat src/auth.ts", "cat"),
        ("cd web && sed -n '1,40p' src/auth.ts", "sed"),
        ("ls; head -20 src/auth.ts | grep token", "head"),
        ("pytest -q | tail -5", None),
        ("cat > notes.md <<EOF\nhi\nEOF", None),
        ("cat <<EOF\nhi\nEOF", None),
        ("/bin/cat src/auth.ts", "cat"),
        ("sudo cat src/auth.ts", "cat"),
        ("LC_ALL=C cat src/auth.ts", "cat"),
        ("for f in src/*.ts; do cat $f; done", "cat"),
        ('for f in src/*.ts\ndo\n  cat "$f"\ndone', "cat"),
        ("if test -f a.py; then head -n 5 a.py; fi", "head"),
        ("cat < src/auth.ts", "cat"),
        ("head -n 5 <src/auth.ts 2>/dev/null", "head"),
        ("cat src/auth.ts 2>&1", "cat"),
        ("cat src/*.ts", "cat"),
        ("sed -ne 1,5p src/auth.ts", "sed"),
        ("sed -E 's/;/|/' src/auth.ts", "sed"),
        ("awk -F, '{print $1}' a.csv", "awk"),
        ("cat /tmp/o src/auth.ts", "cat"),
        ("cd /tmp && cat /repo/src/auth.ts", "cat"),
        ('cd "$DIR" && cat a.py', "cat"),
        ("(cd /tmp; ls) && cat a.py", "cat"),
        # written, not read
        ("sed -i s/a/b/ src/auth.ts", None),
        ("sed -E -i s/a/b/ src/auth.ts", None),
        ("sed -Ei.bak s/a/b/ src/auth.ts", None),
        ("sed -n -i 1,5p src/auth.ts", None),
        ("sed --in-place s/a/b/ src/auth.ts", None),
        ("awk -i inplace '{print}' src/auth.ts", None),
        ("cat a.py > b.py", None),
        # nothing was given to read, or it cannot be told
        ("echo x | sed s/a/b/", None),
        ("git log | head -n 5", None),
        ("find . -name '*.py' | xargs cat", None),
        ("git tag -a v1 -m 'a\nhead of the line\ncat b'", None),
        ("git tag -a v1 -F - <<EOF\nhead of the line\nEOF", None),
        ("git tag -a v1 -m \"$(cat <<'EOF'\nhead of the line, don't\nEOF\n)\"", None),
        ("ls # ; cat a.py", None),
        ("echo 'never closed; cat a.py", None),
        ("git log --oneline", None),
        # outside the repository
        ("tail -5 /tmp/o", None),
        ("cat ~/.bashrc", None),
        ("cat /tmp/*.log", None),
        ("cat ../other/a.py", None),
        ("cd /tmp && tail -5 o", None),
        ("cat < /etc/hosts", None),
    ],
)
def test_a_shell_command_that_prints_a_file_leaves_a_note(
    config: Config, command: str, reader: str | None
) -> None:
    payload = {
        "session_id": "sess-1",
        "cwd": "/repo",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_use_id": "t1",
        "tool_input": {"command": command},
    }
    events = translate_hook(config, payload, now=T0)
    assert [e.payload["detail"] for e in events] == ([reader] if reader else [])
    assert all("command" not in e.payload for e in events), "the name is enough"


def test_an_unremarkable_shell_command_is_not_recorded(config: Config) -> None:
    assert translate_hook(config, payload("claude_pre_bash_benign")) == []


# --------------------------------------------------------------- malformed input


@pytest.mark.parametrize(
    "broken",
    [
        {},
        {"hook_event_name": "PostToolUse"},
        {"session_id": "sess-x"},
        {"session_id": "", "hook_event_name": "SessionStart", "cwd": REPO},
        {"session_id": "sess-x", "hook_event_name": "PostToolUse", "tool_name": "Read"},
        {
            "session_id": "sess-x",
            "hook_event_name": "PostToolUse",
            "tool_name": "Read",
            "tool_input": "not-a-dict",
        },
        {"session_id": "sess-x", "hook_event_name": "Stop"},
    ],
    ids=["empty", "no-session", "no-event", "blank-session", "no-input", "bad-input", "no-cwd"],
)
def test_malformed_payloads_produce_nothing(config: Config, broken: dict[str, Any]) -> None:
    assert translate_hook(config, broken) == []


def test_a_payload_missing_its_session_id_has_no_identity(config: Config) -> None:
    raw = payload("claude_malformed")
    assert identity_from_payload(raw) is None
    assert translate_hook(config, raw) == []


def test_a_non_dict_payload_is_survivable(config: Config) -> None:
    assert translate_hook(config, "not a payload") == []  # type: ignore[arg-type]
    assert identity_from_payload(None) is None  # type: ignore[arg-type]


def test_a_real_shaped_payload_carries_no_time_and_so_needs_one_supplied(config: Config) -> None:
    """The hazard the ``now`` parameter introduces, pinned deliberately.

    ``conftest.CLAUDE_EDIT_PAYLOAD`` is the principal's canonical shape and it has no
    timestamp, because real Claude hook payloads do not have one either. So with no wall
    clock, every un-enriched payload translates to nothing unless the caller passes ``now``.
    That is correct and it is silent, which is why it is asserted here rather than assumed.
    """
    assert translate_hook(config, CLAUDE_EDIT_PAYLOAD) == []
    (event,) = translate_hook(config, CLAUDE_EDIT_PAYLOAD, now=T0)
    assert event.kind is EventKind.WRITE_INTENT
    assert event.at == T0

    (enriched_event,) = translate_hook(config, enrich_payload(CLAUDE_EDIT_PAYLOAD))
    assert enriched_event.kind is EventKind.WRITE_INTENT


# --------------------------------------------------------------- the store's own decoders


def real_tree(tmp_path: Path) -> Path:
    root = tmp_path / "web-api"
    (root / "src").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "src" / "auth.ts").write_text("export function validateToken() {}\n", encoding="utf-8")
    return root


def test_an_observe_event_decodes_with_the_stores_own_codec(config: Config, tmp_path: Path) -> None:
    """The contract that fails silently. A payload the store cannot decode is skipped rather
    than raised on, so a bare path string where a Resource belongs would land every read in
    the log and produce no dependency, with no error anywhere."""
    from sincelast.core.state import decode_observation
    from sincelast.identity import content_revision

    root = real_tree(tmp_path)
    target = root / "src" / "auth.ts"
    raw = {
        "session_id": "sess-claude-1",
        "cwd": str(root),
        "hook_event_name": "PostToolUse",
        "tool_name": "Read",
        "tool_use_id": "toolu_real_1",
        "tool_input": {"file_path": str(target)},
    }
    (event,) = translate_hook(config, enrich_payload(raw))
    observation = decode_observation(event.payload)

    assert observation is not None, "an observe payload the store rejects is a read that vanished"
    assert observation.resource.path == "src/auth.ts"
    assert observation.resource.repo_root == path_key(root)
    assert observation.revision.value == content_revision(target.read_bytes())
    assert observation.kind is ObservationKind.READ
    assert observation.source is Source.HOOK
    assert observation.tool_use_id == "toolu_real_1"
    assert observation.agent.key == "claude:sess-claude-1:-"


def test_a_write_intent_event_decodes_with_the_stores_own_codec(
    config: Config, tmp_path: Path
) -> None:
    from sincelast.core.state import decode_write_intent

    root = real_tree(tmp_path)
    raw = {
        "session_id": "sess-claude-1",
        "cwd": str(root),
        "hook_event_name": "PreToolUse",
        "tool_name": "Edit",
        "tool_use_id": "toolu_real_2",
        "tool_input": {
            "file_path": str(root / "src" / "auth.ts"),
            "old_string": "a",
            "new_string": "b",
        },
    }
    (event,) = translate_hook(config, enrich_payload(raw))
    intent = decode_write_intent(event.payload)

    assert intent is not None
    assert intent.resource.path == "src/auth.ts"
    assert intent.ttl_s == config.write_intent_ttl_s
    assert intent.source is Source.DECLARED
    assert intent.is_live(intent.at)


def test_a_session_event_carries_the_identity_the_store_reads(config: Config) -> None:
    from sincelast.core.state import decode_identity

    (event,) = translate_hook(config, payload("claude_session_start"))
    identity = decode_identity(event.payload.get("agent"))
    assert identity is not None
    assert identity.key == "claude:sess-claude-1:-"


@pytest.mark.parametrize(
    ("fixture", "decoder"),
    [
        ("claude_post_read", "decode_observation"),
        ("claude_subagent_read", "decode_observation"),
        ("claude_pre_edit", "decode_write_intent"),
        ("claude_pre_notebook_edit", "decode_write_intent"),
    ],
)
def test_every_strict_payload_fixture_decodes(config: Config, fixture: str, decoder: str) -> None:
    import sincelast.core.state as state

    for event in translate_hook(config, payload(fixture)):
        assert getattr(state, decoder)(event.payload) is not None, fixture


def test_a_subagents_observation_decodes_as_a_separate_agent(config: Config) -> None:
    from sincelast.core.state import decode_observation

    (parent,) = translate_hook(config, payload("claude_post_read"))
    (child,) = translate_hook(config, payload("claude_subagent_read"))
    parent_obs = decode_observation(parent.payload)
    child_obs = decode_observation(child.payload)
    assert parent_obs is not None and child_obs is not None
    assert parent_obs.agent.key != child_obs.agent.key
    assert child_obs.agent.agent_id == "agent-77"


def test_one_tool_use_id_produces_two_keys_the_store_will_not_collapse(config: Config) -> None:
    (intent,) = translate_hook(config, payload("claude_pre_edit"))
    (change,) = translate_hook(config, payload("claude_post_edit"))
    assert intent.idempotency_key == "write_intent:toolu_edit_1"
    assert change.idempotency_key == "change:toolu_edit_1"


def test_a_file_matched_twice_is_one_observation(config: Config) -> None:
    """A file listed twice by one search is one read. The store would keep the first and
    return both, so nothing breaks -- but summarise_events would report an observation that
    never landed, and that count is what tells doctor whether reads are being captured."""
    raw = payload("claude_post_grep")
    raw["tool_response"]["filenames"] = [
        f"{REPO}/src/auth.ts",
        f"{REPO}/src/auth.ts",
        f"{REPO}/src/cache.ts",
    ]
    events = translate_hook(config, raw)
    assert [e.payload["resource"]["path"] for e in events] == ["src/auth.ts", "src/cache.ts"]


@pytest.mark.parametrize(
    "fixture",
    [
        "claude_post_read",
        "claude_post_grep",
        "claude_pre_edit",
        "claude_post_edit",
        "claude_pre_bash_secret",
        "claude_session_start",
        "claude_subagent_read",
        "claude_file_changed",
        "claude_user_prompt_submit",
    ],
)
def test_no_payload_emits_two_events_under_one_key(config: Config, fixture: str) -> None:
    """The generalised rule: kind is the floor, not the whole rule. Any two events that can
    both exist for one tool_use_id need distinct keys, and a duplicate key hands back the
    FIRST row stored -- so ordering decides which one wins, not recency."""
    events = translate_hook(config, payload(fixture))
    keys = [event.idempotency_key for event in events]
    assert len(keys) == len(set(keys)), f"{fixture} emitted a duplicate key: {keys}"


def test_one_search_matching_two_worktrees_keeps_both(config: Config) -> None:
    """The lossy collision shape: two different resources under one key.

    A Grep can match `src/auth.ts` in the primary checkout and in a worktree. They share a
    repo-relative path and are not the same file. Keyed on the path alone they collide, and
    a duplicate key keeps whichever the store saw first -- so the second read is gone, with
    `append` still reporting success for both. Exactly the setup this project exists for.
    """
    raw = payload("claude_post_grep")
    raw["repo_roots"] = [WORKTREE, REPO]
    raw["tool_response"]["filenames"] = [f"{REPO}/src/auth.ts", f"{WORKTREE}/src/auth.ts"]
    raw["revisions"] = {
        f"{REPO}/src/auth.ts": {"value": "sha256:" + "a" * 64, "kind": "content"},
        f"{WORKTREE}/src/auth.ts": {"value": "sha256:" + "b" * 64, "kind": "content"},
    }
    events = translate_hook(config, raw)

    assert len(events) == 2
    assert {e.repo_root for e in events} == {path_key(REPO), path_key(WORKTREE)}
    assert len({e.idempotency_key for e in events}) == 2, "one key here silently loses a read"


# --------------------------------------------------------------- the composed entry point


def test_capture_enriches_and_translates_so_a_caller_cannot_forget(
    config: Config, tmp_path: Path
) -> None:
    """What a hook entry point should call. No manual enrichment, no ordering to get wrong."""
    from sincelast.core.state import decode_observation
    from sincelast.identity import content_revision
    from sincelast.providers import capture

    root = real_tree(tmp_path)
    target = root / "src" / "auth.ts"
    raw = {
        "session_id": "sess-claude-1",
        "cwd": str(root),
        "hook_event_name": "PostToolUse",
        "tool_name": "Read",
        "tool_use_id": "toolu_capture_1",
        "tool_input": {"file_path": str(target)},
    }
    (event,) = capture(config, raw)
    observation = decode_observation(event.payload)

    assert observation is not None, "capture must produce a dependency with no help"
    assert observation.revision.value == content_revision(target.read_bytes())
    assert observation.resource.path == "src/auth.ts"


def test_capture_needs_no_timestamp_because_it_stamps_one(config: Config, tmp_path: Path) -> None:
    from sincelast.providers import capture

    root = real_tree(tmp_path)
    raw = {
        "session_id": "sess-claude-1",
        "cwd": str(root),
        "hook_event_name": "PreToolUse",
        "tool_name": "Edit",
        "tool_use_id": "toolu_capture_2",
        "tool_input": {"file_path": str(root / "src" / "auth.ts")},
    }
    assert translate_hook(config, raw) == [], "the bare pure call has no time to work from"
    (event,) = capture(config, raw)
    assert event.kind is EventKind.WRITE_INTENT
    assert event.at.tzinfo is not None


def test_capture_does_not_mutate_the_payload(config: Config, tmp_path: Path) -> None:
    from sincelast.providers import capture

    root = real_tree(tmp_path)
    raw = {
        "session_id": "sess-claude-1",
        "cwd": str(root),
        "hook_event_name": "PostToolUse",
        "tool_name": "Read",
        "tool_use_id": "toolu_capture_3",
        "tool_input": {"file_path": str(root / "src" / "auth.ts")},
    }
    capture(config, raw)
    assert "revisions" not in raw
    assert "timestamp" not in raw


def test_translate_hook_stays_pure_and_never_reads_the_disk(config: Config, tmp_path: Path) -> None:
    """The boundary that makes the rest of this file reproducible.

    If translate_hook enriched internally, this same payload would yield a revision, a
    different event and a different idempotency key on a machine where the path exists --
    so the suite's determinism would be an accident of the test environment rather than a
    property of the function.
    """
    root = real_tree(tmp_path)
    raw = {
        "session_id": "sess-claude-1",
        "cwd": str(root),
        "hook_event_name": "PostToolUse",
        "tool_name": "Read",
        "tool_use_id": "toolu_pure_1",
        "tool_input": {"file_path": str(root / "src" / "auth.ts")},
        "timestamp": "2026-09-03T12:00:00Z",
    }
    (event,) = translate_hook(config, raw)
    assert event.payload["revision"] is None, "the file is right there and must not be read"
    assert event.idempotency_key.endswith(":norev")


def test_the_documented_entry_points_are_exported() -> None:
    """Agent 5 reached enrich_payload through getattr with a fallback. A getattr fallback
    turns a rename into a runtime failure inside a hook path that exits 0 on any error, so
    reads would simply stop being captured with nothing raised anywhere."""
    from sincelast import providers

    for name in ("capture", "enrich_payload", "translate_hook", "verify_hooks", "install_plan"):
        assert name in providers.__all__, name
        assert callable(getattr(providers, name)), name


def test_the_event_root_and_the_resource_root_never_disagree(config: Config) -> None:
    """A cross-layer invariant that became load-bearing in the store.

    The store denormalises `resource_root` from `payload["resource"]["repo_root"]` and keys
    `observations()` and both compaction rules on it, while `Event.repo_root` names the tree
    the event is filed under. When those two disagree, a read in one tree can be returned as
    a dependency of another, and compaction can delete a live dependency it grouped wrongly.
    They agree here by construction -- both come from the resolved target -- and this holds
    that, including for a write whose target is in a different tree from the session's cwd.
    """
    for name in sorted(p.stem for p in FIXTURES.glob("*.json")):
        for event in translate_hook(config, payload(name)):
            resource = event.payload.get("resource")
            if isinstance(resource, dict):
                assert resource["repo_root"] == event.repo_root, name


def test_a_cross_worktree_write_names_the_worktree_on_both(config: Config) -> None:
    (event,) = translate_hook(config, payload("claude_write_other_worktree"))
    assert event.repo_root == path_key(WORKTREE)
    assert event.payload["resource"]["repo_root"] == path_key(WORKTREE)
    assert path_key(REPO) not in (event.repo_root, event.payload["resource"]["repo_root"])


def test_a_shell_read_from_a_subfolder_may_reach_the_whole_repository(
    config: Config, tmp_path: Path
) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / "web").mkdir()
    base = {"session_id": "s", "cwd": str(tmp_path / "web"), "hook_event_name": "PreToolUse"}
    for command, seen in (("cat ../a.py", ["cat"]), ("cat ../../a.py", [])):
        call = {**base, "tool_name": "Bash", "tool_use_id": "t", "tool_input": {"command": command}}
        events = translate_hook(config, enrich_payload(call))
        assert [e.payload["detail"] for e in events] == seen


def test_a_git_bash_path_is_read_as_a_windows_path() -> None:
    from sincelast.providers.shellread import _from_git_bash

    assert _from_git_bash("/c/shop/a.py") == "c:/shop/a.py"
    assert _from_git_bash("/c") == "c:/"
    assert _from_git_bash("/tmp/o") == "/tmp/o"
