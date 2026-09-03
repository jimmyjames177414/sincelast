"""The read-only guarantee, proven five ways.

This layer runs beside live agents, in the developer's real repository, potentially on
every consequential tool call. "We never write" is therefore a property that has to be
enforced and demonstrated, not asserted in a docstring and hoped for.

Two of the checks below are structural and three are behavioural, and they cover different
failure modes. A source scan cannot see a subcommand assembled at runtime, so the allowlist
exists; an allowlist cannot see a call that bypasses the helper, so the source scan exists;
and neither can see whether ``git status`` quietly rewrote ``.git/index``, so a real scan
over a real repository is measured.

The source scan looks at string literals **in an argv position** -- an element of a
list/tuple/set display, or a positional argument to a call -- rather than at every
occurrence of a word. That is deliberate and is strictly the stronger instrument here: a
grep for ``commit`` would flag ``Revision(kind="commit")``, a grep for ``config`` would flag
``from ..config import Config``, and a grep for ``init`` would flag every ``__init__``. A
scan with three standing exemptions is a scan nobody trusts. This one flags ``["push"]``
and ignores ``def __init__``.
"""

from __future__ import annotations

import ast
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from conftest import requires_git
from sincelast.config import Config
from sincelast.gitscan import GitUnavailable, GitWriteRefused, changes_since, gitcmd
from sincelast.gitscan.gitcmd import GIT_GLOBAL_ARGS, READ_ONLY_SUBCOMMANDS, run_git

LAYER = Path(gitcmd.__file__).parent

WRITE_SUBCOMMANDS = frozenset(
    {
        "add", "am", "apply", "bisect", "branch", "checkout", "cherry-pick", "clean",
        "clone", "commit", "commit-tree", "config", "fast-import", "fetch",
        "filter-branch", "gc", "hash-object", "index-pack", "init", "maintenance",
        "merge", "mktag", "mktree", "mv", "notes", "pack-objects", "prune", "pull",
        "push", "rebase", "reflog", "remote", "repack", "replace", "reset", "restore",
        "revert", "rm", "sparse-checkout", "stash", "submodule", "switch",
        "symbolic-ref", "tag", "unpack-objects", "update-index", "update-ref",
        "worktree", "write-tree",
    }
)  # fmt: skip
"""Everything that can modify a repository, plus ``hash-object``, which is read-only until
someone adds ``-w`` and then writes to the object store."""

_PROCESS_TOKENS = ("subprocess", "Popen", "os.system", "os.popen", "os.exec", "os.spawn")


def _layer_modules() -> list[Path]:
    modules = sorted(LAYER.glob("*.py"))
    assert modules, "no modules found: the scan below would pass by finding nothing"
    return modules


def _argv_literals(tree: ast.Module) -> set[str]:
    """String literals in an argv position. A git command is built one of these two ways."""
    literals: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            elements: list[ast.expr] = list(node.elts)
        elif isinstance(node, ast.Call):
            elements = list(node.args)
        else:
            continue
        for element in elements:
            if isinstance(element, ast.Constant) and isinstance(element.value, str):
                literals.add(element.value)
    return literals


def _callee_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def test_no_write_subcommand_appears_in_an_argv_position() -> None:
    offenders: dict[str, set[str]] = {}
    for module in _layer_modules():
        tree = ast.parse(module.read_text(encoding="utf-8"))
        found = _argv_literals(tree) & WRITE_SUBCOMMANDS
        if found:
            offenders[module.name] = found
    assert offenders == {}


def test_only_gitcmd_can_start_a_process() -> None:
    """An allowlist enforced in one module is worth nothing if another module can call
    ``subprocess`` directly."""
    offenders: dict[str, list[str]] = {}
    for module in _layer_modules():
        if module.name == "gitcmd.py":
            continue
        source = module.read_text(encoding="utf-8")
        hits = [token for token in _PROCESS_TOKENS if token in source]
        if hits:
            offenders[module.name] = hits
    assert offenders == {}


def test_every_call_site_names_an_allowlisted_subcommand() -> None:
    call_sites: list[tuple[str, int, str]] = []
    for module in _layer_modules():
        tree = ast.parse(module.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or _callee_name(node) != "run_git":
                continue
            assert len(node.args) >= 2, f"{module.name}:{node.lineno} has no subcommand"
            subcommand = node.args[1]
            assert isinstance(subcommand, ast.Constant) and isinstance(subcommand.value, str), (
                f"{module.name}:{node.lineno} builds its subcommand dynamically"
            )
            call_sites.append((module.name, node.lineno, subcommand.value))

    assert len(call_sites) >= 4, "the scan found almost nothing, which is how a scan lies"
    for name, lineno, subcommand in call_sites:
        assert subcommand in READ_ONLY_SUBCOMMANDS, f"{name}:{lineno} runs `git {subcommand}`"


def test_the_allowlist_is_exactly_what_this_layer_uses() -> None:
    """Pinned deliberately. An allowlist that is a superset of what is needed is one nobody
    has read, and widening it should mean editing this file."""
    assert sorted(READ_ONLY_SUBCOMMANDS) == ["rev-parse", "status"]
    assert not READ_ONLY_SUBCOMMANDS & WRITE_SUBCOMMANDS


@pytest.mark.parametrize("subcommand", sorted(WRITE_SUBCOMMANDS))
def test_a_write_subcommand_is_refused_before_a_process_starts(
    subcommand: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[Any] = []
    monkeypatch.setattr(gitcmd.subprocess, "run", lambda *a, **k: started.append(a))

    with pytest.raises(GitWriteRefused):
        run_git(str(tmp_path), subcommand)

    assert started == [], f"`git {subcommand}` reached a process"


def test_a_dynamically_built_write_subcommand_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reason the allowlist exists at all: no source scan can see this one."""
    started: list[Any] = []
    monkeypatch.setattr(gitcmd.subprocess, "run", lambda *a, **k: started.append(a))
    assembled = "".join(["pu", "sh"])

    with pytest.raises(GitWriteRefused):
        run_git(str(tmp_path), assembled)

    assert started == []


def test_a_read_only_subcommand_outside_the_allowlist_is_also_refused(tmp_path: Path) -> None:
    """It is an allowlist, not a denylist. ``git log`` writes nothing and is still refused,
    because the set that has been reasoned about is the set that runs."""
    with pytest.raises(GitWriteRefused):
        run_git(str(tmp_path), "log")


def test_every_invocation_carries_no_optional_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(gitcmd.subprocess, "run", fake_run)
    run_git(str(tmp_path), "rev-parse", "--git-dir")
    run_git(str(tmp_path), "status", "--porcelain")

    assert len(seen) == 2
    for argv, kwargs in seen:
        assert "--no-optional-locks" in argv
        # It is a git-level option: after the subcommand it would be an argument to the
        # subcommand instead, and silently stop doing anything.
        assert argv.index("--no-optional-locks") < argv.index("-C")
        assert kwargs["env"]["GIT_OPTIONAL_LOCKS"] == "0"
    assert GIT_GLOBAL_ARGS == ("--no-optional-locks",)


@requires_git
def test_a_real_scan_leaves_the_repository_byte_for_byte_unchanged(
    git_repo: Path, git_helper: Any, state_dir: Path
) -> None:
    """The behavioural proof, and the reason ``--no-optional-locks`` is load-bearing rather
    than polite: ``git status`` opportunistically rewrites ``.git/index`` to cache stat
    information. The control at the end shows a plain ``git status`` doing exactly that, so
    this test cannot pass by having provoked nothing.
    """
    tracked = git_repo / "src" / "auth.ts"
    (git_repo / "src" / "extra.ts").write_text("// untracked, so the scan has work to do\n")

    git_helper(git_repo, "status", "--porcelain")  # settle the index before measuring
    _stale_the_stat_cache(tracked)
    before = _git_dir_snapshot(git_repo / ".git")
    status_before = git_helper(git_repo, "status", "--porcelain")

    _stale_the_stat_cache(tracked)
    before_scan = _git_dir_snapshot(git_repo / ".git")
    changes_since(Config(state_dir=state_dir), str(git_repo), {})

    assert _git_dir_snapshot(git_repo / ".git") == before_scan
    assert git_helper(git_repo, "status", "--porcelain") == status_before

    # Control: the same provocation, through a git without the flag, does write.
    _stale_the_stat_cache(tracked)
    settled = _git_dir_snapshot(git_repo / ".git")
    git_helper(git_repo, "status", "--porcelain")
    assert _git_dir_snapshot(git_repo / ".git") != settled, (
        "a plain git status did not touch the index either, so this test proves nothing"
    )
    assert before  # the snapshot helper actually saw files


@requires_git
def test_a_failing_scan_still_writes_nothing(
    git_repo: Path, git_helper: Any, state_dir: Path
) -> None:
    """Error paths are the ones nobody watches. A budget of zero raises before any process
    starts; nothing about that may leave a trace in the repository."""
    git_helper(git_repo, "status", "--porcelain")
    before = _git_dir_snapshot(git_repo / ".git")

    with pytest.raises(GitUnavailable):
        changes_since(Config(state_dir=state_dir, timeout_s=0.0), str(git_repo), {})

    assert _git_dir_snapshot(git_repo / ".git") == before


def _stale_the_stat_cache(path: Path) -> None:
    """Make git's cached stat information for ``path`` wrong without changing its content.

    This is what makes git *want* to rewrite the index: it must re-hash the file, find the
    content unchanged, and would then record the new stat -- an optional write.
    """
    when = os.stat(path).st_mtime - 60
    os.utime(path, (when, when))


def _git_dir_snapshot(git_dir: Path) -> dict[str, tuple[int, int]]:
    """Size and mtime of everything under ``.git``, directories included, so a new file
    shows up as its parent's mtime moving even if the file itself is missed."""
    snapshot: dict[str, tuple[int, int]] = {}
    for path in sorted(git_dir.rglob("*")):
        try:
            st = path.stat()
        except OSError:
            continue
        snapshot[str(path.relative_to(git_dir))] = (st.st_size, st.st_mtime_ns)
    return snapshot
