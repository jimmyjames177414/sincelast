"""Is the process that made this claim still running?

Two properties, and the second is why this file is longer than the function it tests.

**Pid reuse must not read as alive.** A pid is not an identity. The tests below use this
process's own pid with a creation time that cannot be its own -- which is exactly what a
reused pid looks like from the outside -- and require the answer to be False.

**The optional extra must be optional.** ``psutil`` is the only portable way to read a
process creation time, and it is not a required dependency. Two of these tests therefore run
in a real subprocess: one asserts that importing this module does not drag ``psutil`` in,
the other blocks the import entirely and requires the module to degrade rather than raise.
Asserting that from inside a process that already has ``psutil`` loaded would prove nothing.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from sincelast.core import liveness
from sincelast.core.liveness import Liveness, is_alive, is_dead, probe

try:
    import psutil
except ImportError:  # pragma: no cover - exercised on a machine without the extra
    psutil = None  # type: ignore[assignment]

requires_psutil = pytest.mark.skipif(psutil is None, reason="the liveness extra is not installed")

MY_PID = os.getpid()
MY_CREATE_TIME = psutil.Process(MY_PID).create_time() if psutil is not None else 0.0


@pytest.fixture(autouse=True)
def _fresh_probe_cache() -> None:
    liveness._reset_cache()


def dead_pid() -> int:
    """A pid that has certainly exited, because this test waited for it."""
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


# --------------------------------------------------------------------------- is_alive


@requires_psutil
def test_this_very_process_is_alive() -> None:
    assert is_alive(MY_PID, MY_CREATE_TIME) is True
    assert probe(MY_PID, MY_CREATE_TIME) is Liveness.ALIVE


@requires_psutil
def test_a_reused_pid_is_not_alive() -> None:
    """The whole point. Pid 4242 existing says nothing about whose process it is."""
    assert is_alive(MY_PID, MY_CREATE_TIME - 60.0) is False
    assert probe(MY_PID, MY_CREATE_TIME - 60.0) is Liveness.DEAD


@requires_psutil
def test_a_creation_time_inside_the_tolerance_still_matches() -> None:
    """Creation time is derived from boot time plus start ticks and drifts slightly between
    reads. A second is far wider than that drift and far narrower than any pid reuse."""
    assert is_alive(MY_PID, MY_CREATE_TIME + 0.4) is True
    assert probe(MY_PID, MY_CREATE_TIME + 5.0, tolerance_s=10.0) is Liveness.ALIVE


@requires_psutil
def test_an_exited_process_is_dead() -> None:
    pid = dead_pid()
    assert is_alive(pid, MY_CREATE_TIME) is False
    assert probe(pid, MY_CREATE_TIME) is Liveness.DEAD
    assert is_dead(pid, MY_CREATE_TIME) is True


@requires_psutil
def test_a_pid_with_no_creation_time_is_not_alive_and_not_dead() -> None:
    """False here means 'not confirmed', not 'confirmed gone'. Discarding a live agent's
    claim needs the second, which is why ``probe`` exists alongside ``is_alive``."""
    assert is_alive(MY_PID, None) is False
    assert probe(MY_PID, None) is Liveness.UNKNOWN
    assert is_dead(MY_PID, None) is False


@requires_psutil
def test_no_pid_at_all_is_unknown_rather_than_dead() -> None:
    assert is_alive(None, MY_CREATE_TIME) is False
    assert probe(None, MY_CREATE_TIME) is Liveness.UNKNOWN
    assert is_dead(None, None) is False


@pytest.mark.parametrize("pid", [0, -1, -12345])
def test_a_nonsense_pid_is_unknown_and_never_signalled(pid: int) -> None:
    """``os.kill(0, 0)`` addresses the whole process group. It must never be reached."""
    assert probe(pid, MY_CREATE_TIME) is Liveness.UNKNOWN
    assert is_alive(pid, MY_CREATE_TIME) is False


# --------------------------------------------------------------------------- degradation


def test_without_psutil_a_running_pid_is_unknown_rather_than_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stdlib check proves a pid exists and nothing about whose it is, so it may never
    upgrade an answer to ALIVE. Claiming otherwise would reintroduce the pid-reuse bug."""
    monkeypatch.setattr(liveness, "_psutil", None)
    assert probe(MY_PID, MY_CREATE_TIME) is Liveness.UNKNOWN
    assert is_alive(MY_PID, MY_CREATE_TIME) is False
    assert is_dead(MY_PID, MY_CREATE_TIME) is False


def test_without_psutil_windows_is_never_signalled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Signal 0 is ``CTRL_C_EVENT`` on Windows: the harmless question asked everywhere else
    would interrupt whatever runs in the user's console, the agent included."""

    def signalled(*args: object) -> None:
        raise AssertionError("os.kill must not be called on Windows")

    monkeypatch.setattr(liveness, "_psutil", None)
    monkeypatch.setattr(liveness.sys, "platform", "win32")
    monkeypatch.setattr(liveness.os, "kill", signalled)
    assert probe(MY_PID, MY_CREATE_TIME) is Liveness.UNKNOWN


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot answer this without psutil")
def test_without_psutil_an_exited_process_is_still_detected_as_dead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The answer that matters is still available: it is what releases a dead agent's claim."""
    monkeypatch.setattr(liveness, "_psutil", None)
    assert probe(dead_pid(), MY_CREATE_TIME) is Liveness.DEAD


@requires_psutil
def test_psutil_available_reports_the_truth(monkeypatch: pytest.MonkeyPatch) -> None:
    """``doctor`` prints this: a weaker check nobody knows is weaker is the exact failure
    this project exists to prevent."""
    assert liveness.psutil_available() is True
    monkeypatch.setattr(liveness, "_psutil", None)
    assert liveness.psutil_available() is False


# --------------------------------------------------------------------------- subprocesses

_NO_TOP_LEVEL_IMPORT = """
import sys
import sincelast.core.liveness  # noqa: F401
assert "psutil" not in sys.modules, "importing liveness must not import psutil"
print("clean")
"""

_PSUTIL_BLOCKED = """
import sys

class Blocker:
    def find_spec(self, name, path=None, target=None):
        if name == "psutil" or name.startswith("psutil."):
            raise ImportError("psutil is not installed in this test")
        return None

sys.meta_path.insert(0, Blocker())
sys.modules.pop("psutil", None)

import os
from sincelast.core.liveness import Liveness, is_alive, is_dead, probe

assert is_alive(os.getpid(), 1.0) is False
assert probe(os.getpid(), 1.0) is Liveness.UNKNOWN
assert is_dead(os.getpid(), 1.0) is False
print("degraded")
"""


def _run_python(source: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(sys.path)
    return subprocess.run(
        [sys.executable, "-c", source], capture_output=True, text=True, env=env, timeout=120
    )


def test_importing_the_module_does_not_import_psutil() -> None:
    """It is imported by every hook process. An ImportError at module scope would take the
    hook down with it, and a hook that dies can interfere with the agent."""
    result = _run_python(_NO_TOP_LEVEL_IMPORT)
    assert result.returncode == 0, result.stderr
    assert "clean" in result.stdout


def test_with_psutil_genuinely_unimportable_the_module_degrades_rather_than_crashes() -> None:
    result = _run_python(_PSUTIL_BLOCKED)
    assert result.returncode == 0, result.stderr
    assert "degraded" in result.stdout
