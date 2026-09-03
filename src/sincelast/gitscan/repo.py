"""Repository roots and resource addressing.

The root is derived from ``git rev-parse --git-common-dir`` rather than
``--show-toplevel``, because linked worktrees share a common dir and have distinct
toplevels. Grouping on the common dir is what makes two sessions in two worktrees of one
repository visible to each other as peers; grouping on the toplevel would split them and
each would be told, truthfully and uselessly, that nothing had changed.

Canonicalisation is ``identity.path_key`` in every case and is never re-derived here. Two
agents that disagree about the canonical form of one path produce two disjoint halves of
one join, and the failure is silent -- each half looks internally consistent.
"""

from __future__ import annotations

import os

from ..identity import path_key, resource_key
from ..model import Resource
from .gitcmd import run_git

GIT_DIR_NAME = ".git"

REPO_RESOURCE_PATH = "."
"""``identity.resource_key`` returns ``"."`` for the repository root itself, so the root is
addressable as a Resource like any other. This layer uses that slot to carry the *base*:
``Resource(root, ".")`` has the HEAD commit as its revision, and a change on it is the
base-moved signal. See ``changes.changes_since``."""


def repo_root_for(path: str) -> str | None:
    """Canonical repository root containing ``path``, or None."""
    cwd = _queryable_dir(path)
    if cwd is None:
        return None

    result = run_git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir", check=False)
    if not result.ok:
        # git < 2.31 has no --path-format. Retry the portable form before concluding the
        # path is simply not in a repository, so an old git degrades to "works" rather
        # than to "you are not in a repo", which would be a lie.
        result = run_git(cwd, "rev-parse", "--git-common-dir", check=False)
        if not result.ok:
            return None

    lines = result.lines()
    if not lines:
        return None
    common_dir = lines[0]
    if not os.path.isabs(common_dir):
        common_dir = os.path.join(cwd, common_dir)
    return _root_from_common_dir(common_dir)


def resource_for(repo_root: str, absolute_path: str) -> Resource | None:
    """The resource ``absolute_path`` names inside ``repo_root``, or None when it is
    outside.

    None rather than an error, because agents routinely read files outside the repo --
    their own config, a scratch file, ``/etc`` -- and raising on the common case would
    make every caller wrap this in a try block that swallows real faults too.
    """
    key = resource_key(repo_root, absolute_path)
    if key is None:
        return None
    return Resource(repo_root=path_key(repo_root), path=key)


def resource_from_relative(repo_root: str, relative_posix: str) -> Resource | None:
    """The resource a repo-relative POSIX path names.

    Routed through ``resource_for`` on purpose: git reports paths in its own case, and on
    a case-insensitive filesystem ``resource_key`` normalises case. Constructing the
    Resource directly from git's spelling would produce a key that does not match the one
    the read side derived from the same file.
    """
    return resource_for(repo_root, absolute_for(repo_root, relative_posix))


def repo_resource(repo_root: str) -> Resource:
    """The repository itself as a resource. Its revision is the HEAD commit."""
    return Resource(repo_root=path_key(repo_root), path=REPO_RESOURCE_PATH)


def absolute_for(repo_root: str, relative_posix: str) -> str:
    """Filesystem path for a repo-relative POSIX key, on any platform."""
    return os.path.join(repo_root, *relative_posix.split("/"))


def _queryable_dir(path: str) -> str | None:
    """A directory git can be asked about on behalf of ``path``.

    ``path`` may be a file, and may not exist yet: an agent declaring a write intent names
    a file it is about to create. The nearest existing directory answers the same question
    for both.
    """
    if os.path.isdir(path):
        return path
    parent = os.path.dirname(os.path.abspath(path))
    return parent if os.path.isdir(parent) else None


def _root_from_common_dir(common_dir: str) -> str:
    """Working-tree root that owns a git common dir.

    For a normal repository and for every worktree linked to it, the common dir is
    ``<root>/.git``. A bare repository has no working tree, so its own path is the only
    stable identifier available and is used as-is -- callers get a usable grouping key and
    ``resource_for`` correctly finds nothing under it.
    """
    key = path_key(common_dir)
    if os.path.basename(key) == GIT_DIR_NAME:
        return path_key(os.path.dirname(key))
    return key
