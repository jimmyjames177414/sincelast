"""Repository roots and resource addressing, against real repositories.

Every test here runs against a real git repository from the ``git_repo`` fixture. A layer
whose whole purpose is reading a working tree cannot be tested against a mock: the mock
would encode the same assumption about git that the code does, and agree with it.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from conftest import requires_git
from sincelast.gitscan import REPO_RESOURCE_PATH, repo_resource, repo_root_for, resource_for
from sincelast.identity import path_key, resource_key


@requires_git
def test_root_of_a_repository_is_its_working_tree(git_repo: Path) -> None:
    assert repo_root_for(str(git_repo)) == path_key(str(git_repo))


@requires_git
def test_subdirectory_and_file_resolve_to_the_same_root(git_repo: Path) -> None:
    root = path_key(str(git_repo))
    assert repo_root_for(str(git_repo / "src")) == root
    assert repo_root_for(str(git_repo / "src" / "auth.ts")) == root


@requires_git
def test_a_file_that_does_not_exist_yet_still_resolves(git_repo: Path) -> None:
    # An agent declaring a write intent names a file it is about to create.
    assert repo_root_for(str(git_repo / "src" / "not-yet.ts")) == path_key(str(git_repo))


@requires_git
def test_a_path_outside_the_repository_is_never_attributed_to_it(
    git_repo: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    # A temp dir is normally in no repository at all. If the runner's happens to sit inside
    # one, the property under test is unchanged: it must not be claimed for git_repo.
    assert repo_root_for(str(outside)) == repo_root_for(str(tmp_path))
    assert repo_root_for(str(outside)) != path_key(str(git_repo))


@requires_git
def test_a_path_with_no_existing_ancestor_is_none(tmp_path: Path) -> None:
    assert repo_root_for(str(tmp_path / "no" / "such" / "place" / "file.ts")) is None


@requires_git
def test_a_repository_with_no_commits_still_has_a_root(tmp_path: Path, git_helper: Any) -> None:
    root = tmp_path / "unborn"
    root.mkdir()
    git_helper(root, "init", "-q", "-b", "main")
    assert repo_root_for(str(root)) == path_key(str(root))


@requires_git
def test_a_detached_head_still_has_a_root(git_repo: Path, git_helper: Any) -> None:
    git_helper(git_repo, "checkout", "-q", "--detach", "HEAD")
    assert repo_root_for(str(git_repo)) == path_key(str(git_repo))


@requires_git
def test_a_worktree_resolves_to_the_same_root_as_its_parent(
    git_repo: Path, git_helper: Any, tmp_path: Path
) -> None:
    """The reason the root comes from ``--git-common-dir`` rather than ``--show-toplevel``.

    Two sessions in two worktrees of one repository are peers. Grouping on the toplevel
    would split them into two repositories and each would be told, truthfully and
    uselessly, that nothing had changed.
    """
    linked = tmp_path / "linked-worktree"
    git_helper(git_repo, "worktree", "add", "-q", "-b", "feature", str(linked))
    assert repo_root_for(str(linked)) == repo_root_for(str(git_repo))


@requires_git
def test_resource_for_produces_the_shared_resource_key(git_repo: Path) -> None:
    root = path_key(str(git_repo))
    target = str(git_repo / "src" / "auth.ts")
    resource = resource_for(root, target)
    assert resource is not None
    assert resource.path == resource_key(root, target) == "src/auth.ts"
    assert resource.repo_root == root


@requires_git
def test_resource_for_outside_the_repository_is_none_not_an_error(
    git_repo: Path, tmp_path: Path
) -> None:
    stray = tmp_path / "elsewhere.ts"
    stray.write_text("// an agent's own config, a scratch file, /etc\n")
    assert resource_for(path_key(str(git_repo)), str(stray)) is None


@requires_git
def test_the_repository_itself_is_addressable(git_repo: Path) -> None:
    root = path_key(str(git_repo))
    assert repo_resource(root).path == REPO_RESOURCE_PATH
    assert resource_for(root, str(git_repo)) == repo_resource(root)


@requires_git
def test_a_non_canonical_root_yields_the_canonical_one(git_repo: Path) -> None:
    """Two agents deriving different keys for one repository split the join in half, and
    each half looks internally consistent. Canonicalisation is not optional anywhere."""
    noisy = os.path.join(str(git_repo), "src", "..")
    resource = resource_for(noisy, str(git_repo / "src" / "cache.ts"))
    assert resource is not None
    assert resource.repo_root == path_key(str(git_repo))
    assert resource.path == "src/cache.ts"
