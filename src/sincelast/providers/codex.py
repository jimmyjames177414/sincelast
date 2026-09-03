"""Codex adapter. A write-only peer, and this module's main job is to say so.

Codex publishes no hook surface and no live tool-call stream. Its subcommands -- ``exec``,
``app-server``, ``resume``, ``exec-server``, ``review``, ``login``, ``mcp``, ``mcp-server``,
``doctor`` -- include nothing that lists or streams tool calls as they happen. There is
therefore **no way to observe what a Codex session read**, and no amount of adapter work
changes that.

What it does leave behind is ``$CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl``, whose first
record is a ``session_meta`` carrying the session id, cwd, start time and branch. That is
enough to attribute a *change* found in git to a named peer, which is the whole of what this
module provides.

The asymmetry is the product's honesty test: sincelast can tell Claude that Codex changed a
file it read, and can never tell Codex that Claude did. ``CAPABILITIES`` states it, the
capability table renders it, and ``observe_reads`` raises rather than returning an empty list
that a caller could mistake for "nothing was read".
"""

from __future__ import annotations

import dataclasses
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..errors import ProviderUnsupported
from ..identity import AgentIdentity, path_key
from .hookspec import CODEX_CAPABILITIES, Capability, ProviderCapabilities, parse_timestamp

__all__ = [
    "CAPABILITIES",
    "PROVIDER",
    "CodexSession",
    "codex_home",
    "codex_sessions",
    "observe_reads",
]

PROVIDER = "codex"
CAPABILITIES: ProviderCapabilities = CODEX_CAPABILITIES

META_SCAN_LINES = 32
"""``session_meta`` is the first record and ``turn_context.model`` lands around line 7. A
rollout file is an append-only transcript that can reach megabytes; only the head is read."""

MAX_LINE_BYTES = 1_000_000

_ID_KEYS = ("session_id", "sessionId", "id", "uuid", "conversation_id")
_CWD_KEYS = ("cwd", "workdir", "working_directory", "workingDirectory")
_TIME_KEYS = ("timestamp", "started_at", "startedAt", "time", "created_at")
_VERSION_KEYS = ("cli_version", "cliVersion", "version")
_PROVIDER_KEYS = ("model_provider", "modelProvider", "provider")
_MODEL_KEYS = ("model", "model_id", "modelId")


@dataclasses.dataclass(frozen=True)
class CodexSession:
    """One Codex session, as much as its rollout file admits.

    ``identity.pid`` and ``identity.create_time`` stay ``None``: the rollout records when the
    session *started*, which is not the process create_time that makes a pid reuse-safe.
    Putting the one in the other's field would turn an unknown into a confident wrong answer.
    """

    identity: AgentIdentity
    cwd: str | None
    started_at: datetime | None
    rollout_path: str
    model: str | None = None
    cli_version: str | None = None
    model_provider: str | None = None
    branch: str | None = None

    @property
    def reads(self) -> Capability:
        return CAPABILITIES.reads

    def to_json(self) -> dict[str, Any]:
        return {
            "identity": self.identity.to_json(),
            "cwd": self.cwd,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "rollout_path": self.rollout_path,
            "model": self.model,
            "cli_version": self.cli_version,
            "model_provider": self.model_provider,
            "branch": self.branch,
            "reads": self.reads.value,
        }


def codex_home(home: str | os.PathLike[str] | None = None) -> Path:
    """``CODEX_HOME`` when set, else ``~/.codex``. An explicit argument wins over both."""
    if home is not None:
        return Path(home)
    env = os.environ.get("CODEX_HOME")
    return Path(env) if env and env.strip() else Path.home() / ".codex"


def observe_reads(*_args: object, **_kwargs: object) -> list[object]:
    """Always raises. Codex reads are UNAVAILABLE, not empty.

    Returning ``[]`` would be indistinguishable from "this session read nothing", and a
    coherence tool that cannot tell those apart will eventually report a Codex session as
    unaffected by a change it is, in fact, reasoning from.
    """
    raise ProviderUnsupported(
        "codex publishes no hook surface and no live tool-call stream, so its reads cannot "
        "be observed; it participates as a write-only peer, detected through git"
    )


def _dig(source: Any, keys: tuple[str, ...]) -> str | None:
    if not isinstance(source, dict):
        return None
    for key in keys:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
    return None


def _unwrap(record: Any, type_name: str) -> dict[str, Any] | None:
    """The body of a typed JSONL record, under either nesting.

    The exact nesting was not verified byte-for-byte on a real machine, so both the
    ``{"type": ..., "payload": {...}}`` and ``{"<type>": {...}}`` shapes are accepted, along
    with a flat record. Guessing one and getting it wrong would produce an adapter that
    silently sees no sessions.
    """
    if not isinstance(record, dict):
        return None
    kind = record.get("type") or record.get("record_type") or record.get("kind")
    if isinstance(kind, str) and kind == type_name:
        payload = record.get("payload")
        return payload if isinstance(payload, dict) else record
    nested = record.get(type_name)
    if isinstance(nested, dict):
        return nested
    return None


def _time_of(meta: dict[str, Any]) -> datetime | None:
    for key in _TIME_KEYS:
        parsed = parse_timestamp(meta.get(key))
        if parsed is not None:
            return parsed
    return None


def _branch_of(meta: dict[str, Any]) -> str | None:
    git = meta.get("git")
    if isinstance(git, dict):
        branch = _dig(git, ("branch", "ref", "head"))
        if branch:
            return branch
    return _dig(meta, ("branch",))


def _read_head(path: Path) -> list[Any]:
    records: list[Any] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for _ in range(META_SCAN_LINES):
                line = handle.readline(MAX_LINE_BYTES)
                if not line:
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    records.append(json.loads(stripped))
                except json.JSONDecodeError:
                    # A partially-flushed final line is normal in a live session.
                    continue
    except OSError:
        return []
    return records


def _session_from(path: Path) -> CodexSession | None:
    records = _read_head(path)
    if not records:
        return None
    meta: dict[str, Any] | None = None
    for record in records:
        meta = _unwrap(record, "session_meta")
        if meta is not None:
            break
    if meta is None:
        first = records[0]
        if isinstance(first, dict) and _dig(first, _ID_KEYS) and _dig(first, _CWD_KEYS):
            meta = first
    if meta is None:
        return None
    session_id = _dig(meta, _ID_KEYS)
    if session_id is None:
        return None

    model = _dig(meta, _MODEL_KEYS)
    for record in records:
        turn = _unwrap(record, "turn_context")
        if turn is not None:
            model = _dig(turn, _MODEL_KEYS) or model
            break

    cwd = _dig(meta, _CWD_KEYS)
    return CodexSession(
        identity=AgentIdentity(provider=PROVIDER, session_id=session_id),
        cwd=path_key(cwd) if cwd else None,
        started_at=_time_of(meta),
        rollout_path=str(path),
        model=model,
        cli_version=_dig(meta, _VERSION_KEYS),
        model_provider=_dig(meta, _PROVIDER_KEYS),
        branch=_branch_of(meta),
    )


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def codex_sessions(
    *,
    home: str | os.PathLike[str] | None = None,
    limit: int | None = None,
    repo_root: str | None = None,
) -> list[CodexSession]:
    """Codex sessions on this machine, newest first.

    Identity plus cwd plus start time is exactly what is needed to attribute a git-observed
    change to a named peer instead of to ``UNKNOWN``. It is presentation, not correctness --
    an unattributed change invalidates just the same -- so every failure here degrades to a
    shorter list and never to an exception.

    ``repo_root`` filters to sessions started in that tree.
    """
    root = codex_home(home) / "sessions"
    try:
        candidates = sorted(
            (p for p in root.rglob("rollout-*.jsonl") if p.is_file()),
            key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
            reverse=True,
        )
    except OSError:
        return []

    wanted = path_key(repo_root) if repo_root else None
    sessions: list[CodexSession] = []
    for path in candidates:
        session = _session_from(path)
        if session is None:
            continue
        if wanted is not None and session.cwd != wanted:
            continue
        sessions.append(session)
        if limit is not None and len(sessions) >= limit:
            break

    sessions.sort(key=lambda s: s.started_at or _EPOCH, reverse=True)
    return sessions
