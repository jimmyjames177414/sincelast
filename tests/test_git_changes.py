"""Change detection against real repositories, with real peer writes.

Peer changes are made with the ``git_helper`` fixture and with plain file writes, because
that is how a peer with no hook surface actually changes a working tree: it does not tell
anyone, and nothing in the process cooperates. Mocks would only restate this layer's
assumptions back to it.
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from conftest import requires_git
from sincelast.config import Config
from sincelast.gitscan import (
    REPO_RESOURCE_PATH,
    GitUnavailable,
    changes_since,
    current_revision,
    repo_resource,
    resource_for,
)
from sincelast.gitscan.revision import clear_cache
from sincelast.identity import path_key
from sincelast.model import Revision, Source


@pytest.fixture(autouse=True)
def _fresh_cache() -> Any:
    clear_cache()
    yield
    clear_cache()


def _config(state_dir: Path, **overrides: Any) -> Config:
    return Config(state_dir=state_dir, **overrides)


def _known(config: Config, git_repo: Path, *relatives: str, base: bool = False) -> dict[str, Any]:
    """What an agent observed: the revision each named file had when it read it."""
    root = path_key(str(git_repo))
    known: dict[str, Any] = {}
    if base:
        revision = current_revision(config, repo_resource(root))
        assert revision is not None
        known[REPO_RESOURCE_PATH] = revision
    for relative in relatives:
        resource = resource_for(root, str(git_repo / relative))
        assert resource is not None
        revision = current_revision(config, resource)
        assert revision is not None
        known[resource.path] = revision
    return known


def _paths(changes: list[Any]) -> list[str]:
    return [change.resource.path for change in changes]


@requires_git
def test_an_uncommitted_modification_is_detected(git_repo: Path, state_dir: Path) -> None:
    """The main case. Nothing is committed, so nothing in the commit graph has moved and a
    commit-sha comparison would report a coherent tree."""
    config = _config(state_dir)
    known = _known(config, git_repo, "src/auth.ts")
    (git_repo / "src" / "auth.ts").write_text("export function validateToken(t: string) {}\n")

    changes = changes_since(config, str(git_repo), known)

    assert _paths(changes) == ["src/auth.ts"]
    change = changes[0]
    assert change.before == known["src/auth.ts"]
    assert change.after is not None
    assert change.after.value != change.before.value


@requires_git
def test_an_unchanged_resource_yields_nothing(git_repo: Path, state_dir: Path) -> None:
    config = _config(state_dir)
    known = _known(config, git_repo, "src/auth.ts", "src/cache.ts")
    assert changes_since(config, str(git_repo), known) == []


@requires_git
def test_content_reverted_to_the_observed_bytes_yields_nothing(
    git_repo: Path, state_dir: Path
) -> None:
    """Hash equality, not mtime. Saving a file unmodified must not invalidate a reader."""
    config = _config(state_dir)
    target = git_repo / "src" / "auth.ts"
    original = target.read_bytes()
    known = _known(config, git_repo, "src/auth.ts")

    target.write_text("// a peer's experiment, undone\n")
    assert changes_since(config, str(git_repo), known) != []

    target.write_bytes(original)
    assert changes_since(config, str(git_repo), known) == []


@requires_git
def test_a_deleted_resource_is_reported_with_no_after(git_repo: Path, state_dir: Path) -> None:
    config = _config(state_dir)
    known = _known(config, git_repo, "src/cache.ts")
    (git_repo / "src" / "cache.ts").unlink()

    changes = changes_since(config, str(git_repo), known)

    assert _paths(changes) == ["src/cache.ts"]
    assert changes[0].after is None
    assert changes[0].before == known["src/cache.ts"]


@requires_git
def test_a_created_file_is_reported_with_no_before(git_repo: Path, state_dir: Path) -> None:
    config = _config(state_dir)
    known = _known(config, git_repo, "src/auth.ts")
    (git_repo / "src" / "session.ts").write_text("export const session = {};\n")

    changes = changes_since(config, str(git_repo), known)

    assert _paths(changes) == ["src/session.ts"]
    assert changes[0].before is None
    assert changes[0].after is not None


@requires_git
def test_a_file_staged_as_new_is_also_a_creation(
    git_repo: Path, state_dir: Path, git_helper: Any
) -> None:
    config = _config(state_dir)
    (git_repo / "src" / "session.ts").write_text("export const session = {};\n")
    git_helper(git_repo, "add", "src/session.ts")

    assert _paths(changes_since(config, str(git_repo), {})) == ["src/session.ts"]


@requires_git
def test_a_modification_the_agent_never_observed_is_not_reported(
    git_repo: Path, state_dir: Path
) -> None:
    """Scope is the caller's ``known`` set. "Changed since you looked" needs a revision you
    looked at; for an unobserved file the only baseline available is HEAD, which is a
    different question wearing the same words."""
    config = _config(state_dir)
    known = _known(config, git_repo, "src/auth.ts")
    (git_repo / "src" / "cache.ts").write_text("export const cache = new WeakMap();\n")

    assert changes_since(config, str(git_repo), known) == []


@requires_git
def test_a_modified_test_of_an_observed_file_is_reported(
    git_repo: Path, state_dir: Path, git_helper: Any
) -> None:
    """The README's MEDIUM line. The agent read auth.ts and never opened its test."""
    config = _config(state_dir)
    (git_repo / "tests").mkdir()
    for name in ("auth.test.ts", "other.test.ts"):
        (git_repo / "tests" / name).write_text("// first\n")
    git_helper(git_repo, "add", "-A")
    git_helper(git_repo, "commit", "-qm", "tests")
    known = _known(config, git_repo, "src/auth.ts")
    assert changes_since(config, str(git_repo), known) == []

    for name in ("auth.test.ts", "other.test.ts"):
        (git_repo / "tests" / name).write_text("// a peer's version\n")

    assert _paths(changes_since(config, str(git_repo), known)) == ["tests/auth.test.ts"]


@requires_git
def test_the_base_moving_is_reported_on_the_repository_resource(
    git_repo: Path, state_dir: Path, git_helper: Any
) -> None:
    config = _config(state_dir)
    known = _known(config, git_repo, base=True)
    (git_repo / "src" / "auth.ts").write_text("// a peer's commit\n")
    git_helper(git_repo, "add", "-A")
    git_helper(git_repo, "commit", "-qm", "peer commit")

    changes = changes_since(config, str(git_repo), known)

    assert _paths(changes) == [REPO_RESOURCE_PATH]
    assert changes[0].after is not None
    assert changes[0].after.kind == "commit"
    assert changes[0].before == known[REPO_RESOURCE_PATH]


@requires_git
def test_a_branch_switch_is_detected_as_the_base_moving(
    git_repo: Path, state_dir: Path, git_helper: Any
) -> None:
    """S3, the shared checkout: a ``git checkout`` in the shared tree swaps the working
    tree out from under every other session at once, and hooks see the command string but
    not its effects."""
    config = _config(state_dir)
    git_helper(git_repo, "checkout", "-q", "-b", "feature")
    (git_repo / "src" / "auth.ts").write_text("// the feature branch's version\n")
    git_helper(git_repo, "add", "-A")
    git_helper(git_repo, "commit", "-qm", "feature work")
    known = _known(config, git_repo, base=True)

    git_helper(git_repo, "checkout", "-q", "main")
    changes = changes_since(config, str(git_repo), known)

    assert REPO_RESOURCE_PATH in _paths(changes)


@requires_git
def test_the_base_is_not_reported_when_the_caller_did_not_supply_one(
    git_repo: Path, state_dir: Path, git_helper: Any
) -> None:
    """``known["."]`` is what enables the signal. Without it there is nothing to compare
    against, and inventing a baseline would report a move that never happened."""
    config = _config(state_dir)
    git_helper(git_repo, "commit", "-qm", "empty", "--allow-empty")
    assert changes_since(config, str(git_repo), {}) == []


@requires_git
def test_changes_are_not_attributed_by_this_layer(git_repo: Path, state_dir: Path) -> None:
    """``by`` is always None here. The commit author of an uncommitted edit is whoever ran
    ``git config`` last, and putting a peer's name on a change they did not make is worse
    than saying nothing. An unattributed change still invalidates."""
    config = _config(state_dir)
    known = _known(config, git_repo, "src/auth.ts")
    (git_repo / "src" / "auth.ts").write_text("// changed by nobody in particular\n")

    changes = changes_since(config, str(git_repo), known)

    assert changes[0].by is None
    assert changes[0].source is Source.GIT


@requires_git
def test_an_empty_known_set_still_reports_creations(git_repo: Path, state_dir: Path) -> None:
    """The hookless degradation: with no read record at all, git alone still answers
    "something appeared under you"."""
    config = _config(state_dir)
    (git_repo / "src" / "session.ts").write_text("export const session = {};\n")
    assert _paths(changes_since(config, str(git_repo), {})) == ["src/session.ts"]


@requires_git
def test_ignored_files_are_not_reported(git_repo: Path, state_dir: Path) -> None:
    """git honours .gitignore for us, which is what keeps a node_modules from turning one
    coherence check into a thousand-line answer."""
    config = _config(state_dir)
    (git_repo / ".gitignore").write_text("build/\n")
    (git_repo / "build").mkdir()
    (git_repo / "build" / "out.js").write_text("// generated\n")

    assert _paths(changes_since(config, str(git_repo), {})) == [".gitignore"]


@requires_git
def test_a_created_file_carries_its_own_mtime(git_repo: Path, state_dir: Path) -> None:
    """``Change.at`` is when the file was written, not when we noticed. A caller that knows
    when its agent started needs the former to discard what predates it."""
    config = _config(state_dir)
    created = git_repo / "src" / "session.ts"
    created.write_text("export const session = {};\n")
    written_at = time.time() - 3600
    os.utime(created, (written_at, written_at))

    changes = changes_since(config, str(git_repo), {})

    assert changes[0].at == datetime.fromtimestamp(written_at, tz=timezone.utc)


@requires_git
def test_a_repository_with_no_commits_scans_cleanly(
    tmp_path: Path, state_dir: Path, git_helper: Any
) -> None:
    config = _config(state_dir)
    root = tmp_path / "unborn"
    root.mkdir()
    git_helper(root, "init", "-q", "-b", "main")
    (root / "first.ts").write_text("export const first = 1;\n")

    assert _paths(changes_since(config, str(root), {})) == ["first.ts"]


@requires_git
def test_a_base_that_no_longer_resolves_is_reported_rather_than_hidden(
    tmp_path: Path, state_dir: Path, git_helper: Any
) -> None:
    """An agent that observed a base in a repository that now has none has lost its base,
    which is exactly what a base-moved change says."""
    config = _config(state_dir)
    root = tmp_path / "unborn"
    root.mkdir()
    git_helper(root, "init", "-q", "-b", "main")
    known = {REPO_RESOURCE_PATH: Revision(value="0" * 40, kind="commit")}

    changes = changes_since(config, str(root), known)

    assert _paths(changes) == [REPO_RESOURCE_PATH]
    assert changes[0].after is None


@requires_git
def test_a_detached_head_scans_cleanly(git_repo: Path, state_dir: Path, git_helper: Any) -> None:
    config = _config(state_dir)
    git_helper(git_repo, "checkout", "-q", "--detach", "HEAD")
    known = _known(config, git_repo, "src/auth.ts", base=True)
    (git_repo / "src" / "auth.ts").write_text("// edited while detached\n")

    assert _paths(changes_since(config, str(git_repo), known)) == ["src/auth.ts"]


@requires_git
def test_an_unreadable_repository_raises_rather_than_reporting_nothing(
    tmp_path: Path, state_dir: Path
) -> None:
    """The one output worse than no output is a confident "coherent" from a system that
    could not look."""
    config = _config(state_dir)
    with pytest.raises(GitUnavailable):
        changes_since(config, str(tmp_path / "does-not-exist"), {})


@requires_git
def test_a_directory_that_is_not_a_repository_raises(tmp_path: Path, state_dir: Path) -> None:
    from sincelast.gitscan import repo_root_for

    if repo_root_for(str(tmp_path)) is not None:
        pytest.skip("the runner's temp directory is itself inside a repository")
    with pytest.raises(GitUnavailable):
        changes_since(_config(state_dir), str(tmp_path), {})


@requires_git
def test_an_exhausted_budget_raises_rather_than_returning_nothing(
    git_repo: Path, state_dir: Path
) -> None:
    """``config.timeout_s`` is a hard ceiling because this sits on the agent's critical
    path. Exceeding it is a degraded answer for the caller to surface, never a quiet
    empty list and never a hang."""
    config = _config(state_dir, timeout_s=0.0)
    with pytest.raises(GitUnavailable):
        changes_since(config, str(git_repo), {})
