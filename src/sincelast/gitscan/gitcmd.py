"""Every git invocation this layer makes. Read-only by construction, not by convention.

Three properties are enforced here rather than trusted to call sites, because a call site
can be added later by someone who has not read this module:

**``--no-optional-locks`` on every invocation.** This runs beside live agents and
potentially on every consequential tool call, so contending for ``index.lock`` moves from
"would be bad" to "would be constant". It is also load-bearing for the read-only guarantee
rather than merely polite: ``git status`` opportunistically rewrites ``.git/index`` to cache
stat information, and this flag is what stops it. Measured on git 2.34: a plain
``git status`` after ``touch`` changed the index mtime; the same command with the flag did
not.

**A runtime allowlist of read-only subcommands, checked before a process starts.** A
denylist would have to enumerate every way git can write and would be wrong the first time
git grows a subcommand. An allowlist has to enumerate the two things this layer does. It
also catches a dynamically-built command that a source scan cannot see, which is the only
form of this check that is worth anything.

**A deadline.** Anything here can sit on the agent's critical path, so a single budget is
threaded through the several invocations one scan makes and a scan that cannot finish
inside it raises rather than returning a comfortable, wrong "nothing changed".
"""

from __future__ import annotations

import dataclasses
import os
import subprocess
import time

from ..errors import ContractError, SincelastError

GIT_EXECUTABLE = "git"

GIT_GLOBAL_ARGS: tuple[str, ...] = ("--no-optional-locks",)
"""Prepended to every argv, before the subcommand. See the module docstring."""

READ_ONLY_SUBCOMMANDS: frozenset[str] = frozenset({"rev-parse", "status"})
"""The exact set this layer uses. Deliberately not "every read-only subcommand": an
allowlist that is a superset of what is needed is an allowlist nobody has read. Adding to
it should mean touching ``tests/test_readonly_guarantee.py``, which asserts this set
exactly.

``hash-object`` is absent on purpose. It is read-only without ``-w``, but the flag that
makes it write to the object store is one character, and hashing the working-tree bytes in
process is both cheaper and impossible to get wrong.
"""


class GitUnavailable(SincelastError):
    """Git could not answer.

    Raised, never swallowed. "The repository is unreadable" and "nothing changed" are
    different answers and only one of them is safe to act on, so this layer refuses to
    render the first as the second. Callers turn it into a ``degraded`` reason on the
    check.
    """


class GitWriteRefused(ContractError):
    """A subcommand outside the read-only allowlist was requested. Always a bug here."""


@dataclasses.dataclass(frozen=True)
class GitResult:
    """A finished invocation. Bytes, because ``-z`` output carries raw path bytes that are
    not guaranteed to be valid UTF-8 on any platform."""

    returncode: int
    stdout: bytes
    stderr: bytes

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def text(self) -> str:
        return self.stdout.decode("utf-8", errors="surrogateescape")

    def lines(self) -> list[str]:
        return [line for line in self.text().splitlines() if line]


class Deadline:
    """Remaining wall-clock budget, shared across the several invocations one scan makes.

    One budget for the whole scan rather than one per call: ``config.timeout_s`` is a
    promise about the agent's loop, and three calls that each honour it individually can
    still take three times too long.
    """

    __slots__ = ("_expires_at",)

    def __init__(self, budget_s: float) -> None:
        self._expires_at = time.monotonic() + max(budget_s, 0.0)

    def remaining(self) -> float:
        return self._expires_at - time.monotonic()

    def expired(self) -> bool:
        return self.remaining() <= 0.0


def _env() -> dict[str, str]:
    """The environment every invocation runs under.

    ``GIT_OPTIONAL_LOCKS=0`` restates ``--no-optional-locks`` for any git old enough to
    lack the flag. The three ``GIT_DIR``-family variables are dropped because this layer
    always addresses a repository by path: inheriting a redirect from the agent's
    environment would let two agents standing in the same tree derive two different roots,
    and the whole join depends on them deriving one.
    """
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    for redirect in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(redirect, None)
    return env


def run_git(
    cwd: str,
    subcommand: str,
    *args: str,
    deadline: Deadline | None = None,
    check: bool = True,
) -> GitResult:
    """Run one read-only git subcommand in ``cwd``.

    ``check=False`` is for the invocations whose non-zero exit is a real answer rather
    than a fault -- "this path is not in a repository", "this repository has no commits".
    Everywhere else a non-zero exit raises, because a git that cannot answer must not be
    mistaken for a repository in which nothing happened.
    """
    if subcommand not in READ_ONLY_SUBCOMMANDS:
        raise GitWriteRefused(
            f"{subcommand!r} is not in the read-only allowlist "
            f"{sorted(READ_ONLY_SUBCOMMANDS)}: this layer never writes to a repository"
        )

    timeout: float | None = None
    if deadline is not None:
        timeout = deadline.remaining()
        if timeout <= 0.0:
            raise GitUnavailable(f"budget exhausted before `git {subcommand}`")

    argv = [GIT_EXECUTABLE, *GIT_GLOBAL_ARGS, "-C", cwd, subcommand, *args]
    try:
        completed = subprocess.run(
            argv, capture_output=True, timeout=timeout, env=_env(), check=False
        )
    except subprocess.TimeoutExpired as exc:
        raise GitUnavailable(f"`git {subcommand}` exceeded its {timeout}s budget") from exc
    except FileNotFoundError as exc:
        raise GitUnavailable("git executable not found on PATH") from exc
    except OSError as exc:
        raise GitUnavailable(f"could not run git: {exc}") from exc

    result = GitResult(completed.returncode, completed.stdout, completed.stderr)
    if check and not result.ok:
        detail = result.stderr.decode("utf-8", errors="replace").strip()[:200]
        raise GitUnavailable(f"`git {subcommand}` failed ({result.returncode}): {detail}")
    return result
