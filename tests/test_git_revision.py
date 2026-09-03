"""Revisions: what a resource's content is right now, uncommitted content included.

The property every test here circles is that a revision is *content*. Not a commit sha,
which describes a state no agent is currently reading, and not an mtime, which changes when
a file is saved unmodified.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import pytest

from conftest import requires_git
from sincelast.config import Config
from sincelast.gitscan import current_revision, repo_resource, resource_for
from sincelast.gitscan.revision import clear_cache, file_revision
from sincelast.identity import content_revision, path_key


@pytest.fixture(autouse=True)
def _fresh_cache() -> Any:
    """The revision cache lives for the life of a process; tests must not inherit it."""
    clear_cache()
    yield
    clear_cache()


def _config(state_dir: Path) -> Config:
    return Config(state_dir=state_dir)


def _resource_for_file(git_repo: Path, relative: str) -> Any:
    resource = resource_for(path_key(str(git_repo)), str(git_repo / relative))
    assert resource is not None
    return resource


@requires_git
def test_a_tracked_file_has_a_content_revision(git_repo: Path, state_dir: Path) -> None:
    resource = _resource_for_file(git_repo, "src/auth.ts")
    revision = current_revision(_config(state_dir), resource)
    assert revision is not None
    assert revision.kind == "content"
    assert revision.value.startswith("sha256:")


@requires_git
def test_the_revision_is_the_shared_content_hash(git_repo: Path, state_dir: Path) -> None:
    """The read side hashes bytes with ``identity.content_revision``. If this layer used a
    different function the two halves would never compare equal and nothing would ever be
    reported as unchanged."""
    body = (git_repo / "src" / "auth.ts").read_bytes()
    revision = current_revision(_config(state_dir), _resource_for_file(git_repo, "src/auth.ts"))
    assert revision is not None
    assert revision.value == content_revision(body)


@requires_git
def test_an_uncommitted_modification_changes_the_revision(git_repo: Path, state_dir: Path) -> None:
    """The flagship case. A commit sha would be identical on both sides of this."""
    config, resource = _config(state_dir), _resource_for_file(git_repo, "src/auth.ts")
    before = current_revision(config, resource)
    (git_repo / "src" / "auth.ts").write_text("export function validateToken(t: string) {}\n")
    after = current_revision(config, resource)
    assert before is not None and after is not None
    assert before.value != after.value


@requires_git
def test_committing_does_not_change_a_file_revision(
    git_repo: Path, state_dir: Path, git_helper: Any
) -> None:
    """Content is content. A peer staging and committing what is already on disk has not
    changed anything the reader depends on."""
    config, resource = _config(state_dir), _resource_for_file(git_repo, "src/auth.ts")
    (git_repo / "src" / "auth.ts").write_text("export const validateToken = () => true;\n")
    dirty = current_revision(config, resource)
    git_helper(git_repo, "add", "-A")
    git_helper(git_repo, "commit", "-qm", "peer commit")
    assert current_revision(config, resource) == dirty


@requires_git
def test_a_deleted_file_has_no_revision(git_repo: Path, state_dir: Path) -> None:
    resource = _resource_for_file(git_repo, "src/cache.ts")
    (git_repo / "src" / "cache.ts").unlink()
    assert current_revision(_config(state_dir), resource) is None


@requires_git
def test_reverting_the_bytes_restores_the_revision(git_repo: Path, state_dir: Path) -> None:
    """Hash equality, not mtime. A file written, reverted and saved has a new mtime and the
    same bytes, and reporting that as stale is how a tool teaches agents to ignore it."""
    config, resource = _config(state_dir), _resource_for_file(git_repo, "src/auth.ts")
    original_bytes = (git_repo / "src" / "auth.ts").read_bytes()
    original = current_revision(config, resource)

    (git_repo / "src" / "auth.ts").write_text("// a peer's experiment\n")
    assert current_revision(config, resource) != original

    (git_repo / "src" / "auth.ts").write_bytes(original_bytes)
    assert current_revision(config, resource) == original


@requires_git
def test_a_same_size_rewrite_is_detected(git_repo: Path, state_dir: Path) -> None:
    """The cache is keyed on ``(path, mtime, size)``. A rewrite that changes neither is the
    one thing that key cannot see, so a same-size edit is the case worth pinning."""
    config, resource = _config(state_dir), _resource_for_file(git_repo, "src/cache.ts")
    (git_repo / "src" / "cache.ts").write_text("aaaa\n")
    first = current_revision(config, resource)
    (git_repo / "src" / "cache.ts").write_text("bbbb\n")
    second = current_revision(config, resource)
    assert first is not None and second is not None
    assert first.value != second.value


@pytest.mark.slow
@requires_git
def test_the_cache_staleness_window_is_exactly_what_is_documented(git_repo: Path) -> None:
    """Pins the documented limit rather than claiming there is none.

    A file whose size and mtime are both unchanged is served from cache, so a peer that
    rewrites it to different bytes of the same size *and* restores the mtime is invisible
    until the cache is dropped. That is only reachable outside the one-second racy window,
    which is why the window exists.
    """
    target = git_repo / "src" / "cache.ts"
    target.write_text("aaaa\n")
    stat_before = os.stat(target)
    original = file_revision(str(target))

    time.sleep(1.05)  # leave the racy window, so the cache is now trusted
    assert file_revision(str(target)) == original

    target.write_text("bbbb\n")
    os.utime(target, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
    assert file_revision(str(target)) == original  # stale, by construction

    clear_cache()
    assert file_revision(str(target)) != original  # the bytes really had changed


@requires_git
def test_a_recently_written_file_bypasses_the_cache(git_repo: Path) -> None:
    """The racy window in the other direction: inside it, a restored mtime does not hide a
    rewrite. This is the case a coarse-granularity filesystem would otherwise lose."""
    target = git_repo / "src" / "cache.ts"
    target.write_text("aaaa\n")
    stat_before = os.stat(target)
    original = file_revision(str(target))

    target.write_text("bbbb\n")
    os.utime(target, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
    assert file_revision(str(target)) != original


@requires_git
def test_a_directory_is_not_a_revision(git_repo: Path, state_dir: Path) -> None:
    resource = resource_for(path_key(str(git_repo)), str(git_repo / "src"))
    assert resource is not None
    assert current_revision(_config(state_dir), resource) is None


@requires_git
def test_the_repository_resource_carries_the_head_commit(git_repo: Path, state_dir: Path) -> None:
    revision = current_revision(_config(state_dir), repo_resource(path_key(str(git_repo))))
    assert revision is not None
    assert revision.kind == "commit"
    assert len(revision.value) == 40


@requires_git
def test_the_base_moves_when_a_peer_commits(
    git_repo: Path, state_dir: Path, git_helper: Any
) -> None:
    config, base = _config(state_dir), repo_resource(path_key(str(git_repo)))
    before = current_revision(config, base)
    (git_repo / "src" / "auth.ts").write_text("// peer\n")
    git_helper(git_repo, "add", "-A")
    git_helper(git_repo, "commit", "-qm", "peer commit")
    assert current_revision(config, base) != before


@requires_git
def test_a_repository_with_no_commits_has_no_base(
    tmp_path: Path, state_dir: Path, git_helper: Any
) -> None:
    """None because there is genuinely no base -- distinct from an unreadable repository,
    which raises. Those two must never render the same."""
    root = tmp_path / "unborn"
    root.mkdir()
    git_helper(root, "init", "-q", "-b", "main")
    assert current_revision(_config(state_dir), repo_resource(path_key(str(root)))) is None


@requires_git
def test_a_detached_head_reports_the_commit_it_is_detached_at(
    git_repo: Path, state_dir: Path, git_helper: Any
) -> None:
    config, base = _config(state_dir), repo_resource(path_key(str(git_repo)))
    attached = current_revision(config, base)
    git_helper(git_repo, "checkout", "-q", "--detach", "HEAD")
    assert current_revision(config, base) == attached
