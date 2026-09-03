"""Agent identity and resource addressing. Principal-owned; do not edit in a layer.

Two rules here are load-bearing and both were learned from evidence rather than taste.

**An agent is not its session id.** A subagent's hook payload carries its *parent's*
``session_id`` (reported in anthropics/claude-code#76727), so a registry keyed on session id
silently merges a parent with its own children -- and then tells a parent that its own
subagent invalidated its reads. Identity is the tuple.

**A resource is a repo-relative path under a canonical root.** Two agents must derive
byte-identical keys for the same file or the whole join silently splits in two. The
canonicalisation below matches the one ``rollcall`` settled on: resolve symlinks, normalise
case where the filesystem does, strip trailing separators.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
from pathlib import PurePath


def path_key(path: str | os.PathLike[str]) -> str:
    """Canonical form of an absolute path. Stable across agents and processes."""
    raw = os.fspath(path)
    try:
        resolved = os.path.realpath(raw)
    except OSError:
        resolved = os.path.abspath(raw)
    normalised = os.path.normcase(os.path.normpath(resolved))
    if len(normalised) > 1:
        normalised = normalised.rstrip("\\/") or normalised[0]
    return normalised


def resource_key(repo_root: str, absolute_path: str) -> str | None:
    """Repo-relative POSIX key for a file, or None when it lies outside the repository.

    Returning None rather than raising is deliberate: agents routinely read files outside
    the repo -- their own config, ``/etc``, a scratch file -- and those are simply not
    coherence-relevant. Treating them as an error would make the common case noisy.
    """
    root, target = path_key(repo_root), path_key(absolute_path)
    if target == root:
        return "."
    sep = os.sep
    if not target.startswith(root.rstrip(sep) + sep):
        return None
    rel = target[len(root.rstrip(sep)) + 1 :]
    return PurePath(rel).as_posix()


def content_revision(data: bytes) -> str:
    """Revision id for uncommitted content.

    Prefixed so it can never be mistaken for a git object id at a glance, in a log, or in a
    test fixture. A dirty working tree has no commit that describes it, so a commit sha
    alone cannot be the revision type.
    """
    return "sha256:" + hashlib.sha256(data).hexdigest()


@dataclasses.dataclass(frozen=True)
class AgentIdentity:
    """Who did something. Never ``session_id`` alone -- see the module docstring."""

    provider: str
    session_id: str
    pid: int | None = None
    create_time: float | None = None
    agent_id: str | None = None
    """Set when the event came from a subagent. Distinguishes it from its parent, whose
    ``session_id`` it shares."""
    agent_type: str | None = None
    label: str | None = None

    @property
    def key(self) -> str:
        """Stable identifier. Includes ``agent_id`` precisely because ``session_id`` is
        shared with subagents."""
        return f"{self.provider}:{self.session_id}:{self.agent_id or '-'}"

    @property
    def display(self) -> str:
        base = self.label or self.session_id[:8]
        return f"{self.provider}/{base}" + (
            f"[{self.agent_type or 'sub'}]" if self.agent_id else ""
        )

    def to_json(self) -> dict[str, object]:
        return dataclasses.asdict(self)
