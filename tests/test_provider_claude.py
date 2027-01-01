"""Claude adapter: identity, registration, enrichment, redaction.

The identity tests are the load-bearing ones. A subagent's hook payload carries its
*parent's* ``session_id``, so anything keyed on session alone merges a parent with its own
children -- and then tells a parent that its own subagent invalidated its reads.

The redaction vectors below are synthetic and inert. They are shaped like credentials on
purpose: a redactor tested only against strings that do not look like secrets proves nothing.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from conftest import CLAUDE_READ_PAYLOAD, CLAUDE_SUBAGENT_PAYLOAD, REPO
from sincelast.config import Config
from sincelast.errors import ContractError
from sincelast.identity import content_revision, path_key
from sincelast.providers import capabilities, identity_from_payload
from sincelast.providers import claude as claude_provider
from sincelast.providers.claude import (
    POST_WRITE_TOOLS,
    PROVIDER,
    discover_repo_root,
    enrich_payload,
    registrations,
    revision_of,
)
from sincelast.providers.hookspec import (
    READ_TOOLS,
    WRITE_TOOLS,
    Capability,
    HookRegistration,
    pre_tool_use_output,
    redact_secrets,
    settings_fragment,
)

FIXTURES = Path(__file__).parent / "fixtures" / "hooks"


def payload(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture
def config() -> Config:
    return Config()


# --------------------------------------------------------------- identity


def test_identity_from_a_read_payload() -> None:
    identity = identity_from_payload(CLAUDE_READ_PAYLOAD)
    assert identity is not None
    assert identity.provider == PROVIDER
    assert identity.session_id == "sess-claude-1"
    assert identity.agent_id is None
    assert identity.key == "claude:sess-claude-1:-"


def test_agent_id_is_carried_and_separates_a_subagent_from_its_parent() -> None:
    parent = identity_from_payload(CLAUDE_READ_PAYLOAD)
    child = identity_from_payload(CLAUDE_SUBAGENT_PAYLOAD)
    assert parent is not None and child is not None
    assert child.session_id == parent.session_id
    assert child.agent_id == "agent-77"
    assert child.agent_type == "general-purpose"
    assert child.key != parent.key
    assert "[general-purpose]" in child.display


def test_a_blank_agent_id_is_a_parent_not_a_nameless_child() -> None:
    identity = identity_from_payload(CLAUDE_READ_PAYLOAD | {"agent_id": "   "})
    assert identity is not None
    assert identity.agent_id is None


def test_numeric_ids_from_json_are_accepted() -> None:
    identity = identity_from_payload({"session_id": 7, "agent_id": 12})
    assert identity is not None
    assert (identity.session_id, identity.agent_id) == ("7", "12")


def test_no_session_id_means_no_identity() -> None:
    assert identity_from_payload({"cwd": REPO}) is None
    assert identity_from_payload({"session_id": ""}) is None
    assert identity_from_payload({"session_id": None}) is None
    assert identity_from_payload({"session_id": True}) is None


def test_liveness_fields_stay_unknown_unless_a_caller_supplies_them() -> None:
    bare = identity_from_payload(CLAUDE_READ_PAYLOAD)
    enriched = identity_from_payload(CLAUDE_READ_PAYLOAD | {"pid": 4242, "create_time": 1788.0})
    assert bare is not None and enriched is not None
    assert (bare.pid, bare.create_time) == (None, None)
    assert (enriched.pid, enriched.create_time) == (4242, 1788.0)


# --------------------------------------------------------------- registration


def test_no_registration_is_ever_a_wildcard(config: Config) -> None:
    for reg in registrations(config, include_optional=True):
        assert reg.matcher not in {"*", ".*", "**", ""}
    rendered = json.dumps(settings_fragment(registrations(config, include_optional=True)))
    assert '"*"' not in rendered


def test_tool_matchers_name_their_tools_explicitly(config: Config) -> None:
    by_event = {reg.event: reg for reg in registrations(config) if reg.matcher}
    post = by_event["PostToolUse"].matcher
    pre = by_event["PreToolUse"].matcher
    assert post is not None and pre is not None
    assert set(post.split("|")) == {*READ_TOOLS, *POST_WRITE_TOOLS}
    assert set(pre.split("|")) == {*WRITE_TOOLS, "Bash"}


def test_a_wildcard_matcher_is_refused_at_construction() -> None:
    for bad in ("*", ".*", "**", ""):
        with pytest.raises(ContractError):
            HookRegistration(event="PostToolUse", command="sincelast hook", matcher=bad)


def test_prompt_capture_is_not_registered_when_it_is_switched_off(config: Config) -> None:
    on = {reg.event for reg in registrations(config)}
    off = {reg.event for reg in registrations(dataclasses.replace(config, capture_task_text=False))}
    assert "UserPromptSubmit" in on
    assert "UserPromptSubmit" not in off


def test_speculative_hooks_are_optional_and_marked(config: Config) -> None:
    default = registrations(config)
    extended = registrations(config, include_optional=True)
    assert all(not reg.optional for reg in default)
    optional = {reg.event for reg in extended if reg.optional}
    assert {"PostToolBatch", "FileChanged", "CwdChanged", "WorktreeCreate"} == optional
    assert len(extended) > len(default)


def test_every_registration_explains_itself(config: Config) -> None:
    assert all(reg.why.strip() for reg in registrations(config, include_optional=True))


def test_the_settings_fragment_groups_entries_by_event(config: Config) -> None:
    fragment = settings_fragment(registrations(config))
    assert set(fragment) == {"hooks"}
    entry = fragment["hooks"]["PostToolUse"][0]
    assert entry["hooks"][0]["command"] == "sincelast hook"
    assert entry["hooks"][0]["timeout"] == 5
    assert "matcher" not in fragment["hooks"]["Stop"][0], "a non-tool event takes no matcher"


# --------------------------------------------------------------- injection


def test_pre_tool_use_can_inject_context_and_decides_nothing_by_default() -> None:
    out = pre_tool_use_output(additional_context="src/auth.ts changed under you")
    specific = out["hookSpecificOutput"]
    assert specific["hookEventName"] == "PreToolUse"
    assert "permissionDecision" not in specific, "allow would skip the user's own question"
    assert specific["additionalContext"] == "src/auth.ts changed under you"


def test_an_unknown_permission_decision_is_refused() -> None:
    with pytest.raises(ContractError):
        pre_tool_use_output(permission_decision="block")


# --------------------------------------------------------------- enrichment


def test_files_go_by_the_repository_not_by_the_folder_of_the_agent(tmp_path: Path) -> None:
    main, tree = tmp_path / "web-api", tmp_path / "web-api" / ".worktrees" / "fix"
    for root in (main, tree):
        (root / "src").mkdir(parents=True)
        (root / ".git").mkdir()
        (root / "src" / "a.ts").write_text("x")

    def filed(cwd: Path, target: Path) -> list[str]:
        payload = {"cwd": str(cwd), "tool_name": "Read", "tool_input": {"file_path": str(target)}}
        roots = enrich_payload(payload)["repo_roots"]
        return [path_key(root) for root in roots if target.is_relative_to(root)]

    assert filed(main / "src", main / "src" / "a.ts") == [path_key(main)]
    assert filed(tree / "src", tree / "src" / "a.ts") == [path_key(tree)]
    assert filed(tree / "src", main / "src" / "a.ts") == [path_key(main)]
    # from a folder beside it, the worktree's own root is known and comes first
    assert max(filed(main / "src", tree / "src" / "a.ts"), key=len) == path_key(tree)


def test_discover_repo_root_walks_up_to_the_git_directory(tmp_path: Path) -> None:
    root = tmp_path / "web-api"
    (root / ".git").mkdir(parents=True)
    nested = root / "src" / "auth"
    nested.mkdir(parents=True)
    assert discover_repo_root(str(nested / "token.ts")) == path_key(root)
    assert discover_repo_root(str(tmp_path)) is None


def test_enrichment_finds_the_root_of_a_write_into_another_tree(tmp_path: Path) -> None:
    primary = tmp_path / "web-api"
    worktree = tmp_path / "worktrees" / "feature-x"
    for tree in (primary, worktree):
        (tree / ".git").mkdir(parents=True)
        (tree / "src").mkdir()

    raw = {
        "session_id": "sess-claude-9",
        "cwd": str(primary),
        "hook_event_name": "PreToolUse",
        "tool_name": "Write",
        "tool_use_id": "toolu_w",
        "tool_input": {"file_path": str(worktree / "src" / "auth.ts")},
    }
    enriched = enrich_payload(raw)
    assert path_key(worktree) in enriched["repo_roots"]
    assert "timestamp" in enriched
    assert "repo_roots" not in raw, "enrichment must not mutate the payload it was given"


def test_enrichment_keeps_a_timestamp_the_payload_already_had() -> None:
    enriched = enrich_payload(payload("claude_post_read"))
    assert enriched["timestamp"] == "2026-09-03T12:00:00Z"


# --------------------------------------------------------------- redaction

_FAKE_AWS_KEY_ID = "AKIA" + "IOSFODNN7EXAMPLE"
_FAKE_AWS_SECRET = "wJalrXUtnFEMI" + "abcdEFGHIjkLMNoPQRst"
_FAKE_GH_TOKEN = "ghp_" + "abcdefghijklmnopqrstuvwxyz0123"
_FAKE_SK = "sk-" + "abcdefghijklmnopqrstuvwxyz"
_FAKE_JWT = "eyJhbGciOi" + ".eyJzdWIiOiIx." + "SflKxwRJSMeKK"


@pytest.mark.parametrize(
    ("raw", "leaked"),
    [
        ("psql postgres://svc:hunter2@db.internal.invalid/app", "hunter2"),
        (f"export AWS_SECRET_ACCESS_KEY={_FAKE_AWS_SECRET}", _FAKE_AWS_SECRET),
        ("curl -H 'Authorization: Bearer abc123XYZ789tokenvalue'", "abc123XYZ789tokenvalue"),
        ("deploy --password=s3cr3tvalue", "s3cr3tvalue"),
        (f"gh auth login --token {_FAKE_GH_TOKEN}", _FAKE_GH_TOKEN),
        (f"api_key: {_FAKE_SK}", _FAKE_SK),
        (f"aws configure set id {_FAKE_AWS_KEY_ID}", _FAKE_AWS_KEY_ID),
        (f"auth={_FAKE_JWT}", _FAKE_JWT),
    ],
    ids=["url-userinfo", "env-secret", "bearer", "flag", "gh-token", "api-key", "key-id", "jwt"],
)
def test_credentials_never_survive_into_a_record(raw: str, leaked: str) -> None:
    cleaned = redact_secrets(raw)
    assert leaked not in cleaned
    assert "[REDACTED]" in cleaned


def test_redaction_leaves_ordinary_commands_alone() -> None:
    for benign in ("git status", "npm run test:ci", "rg validateToken src/", ""):
        assert redact_secrets(benign) == benign


# --------------------------------------------------------------- capabilities


def test_capabilities_state_codex_reads_as_unavailable() -> None:
    by_provider = {cap.provider: cap for cap in capabilities()}
    assert by_provider["claude"].reads is Capability.HOOK
    assert by_provider["codex"].reads is Capability.UNAVAILABLE
    assert by_provider["codex"].writes is Capability.GIT
    assert by_provider["codex"].read_only_peer is True
    assert by_provider["claude"].read_only_peer is False


# --------------------------------------------------------------- revision capture


def test_enrichment_captures_the_revision_of_the_file_that_was_read(tmp_path: Path) -> None:
    """Without this the read is dropped: an observation with no revision cannot answer
    *has it changed since*, and the store's decoder rejects it outright."""
    target = tmp_path / "auth.ts"
    target.write_text("export function validateToken() {}\n", encoding="utf-8")
    raw = {
        "session_id": "sess-claude-1",
        "cwd": str(tmp_path),
        "hook_event_name": "PostToolUse",
        "tool_name": "Read",
        "tool_input": {"file_path": str(target)},
    }
    enriched = enrich_payload(raw)
    assert enriched["revisions"][str(target)] == {
        "value": content_revision(target.read_bytes()),
        "kind": "content",
    }


def test_enrichment_hashes_search_matches_up_to_the_cap(tmp_path: Path) -> None:
    matched = []
    for i in range(60):
        path = tmp_path / f"mod{i}.ts"
        path.write_text(f"export const n = {i};\n", encoding="utf-8")
        matched.append(str(path))
    raw = {
        "session_id": "sess-claude-1",
        "cwd": str(tmp_path),
        "hook_event_name": "PostToolUse",
        "tool_name": "Grep",
        "tool_input": {"pattern": "n"},
        "tool_response": {"filenames": matched},
    }
    assert len(enrich_payload(raw)["revisions"]) == 50


def test_a_revision_is_never_synthesised_for_a_file_that_is_not_there(tmp_path: Path) -> None:
    assert revision_of(str(tmp_path / "absent.ts")) is None
    assert revision_of(str(tmp_path)) is None, "a directory has no content revision"


def test_a_file_too_large_to_hash_is_skipped_rather_than_stalling_the_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claude_provider, "MAX_HASH_BYTES", 8)
    small = tmp_path / "small.ts"
    small.write_text("abc", encoding="utf-8")
    large = tmp_path / "large.ts"
    large.write_text("x" * 64, encoding="utf-8")
    assert revision_of(str(small)) is not None
    assert revision_of(str(large)) is None


def test_enrichment_of_an_uninterpretable_payload_is_harmless() -> None:
    assert "revisions" not in enrich_payload({"session_id": "sess-x"})
