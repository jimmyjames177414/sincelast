"""What moved under an agent while it was reasoning.

This is the half of coherence that needs no cooperation. A peer with no hook surface --
Codex, a shell command, a human in an editor -- writes to the working tree, and the working
tree is a complete record of that write. Nothing is asked of the peer and nothing can be
withheld by it. That asymmetry is why the write side is hook-free and the read side is not.

**Scope is the caller's ``known`` set, deliberately.** Given the resources an agent
observed, this checks those resources and nothing else, so the cost is a stat and a hash
per observed file rather than a walk of the repository. Three things fall outside that set
and are still detected, because none is bounded by it:

* the **base moving** -- a ``git checkout`` in a shared tree swaps the working tree out
  from under every other session at once, and no per-file comparison sees the cause;
* **creations** -- a file that did not exist cannot be in ``known``, so one
  ``git status`` call supplies them;
* **a modified test of an observed file** -- the agent read ``auth.ts``, and what is expected
  of it moved. The same call supplies these.

Other modifications to files the agent never observed are *not* reported. They are not
answerable: "changed since you looked" needs a revision you looked at, and for an
unobserved file the only available baseline is HEAD, which is a different question wearing
the same words. Reporting them would inflate every scan with churn the agent has no
dependency on, and volume is how a warning becomes invisible.

**Attribution is not attempted here.** ``Change.by`` is always None. This layer sees
content, not authorship: the commit author of an uncommitted edit is whoever ran ``git
config`` last, and guessing would put a peer's name on a change they did not make. The join
that can attribute a change -- matching its content against edit events from the hook side --
happens above, in ``cli.hook.stale_reads``. An unattributed change still invalidates.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

from ..config import Config
from ..identity import path_key
from ..model import Change, Resource, Revision, Source
from ..relevance.rules import is_test_for
from .gitcmd import Deadline, GitUnavailable, run_git
from .repo import REPO_RESOURCE_PATH, absolute_for, repo_resource, resource_from_relative
from .revision import file_revision, head_revision

_MAX_CREATED = 500
"""Ceiling on creations reported from one scan. A repository that has just had a build
directory land in it should not be able to turn one coherence check into a thousand-line
answer; the check shows five and counts the rest, so the tail is worthless anyway."""


def changes_since(config: Config, repo_root: str, known: dict[str, Revision]) -> list[Change]:
    """Resources whose revision differs from ``known``.

    Needs no hooks and no cooperation from the peer, which is what makes a peer with no
    hook surface still visible as a writer. Attribution is best-effort; an unattributed
    change still invalidates.

    ``known`` maps ``identity.resource_key`` to the revision the agent observed. The
    reserved key ``"."`` holds the base -- the HEAD commit at the time of observation --
    and supplying it is what enables the base-moved signal; omit it and a checkout goes
    unreported. ``current_revision`` on ``repo_resource(root)`` produces the value to
    store.

    Raises ``GitUnavailable`` when the repository cannot be read or the budget in
    ``config.timeout_s`` runs out. It never returns an empty list to mean "we could not
    look": a confident answer from a system that cannot see is the one output worse than
    no output at all.
    """
    deadline = Deadline(config.timeout_s)
    root = path_key(repo_root)
    now = datetime.now(timezone.utc)

    changes: list[Change] = []
    changes.extend(_base_moved(root, known, deadline, now))
    changes.extend(_observed(root, known, deadline, now))
    changes.extend(_created_or_tests(root, known, deadline, now))
    return changes


def _base_moved(
    root: str, known: dict[str, Revision], deadline: Deadline, now: datetime
) -> list[Change]:
    """The HEAD the agent was working against is no longer the HEAD.

    Reported as a change on the repository resource itself, with commit revisions on both
    sides, so the caller can tell it apart from a file change by ``resource.path == "."``
    without a second channel.

    A branch switch that lands on the same commit is not reported. Nothing in the working
    tree moved, and the false-alarm rate is what decides whether these warnings keep being
    read.
    """
    head = head_revision(root, deadline=deadline)
    observed = known.get(REPO_RESOURCE_PATH)
    if observed is None or (head is not None and head.value == observed.value):
        return []
    return [
        Change(
            resource=repo_resource(root),
            before=observed,
            after=head,
            at=now,
            by=None,
            source=Source.GIT,
        )
    ]


def _observed(
    root: str, known: dict[str, Revision], deadline: Deadline, now: datetime
) -> list[Change]:
    """Modified and deleted, for the resources the agent actually observed.

    Comparison is by content hash, never by mtime: a file written, reverted and saved has a
    new mtime and the same bytes, and telling an agent its understanding is stale when the
    file it read is byte-for-byte what it read is the fastest way to teach it to ignore
    this tool.
    """
    changes: list[Change] = []
    for key in sorted(known):
        if key == REPO_RESOURCE_PATH:
            continue
        if deadline.expired():
            raise GitUnavailable(
                f"budget exhausted after checking {len(changes)} of {len(known)} resources"
            )
        observed = known[key]
        absolute = absolute_for(root, key)
        current = file_revision(absolute)
        if current is not None and current.value == observed.value:
            continue
        changes.append(
            Change(
                resource=Resource(repo_root=root, path=key),
                before=observed,
                after=current,
                at=_changed_at(absolute, now),
                by=None,
                source=Source.GIT,
            )
        )
    return changes


def _created_or_tests(
    root: str, known: dict[str, Revision], deadline: Deadline, now: datetime
) -> list[Change]:
    """Files that did not exist at HEAD, and modified tests of files the agent observed.

    One ``git status`` call, not a walk: git answers this from its own index, honours
    ``.gitignore`` so a node_modules is never enumerated, and is bounded by the same
    deadline as everything else.

    Untracked is measured against HEAD, not against the agent's start, because a file the
    agent never read has no observed revision to measure against. ``Change.at`` carries the
    file's mtime so a caller that does know when the agent started can discard the ones
    that predate it.
    """
    result = run_git(
        root,
        "status",
        "--porcelain",
        "-z",
        "--untracked-files=all",
        deadline=deadline,
        check=True,
    )

    changes: list[Change] = []
    for code, relative, moved_from in _parse_porcelain_z(result.stdout):
        resource = resource_from_relative(root, relative)
        if resource is None or resource.path in known:
            continue
        absolute = absolute_for(root, resource.path)
        if not _is_creation(code) and not _is_test_for_any(known, resource):
            # A test that was moved to another name is still the test that was there.
            origin = resource_from_relative(root, moved_from) if moved_from else None
            if origin is None or origin.path in known or not _is_test_for_any(known, origin):
                continue
            resource = origin
        revision = file_revision(absolute)
        if revision is None:
            continue  # no longer in the tree
        changes.append(
            Change(
                resource=resource,
                before=None,
                after=revision,
                at=_changed_at(absolute, now),
                by=None,
                source=Source.GIT,
            )
        )
        if len(changes) >= _MAX_CREATED or deadline.expired():
            break
    return changes


def _is_creation(code: str) -> bool:
    """``??`` is untracked; an ``A`` in the index column is staged-as-new."""
    return code == "??" or code.startswith("A")


def _is_test_for_any(known: dict[str, Revision], resource: Resource) -> bool:
    return any(is_test_for(key, resource.path) for key in known)


def _parse_porcelain_z(data: bytes) -> list[tuple[str, str, str | None]]:
    """``XY<space>path`` records, NUL-separated, as ``(code, path, moved from)``.

    A rename or copy emits the original path as a second field. Rename detection is left
    on rather than disabled with ``--no-renames``, which git only grew in 2.18; consuming
    the extra field costs two lines and removes a version floor.
    """
    records: list[tuple[str, str, str | None]] = []
    fields = data.split(b"\x00")
    index = 0
    while index < len(fields):
        field = fields[index]
        index += 1
        if len(field) < 4:
            continue  # the trailing empty field after the final NUL
        code = field[:2].decode("ascii", errors="replace")
        path = field[3:].decode("utf-8", errors="surrogateescape")
        origin = None
        if (code[0] in "RC" or code[1] in "RC") and index < len(fields):
            if "R" in code:  # after a copy the original is still where it was
                origin = fields[index].decode("utf-8", errors="surrogateescape")
            index += 1
        records.append((code, path, origin))
    return records


def _changed_at(absolute_path: str, fallback: datetime) -> datetime:
    """When the file was last written, where the filesystem still knows.

    A deleted file has no mtime, so the scan time stands in. mtime is preferred for
    everything else because it is a fact about the change rather than about when we
    noticed it, and a caller filtering "since this agent started" needs the former.
    """
    try:
        mtime = os.stat(absolute_path).st_mtime
    except OSError:
        return fallback
    return datetime.fromtimestamp(mtime, tz=timezone.utc)
