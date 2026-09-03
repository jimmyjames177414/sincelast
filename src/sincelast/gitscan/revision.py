"""What a resource's content is *right now*.

The revision of a file is the hash of the bytes on disk, not the blob it was committed as.
That is the whole point: the stale-context problem lives almost entirely in the working
tree, and a commit sha describes a state no agent is currently reading. Hashing in process
is also cheaper than ``git hash-object`` -- no process, no risk of the ``-w`` that would
write to the object store -- and produces exactly the value ``identity.content_revision``
produces on the read side, which is what lets the two sides be compared at all.

The repository root resource carries the base instead: ``Resource(root, ".")`` has the HEAD
commit as its revision.
"""

from __future__ import annotations

import os
import stat
import time
from pathlib import Path

from ..config import Config
from ..identity import content_revision, path_key
from ..model import Resource, Revision
from .gitcmd import Deadline, GitUnavailable, run_git
from .repo import REPO_RESOURCE_PATH, absolute_for

_CACHE: dict[tuple[str, int, int], str] = {}
"""``(canonical path, mtime_ns, size) -> revision value``, for one process.

Hooks are separate short-lived processes, so a cross-process cache would be a store, and
this layer does not own one. Within a process the same file is hashed repeatedly -- once
per known key per scan, and a scan can run on every consequential tool call.
"""

_CACHE_MAX = 4096

_RACY_WINDOW_S = 1.0
"""A file modified within this window is re-hashed regardless of the cache.

The cache key cannot see a rewrite that leaves both size and mtime unchanged. On a
filesystem with nanosecond mtime that needs a same-size write inside the same nanosecond;
on one with one- or two-second granularity -- FAT, exFAT, some network mounts -- it needs
only a same-size write inside the same tick, which a peer agent editing a file can easily
produce. Treating recently-touched files as uncacheable bounds the exposure to this window
on every filesystem, and costs nothing where it matters least: a file nobody has touched
for a second is the cheap case, and a file being actively edited is exactly the one whose
freshness is worth a hash.
"""


def current_revision(config: Config, resource: Resource) -> Revision | None:
    """The resource's revision right now.

    Must reflect **uncommitted** content: the stale-context problem lives almost entirely
    in the working tree, so a commit sha alone is the wrong answer.

    None means the resource does not exist -- deleted, or never created. A repository with
    no commits has no base, so the root resource is None there too.
    """
    if resource.path == REPO_RESOURCE_PATH:
        return head_revision(resource.repo_root, deadline=Deadline(config.timeout_s))
    return file_revision(absolute_for(resource.repo_root, resource.path))


def file_revision(absolute_path: str) -> Revision | None:
    """Content revision of one file, or None when it is not a readable regular file."""
    try:
        st = os.stat(absolute_path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise GitUnavailable(f"could not stat {absolute_path}: {exc}") from exc

    if not stat.S_ISREG(st.st_mode):
        # A directory or a device is not a coherence resource. Reporting it as deleted
        # would be a lie; reporting it as changed would be noise.
        return None

    key = (path_key(absolute_path), st.st_mtime_ns, st.st_size)
    cached = _CACHE.get(key)
    if cached is not None and not _racily_fresh(st.st_mtime):
        return Revision(value=cached, kind="content")

    try:
        data = Path(absolute_path).read_bytes()
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return None  # raced with a peer's delete between the stat and the read
    except OSError as exc:
        raise GitUnavailable(f"could not read {absolute_path}: {exc}") from exc

    value = content_revision(data)
    _remember(key, value)
    return Revision(value=value, kind="content")


def head_revision(repo_root: str, *, deadline: Deadline | None = None) -> Revision | None:
    """The commit HEAD points at, or None when the repository has no commits.

    An unreadable repository raises rather than returning None. "There is no base" and
    "we cannot see the base" are different answers, and a caller that treats the second as
    the first reports a coherent working tree it never looked at.
    """
    head = run_git(
        repo_root, "rev-parse", "--verify", "--quiet", "HEAD", deadline=deadline, check=False
    )
    if head.ok:
        lines = head.lines()
        if lines:
            return Revision(value=lines[0], kind="commit")

    # Non-zero here means either an unborn branch or a repository we cannot read. Only the
    # first is None; the second must surface, so ask a question every real repository can
    # answer and let a failure raise.
    run_git(repo_root, "rev-parse", "--git-dir", deadline=deadline, check=True)
    return None


def _racily_fresh(mtime: float) -> bool:
    return (time.time() - mtime) < _RACY_WINDOW_S


def _remember(key: tuple[str, int, int], value: str) -> None:
    if len(_CACHE) >= _CACHE_MAX:
        # Insertion-ordered eviction. A scan touches the same keys in the same order, so
        # the oldest entry is the one least likely to be asked for next.
        del _CACHE[next(iter(_CACHE))]
    _CACHE[key] = value


def clear_cache() -> None:
    """Drop the in-process revision cache. For tests and long-lived callers."""
    _CACHE.clear()
