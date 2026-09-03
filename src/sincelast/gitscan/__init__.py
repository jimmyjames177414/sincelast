"""Layer 3 -- repository correlation and change detection. OWNER: implementation agent 3.

Every git invocation must carry ``--no-optional-locks``. This runs beside live agents and
potentially on every consequential tool call; contending for ``index.lock`` would make it
harmful rather than merely slow. That is enforced in ``gitcmd``, which is the only module
here that starts a process, and which rejects any subcommand outside a read-only allowlist
before one is started.

The four public functions are unchanged in shape; the bodies live in ``repo``, ``revision``
and ``changes``. Four names beyond them are exported because layers above need them:
``REPO_RESOURCE_PATH`` and ``repo_resource`` address the repository itself, whose revision
is the HEAD commit and whose change is the base-moved signal, and the two exceptions are
how an unreadable repository is surfaced instead of being rendered as "nothing changed".
"""

from __future__ import annotations

from .changes import changes_since
from .gitcmd import GitUnavailable, GitWriteRefused
from .repo import REPO_RESOURCE_PATH, repo_resource, repo_root_for, resource_for
from .revision import current_revision

__all__ = [
    "REPO_RESOURCE_PATH",
    "GitUnavailable",
    "GitWriteRefused",
    "changes_since",
    "current_revision",
    "repo_resource",
    "repo_root_for",
    "resource_for",
]
