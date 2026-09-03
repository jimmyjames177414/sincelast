"""Shared fixtures. Principal-owned.

Builders first: every model type has one with defaults that produce a valid object, so a
contract change breaks one file instead of five. Real git repositories second, because a
tool whose job is detecting change in a working tree cannot be tested against mocks.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from sincelast.events import Event, EventKind
from sincelast.identity import AgentIdentity, content_revision
from sincelast.model import (
    ActionKind,
    Change,
    CoherenceCheck,
    Conflict,
    ConflictKind,
    Decision,
    Invalidation,
    Lease,
    Observation,
    ObservationKind,
    Relevance,
    RelevanceSignal,
    Resource,
    Revision,
    Source,
    WriteIntent,
)

T0 = datetime(2026, 9, 3, 12, 0, 0, tzinfo=timezone.utc)
REPO = "/home/dev/src/web-api"


def make_agent(
    session_id: str = "sess-claude-1",
    *,
    provider: str = "claude",
    pid: int | None = 4242,
    create_time: float | None = 1_788_000_000.0,
    agent_id: str | None = None,
    agent_type: str | None = None,
    label: str | None = None,
) -> AgentIdentity:
    """A generic agent identity.

    **Hazard:** the default ``pid``/``create_time`` describe a process that exists on no
    machine, so any code that consults liveness will correctly conclude this agent is dead
    and discard its write intents and leases. That is fine for tests about classification,
    and wrong for tests about collisions or lease contention -- those pass for the wrong
    reason. Use :func:`make_live_agent` there, or pass ``pid=None`` for the honest
    "liveness unverifiable" case, which is what a background session actually is.
    """
    return AgentIdentity(
        provider=provider,
        session_id=session_id,
        pid=pid,
        create_time=create_time,
        agent_id=agent_id,
        agent_type=agent_type,
        label=label,
    )


def make_live_agent(session_id: str = "sess-claude-live", **kw: object) -> AgentIdentity:
    """An agent backed by a process that is genuinely running: this one.

    ``make_agent`` defaults to ``pid=4242`` with a fixed ``create_time`` -- a process that
    exists on no machine -- so every liveness-consulting path correctly concludes that agent
    is dead and silently discards its write intents and leases. Tests built on it then pass
    for the wrong reason. The default was left alone deliberately: changing it broke 26
    tests across several files, and those belong to the layers that wrote them.

    Use this builder whenever a test needs a claim that must survive a liveness check, or
    pass ``pid=None`` for the honest "liveness unverifiable" case -- which is what a Claude
    background session actually is, since those expose no pid at all.
    """
    import os

    import psutil

    proc = psutil.Process(os.getpid())
    return make_agent(session_id, pid=proc.pid, create_time=proc.create_time(), **kw)  # type: ignore[arg-type]


def make_resource(path: str = "src/auth.ts", *, repo_root: str = REPO) -> Resource:
    return Resource(repo_root=repo_root, path=path)


def make_revision(body: str = "v1") -> Revision:
    return Revision(value=content_revision(body.encode()), kind="content")


def make_observation(
    agent: AgentIdentity | None = None,
    resource: Resource | None = None,
    revision: Revision | None = None,
    *,
    at: datetime = T0,
    kind: ObservationKind = ObservationKind.READ,
    source: Source = Source.HOOK,
    tool_use_id: str | None = "toolu_1",
) -> Observation:
    return Observation(
        agent=agent or make_agent(),
        resource=resource or make_resource(),
        revision=revision or make_revision("v1"),
        at=at,
        kind=kind,
        source=source,
        tool_use_id=tool_use_id,
    )


def make_change(
    resource: Resource | None = None,
    *,
    before: Revision | None = None,
    after: Revision | None = None,
    at: datetime | None = None,
    by: AgentIdentity | None = None,
    source: Source = Source.GIT,
) -> Change:
    return Change(
        resource=resource or make_resource(),
        before=before if before is not None else make_revision("v1"),
        after=after if after is not None else make_revision("v2"),
        at=at or (T0 + timedelta(minutes=5)),
        by=by,
        source=source,
    )


def make_write_intent(
    agent: AgentIdentity | None = None,
    resource: Resource | None = None,
    *,
    at: datetime = T0,
    ttl_s: float = 900.0,
) -> WriteIntent:
    return WriteIntent(
        agent=agent or make_agent(), resource=resource or make_resource(), at=at, ttl_s=ttl_s
    )


def make_invalidation(
    *,
    agent: AgentIdentity | None = None,
    resource: Resource | None = None,
    relevance: Relevance = Relevance.HIGH,
    signal: RelevanceSignal = RelevanceSignal.SAME_RESOURCE,
    reason: str = "you read this file at v1 and a peer changed it to v2",
) -> Invalidation:
    res = resource or make_resource()
    return Invalidation(
        agent=agent or make_agent(),
        resource=res,
        observed=make_revision("v1"),
        current=make_revision("v2"),
        change=make_change(res),
        relevance=relevance,
        signal=signal,
        reason=reason,
    )


def make_decision(
    text: str = "Do not cache refresh tokens.",
    *,
    scope: Sequence[str] = ("src/auth/**",),
    agent: AgentIdentity | None = None,
    at: datetime = T0,
    evidence: Sequence[str] = ("tests/auth/rotation.test.ts",),
) -> Decision:
    return Decision(
        id="dec-1",
        text=text,
        scope=tuple(scope),
        author=agent or make_agent(),
        at=at,
        evidence=tuple(evidence),
    )


def make_lease(
    resource: str = "db-migration",
    *,
    agent: AgentIdentity | None = None,
    at: datetime = T0,
    ttl_s: float = 600.0,
    token: int = 1,
) -> Lease:
    return Lease(
        resource=resource, owner=agent or make_agent(), token=token, acquired_at=at, ttl_s=ttl_s
    )


def make_conflict(
    kind: ConflictKind = ConflictKind.WRITE_COLLISION,
    *,
    relevance: Relevance = Relevance.HIGH,
    summary: str = "two agents intend to write src/auth.ts",
    reason: str = "both intents are live and name the same resource",
    subjects: Sequence[str] = ("src/auth.ts",),
) -> Conflict:
    return Conflict(
        kind=kind,
        relevance=relevance,
        summary=summary,
        reason=reason,
        subjects=tuple(subjects),
    )


def make_check(
    *,
    agent: AgentIdentity | None = None,
    action: ActionKind = ActionKind.EDIT,
    invalidations: Sequence[Invalidation] = (),
    conflicts: Sequence[Conflict] = (),
    suppressed: int = 0,
    degraded: Sequence[str] = (),
    at: datetime = T0,
) -> CoherenceCheck:
    return CoherenceCheck(
        agent=agent or make_agent(),
        action=action,
        at=at,
        invalidations=tuple(invalidations),
        conflicts=tuple(conflicts),
        suppressed=suppressed,
        degraded=tuple(degraded),
    )


def make_event(
    kind: EventKind = EventKind.OBSERVE,
    *,
    at: datetime = T0,
    agent_key: str = "claude:sess-claude-1:-",
    repo_root: str = REPO,
    payload: dict[str, object] | None = None,
    idempotency_key: str = "toolu_1",
) -> Event:
    return Event(
        kind=kind,
        at=at,
        agent_key=agent_key,
        repo_root=repo_root,
        payload=payload or {},
        idempotency_key=idempotency_key,
    )


# ------------------------------------------------------------ hook payload fixtures

CLAUDE_READ_PAYLOAD = {
    "session_id": "sess-claude-1",
    "transcript_path": "/home/dev/.claude/projects/-home-dev-src-web-api/sess.jsonl",
    "cwd": REPO,
    "permission_mode": "default",
    "hook_event_name": "PostToolUse",
    "tool_name": "Read",
    "tool_use_id": "toolu_read_1",
    "tool_input": {"file_path": f"{REPO}/src/auth.ts"},
    "tool_response": {"type": "text"},
}

CLAUDE_EDIT_PAYLOAD = {
    "session_id": "sess-claude-1",
    "cwd": REPO,
    "hook_event_name": "PreToolUse",
    "tool_name": "Edit",
    "tool_use_id": "toolu_edit_1",
    "tool_input": {"file_path": f"{REPO}/src/auth.ts", "old_string": "a", "new_string": "b"},
}

# A subagent repeats its PARENT's session_id. Keyed on session alone, a parent and its own
# child become one agent -- and the parent is then told its own subagent invalidated it.
CLAUDE_SUBAGENT_PAYLOAD = {
    "session_id": "sess-claude-1",
    "agent_id": "agent-77",
    "agent_type": "general-purpose",
    "cwd": REPO,
    "hook_event_name": "PostToolUse",
    "tool_name": "Read",
    "tool_use_id": "toolu_read_sub",
    "tool_input": {"file_path": f"{REPO}/src/auth.ts"},
}


# ------------------------------------------------------------ real git fixtures

GIT = shutil.which("git")
requires_git = pytest.mark.skipif(GIT is None, reason="git not installed")


def _git(cwd: Path, *args: str) -> str:
    assert GIT is not None
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "HOME": str(cwd),
        "PATH": "/usr/bin:/bin:/usr/local/bin",
    }
    return subprocess.run(
        [GIT, *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    """A real repository: two source files, one commit on ``main``."""
    root = tmp_path / "web-api"
    (root / "src").mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    (root / "src" / "auth.ts").write_text("export function validateToken() { return true; }\n")
    (root / "src" / "cache.ts").write_text("export const cache = new Map();\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "initial")
    return root


@pytest.fixture
def git_helper() -> object:
    """Expose the raw git runner so a test can make a peer change mid-test."""
    return _git


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    d = tmp_path / "state"
    d.mkdir()
    return d


__all__ = [
    "CLAUDE_EDIT_PAYLOAD",
    "CLAUDE_READ_PAYLOAD",
    "CLAUDE_SUBAGENT_PAYLOAD",
    "REPO",
    "T0",
    "make_agent",
    "make_change",
    "make_check",
    "make_conflict",
    "make_decision",
    "make_event",
    "make_invalidation",
    "make_lease",
    "make_live_agent",
    "make_observation",
    "make_resource",
    "make_revision",
    "make_write_intent",
    "requires_git",
]
