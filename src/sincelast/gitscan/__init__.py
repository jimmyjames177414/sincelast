"""Layer 3 -- repository correlation and change detection. OWNER: implementation agent 3.

Every git invocation must carry ``--no-optional-locks``. This runs beside live agents and
potentially on every consequential tool call; contending for ``index.lock`` would make it
harmful rather than merely slow.
"""

from __future__ import annotations

from ..config import Config
from ..model import Change, Resource, Revision

__all__ = ["changes_since", "current_revision", "repo_root_for", "resource_for"]


def repo_root_for(path: str) -> str | None:
    """Canonical repository root containing ``path``, or None."""
    raise NotImplementedError


def resource_for(repo_root: str, absolute_path: str) -> Resource | None:
    raise NotImplementedError


def current_revision(config: Config, resource: Resource) -> Revision | None:
    """The resource's revision right now.

    Must reflect **uncommitted** content: the stale-context problem lives almost entirely
    in the working tree, so a commit sha alone is the wrong answer.
    """
    raise NotImplementedError


def changes_since(config: Config, repo_root: str, known: dict[str, Revision]) -> list[Change]:
    """Resources whose revision differs from ``known``.

    Needs no hooks and no cooperation from the peer, which is what makes a peer with no
    hook surface still visible as a writer. Attribution is best-effort; an unattributed
    change still invalidates.
    """
    raise NotImplementedError
