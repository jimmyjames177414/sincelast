"""Whose change is it? The table of cases behind ``state.project_knowledge``.

The rule: a change belongs to somebody else unless the agent's own hooks prove that it made it
itself. A write of its own may be left out only when the content just before it was what the
agent had last read or written (or there was no file, and it knew of none); everything else
counts as somebody else's until the agent reads the file again.

Every case goes through the real hook entry point, a real repository and a real store, and ends
with ``sincelast diff``, because a false all-clear there is the worst this tool can do.
"""

from __future__ import annotations

import importlib
import io
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conftest import _git, requires_git
from sincelast.cli import hook

main_module = importlib.import_module("sincelast.cli.main")
pytestmark = requires_git

AUTH = "src/auth.ts"
TEST = "tests/auth.test.ts"


class Shop:
    """One repository, and the hooks of every agent that works in it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.folder = ""  # where in the repository the agents stand
        self.calls = 0

    def fire(
        self, who: str, event: str, tool: str, *, response: Any = None, **tool_input: str
    ) -> str:
        payload = {
            "session_id": who,
            "cwd": str(self.root / self.folder),
            "hook_event_name": event,
            "tool_name": tool,
            "tool_use_id": f"t{self.calls}",
            "tool_input": tool_input,
            "tool_response": response,
        }
        out = io.StringIO()
        hook.run(json.dumps(payload), stdout=out, budget_s=30)
        return out.getvalue()

    def read(self, who: str, path: str = AUTH) -> None:
        self.calls += 1
        self.fire(who, "PostToolUse", "Read", file_path=str(self.root / path))

    def write(
        self,
        who: str,
        text: str,
        path: str = AUTH,
        *,
        tool: str = "Edit",
        meanwhile: str | None = None,
    ) -> str:
        """A whole tool call. ``meanwhile``: somebody writes while the user is being asked."""
        self.calls += 1
        key = "notebook_path" if tool == "NotebookEdit" else "file_path"
        target = self.root / path
        said = self.fire(who, "PreToolUse", tool, **{key: str(target)})
        if meanwhile is not None:
            self.script(meanwhile, path)
        found = target.read_bytes().decode().replace("\r\n", "\n") if target.exists() else None
        self.script(text, path)
        self.fire(who, "PostToolUse", tool, response={"originalFile": found}, **{key: str(target)})
        return said

    def script(self, text: str, path: str = AUTH) -> None:
        """A writer without hooks."""
        (self.root / path).parent.mkdir(exist_ok=True)
        (self.root / path).write_text(text)

    def commit(self, who: str) -> str:
        self.calls += 1
        return self.fire(who, "PreToolUse", "Bash", command="git commit -am x")

    def found(self, who: str = "A") -> tuple[int, list[dict[str, Any]]]:
        out = io.StringIO()
        argv = ["--json", "diff", "--repo", str(self.root), "--agent", f"claude:{who}:-"]
        code = main_module.main(argv, stdout=out, stderr=out)
        return code, json.loads(out.getvalue())["invalidations"]


@pytest.fixture
def shop(git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Shop:
    monkeypatch.setenv("SINCELAST_HOME", str(tmp_path / "state"))
    return Shop(git_repo)


# ------------------------------------------------------------------ the agent's own


def own_after_own_read(s: Shop) -> None:
    s.read("A")
    s.write("A", "one")


def own_twice(s: Shop) -> None:
    own_after_own_read(s)
    s.write("A", "two")


def peer_then_read_then_own(s: Shop) -> None:
    s.read("A")
    s.script("peer")
    s.read("A")
    s.write("A", "mine")


def written_over_unread_then_read(s: Shop) -> None:
    written_over_unread(s)
    s.read("A")


def own_new_file(s: Shop) -> None:
    s.read("A")
    s.write("A", "a test", TEST, tool="Write")


def own_notebook(s: Shop) -> None:
    s.script("cell", "a.ipynb")
    s.read("A", "a.ipynb")
    s.write("A", "cell two", "a.ipynb", tool="NotebookEdit")


def own_multi_edit(s: Shop) -> None:
    s.read("A")
    s.write("A", "one", tool="MultiEdit")


def own_edit_of_windows_lines(s: Shop) -> None:
    """Claude Code reports the text it found with plain line ends."""
    (s.root / AUTH).write_bytes(b"one\r\ntwo\r\n")
    s.read("A")
    s.write("A", "mine")


def deleted_and_made_again_the_same(s: Shop) -> None:
    s.read("A")
    before = (s.root / AUTH).read_bytes()
    (s.root / AUTH).unlink()
    (s.root / AUTH).write_bytes(before)


@pytest.mark.parametrize(
    "case",
    [
        own_after_own_read,
        own_twice,
        peer_then_read_then_own,
        written_over_unread_then_read,
        own_new_file,
        own_notebook,
        own_multi_edit,
        own_edit_of_windows_lines,
        deleted_and_made_again_the_same,
    ],
)
def test_nothing_is_held_against_the_agent(shop: Shop, case: Callable[[Shop], None]) -> None:
    case(shop)
    assert shop.found() == (main_module.EXIT_OK, [])
    assert shop.commit("A") == ""


# ------------------------------------------------------------------ somebody else's


def written_over_unread(s: Shop) -> None:
    s.read("A")
    s.script("peer")
    s.write("A", "mine")


def written_over_twice(s: Shop) -> None:
    written_over_unread(s)
    s.write("A", "mine again")


def written_over_then_the_read_version_is_back(s: Shop) -> None:
    before = (s.root / AUTH).read_text()
    written_over_unread(s)
    s.script(before)


def written_again_after_the_read_version_is_back(s: Shop) -> None:
    written_over_then_the_read_version_is_back(s)
    s.write("A", "mine again")


def changed_while_the_user_was_asked(s: Shop) -> None:
    s.read("A")
    s.write("A", "mine", meanwhile="peer")


def own_older_version_put_back_after_a_read(s: Shop) -> None:
    s.read("A")
    s.write("A", "mine")
    s.script("peer")
    s.read("A")
    s.script("mine")


def own_older_version_put_back(s: Shop) -> None:
    own_twice(s)
    s.script("one")


def own_write_undone(s: Shop) -> None:
    before = (s.root / AUTH).read_text()
    own_after_own_read(s)
    s.script(before)


def changed_after_own_write(s: Shop) -> None:
    own_after_own_read(s)
    s.script("peer")


def own_new_file_changed(s: Shop) -> None:
    s.write("A", "a new file", "src/new.ts", tool="Write")
    s.script("peer", "src/new.ts")


def deleted_and_made_again_by_somebody(s: Shop) -> None:
    s.read("A")
    (s.root / AUTH).unlink()
    s.script("peer")


def deleted_then_made_again_by_the_agent(s: Shop) -> None:
    s.read("A")
    (s.root / AUTH).unlink()
    s.write("A", "mine", tool="Write")


def moved_away(s: Shop) -> None:
    s.read("A")
    _git(s.root, "mv", AUTH, "src/login.ts")


def replaced_by_a_file_with_an_old_date(s: Shop) -> None:
    s.read("A")
    s.script("peer")
    os.utime(s.root / AUTH, (1_000_000_000, 1_000_000_000))


@pytest.mark.parametrize(
    "case",
    [
        written_over_unread,
        written_over_twice,
        written_over_then_the_read_version_is_back,
        written_again_after_the_read_version_is_back,
        changed_while_the_user_was_asked,
        own_older_version_put_back_after_a_read,
        own_older_version_put_back,
        own_write_undone,
        changed_after_own_write,
        own_new_file_changed,
        deleted_and_made_again_by_somebody,
        deleted_then_made_again_by_the_agent,
        moved_away,
        replaced_by_a_file_with_an_old_date,
    ],
)
def test_it_counts_as_somebody_elses(shop: Shop, case: Callable[[Shop], None]) -> None:
    case(shop)
    code, found = shop.found()
    assert code == main_module.EXIT_ATTENTION
    assert [f["change"]["by"] for f in found] == [None], "and never under the agent's own name"
    assert "Re-read the files above" in shop.commit("A")


# ------------------------------------------------------------------ names


def test_the_peer_whose_change_was_written_over_is_named(shop: Shop) -> None:
    shop.read("A")
    shop.read("B")
    shop.write("B", "peer")
    shop.write("A", "mine")
    _, (found,) = shop.found()
    assert found["change"]["by"]["session_id"] == "B"
    assert "you have written over that since" in found["reason"]


def test_of_two_peers_the_last_one_is_named(shop: Shop) -> None:
    for who in "ABC":
        shop.read(who)
    shop.write("B", "B's")
    shop.write("C", "C's")
    _, (found,) = shop.found()
    assert found["change"]["by"]["session_id"] == "C"
    _, (found,) = shop.found("B")
    assert found["change"]["by"]["session_id"] == "C"
    assert "you wrote src/auth.ts" in found["reason"]

    # B's bytes are back, but C wrote last: nobody saw who did that.
    shop.script("B's")
    _, (found,) = shop.found()
    assert found["change"]["by"] is None


# ------------------------------------------------------------------ an agent in a subfolder


@pytest.mark.parametrize("folder", ["src", "docs"])
def test_an_agent_in_a_subfolder_is_told_like_one_in_the_root(shop: Shop, folder: str) -> None:
    (shop.root / "docs").mkdir()
    shop.folder = folder
    shop.read("A")
    shop.folder = ""
    shop.write("B", "peer")
    shop.folder = folder
    assert "src/auth.ts" in shop.commit("A")
    code, (found,) = shop.found()
    assert code == main_module.EXIT_ATTENTION
    assert found["change"]["resource"]["path"] == AUTH
    assert found["change"]["by"]["session_id"] == "B"


def test_the_own_write_in_a_subfolder_is_left_out_like_one_in_the_root(shop: Shop) -> None:
    shop.folder = "src"
    shop.read("A")
    shop.write("A", "mine")
    assert shop.found() == (main_module.EXIT_OK, [])


# ------------------------------------------------------------------ a log of an older version


def test_a_write_recorded_without_what_was_there_before_it_is_not_excused(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sincelast.providers import claude

    shop.read("A")
    monkeypatch.setattr(claude, "_content_before", lambda *_: {}, raising=False)
    shop.write("A", "mine")
    assert shop.found()[0] == main_module.EXIT_ATTENTION


# ------------------------------------------------------------------ tests of a file that was read


def test_a_changed_test_that_was_then_moved_is_still_reported(shop: Shop) -> None:
    shop.script("".join(f"line {n}\n" for n in range(50)), TEST)
    _git(shop.root, "add", "-A")
    _git(shop.root, "commit", "-qm", "tests")
    shop.read("A")
    shop.script("".join(f"line {n}\n" for n in range(51)), TEST)
    later = os.stat(shop.root / TEST).st_mtime + 5
    os.utime(shop.root / TEST, (later, later))
    _git(shop.root, "add", "-A")
    assert [f["relevance"] for f in shop.found()[1]] == ["MEDIUM"]

    _git(shop.root, "mv", TEST, "tests/moved.test.ts")
    code, found = shop.found()
    assert code == main_module.EXIT_ATTENTION
    assert [f["change"]["resource"]["path"] for f in found] == [TEST]
