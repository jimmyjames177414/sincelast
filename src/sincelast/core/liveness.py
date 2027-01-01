"""Is the process that made this claim still running?

Scenario S5: an agent declares a write intent and its terminal is closed. Without this, the
intent blocks a live agent until its TTL expires -- and the whole point of the TTL was to be
the *last* line of defence, not the first.

**A pid is not an identity.** Pids are reused, on Linux within minutes on a busy machine and
immediately on a wrapped counter, so "pid 4242 exists" answers a different question from
"the process that wrote this is still running". The creation time is what makes the pid an
identity, and it must match, which is why ``is_alive`` returns False when it has no creation
time to compare against.

**``psutil`` is optional.** It is the only way to read a process creation time portably, but
it is an extra (``pip install sincelast[liveness]``) and it must not be imported at module
scope: this module is imported by every hook process, and an ``ImportError`` at import time
would take the hook down with it. Without ``psutil`` the honest answer is usually
``UNKNOWN`` -- ``os.kill(pid, 0)`` proves a pid exists and proves nothing about whose it is.
"""

from __future__ import annotations

import enum
import errno
import importlib
import os
import sys
from typing import Any

DEFAULT_TOLERANCE_S = 1.0
"""How far a reported creation time may drift and still be the same process.

Not zero. ``psutil`` derives creation time from the kernel's boot time plus the process
start ticks, and boot time is itself estimated; the same process can report a value that
differs by a fraction of a second between two reads on the same machine. A second is far
wider than that drift and far narrower than any plausible pid reuse.
"""

_UNPROBED = object()
_psutil: Any = _UNPROBED


class Liveness(enum.Enum):
    """Three answers, because two would have to lie.

    ``UNKNOWN`` is not a soft ``DEAD``. Discarding a claim needs positive evidence that the
    claimant is gone; "we could not tell" leaves the TTL in charge. The same argument the
    thesis makes for ``CoherenceState.UNKNOWN`` applies here for the same reason.
    """

    ALIVE = "alive"
    DEAD = "dead"
    UNKNOWN = "unknown"


def psutil_available() -> bool:
    """Whether the optional liveness extra is installed. ``doctor`` reports this, because a
    weaker check that nobody knows is weaker is the failure this project exists to avoid."""
    return _load_psutil() is not None


def _load_psutil() -> Any:
    """Import ``psutil`` on first use, once, and remember a failure as well as a success."""
    global _psutil
    if _psutil is _UNPROBED:
        try:
            _psutil = importlib.import_module("psutil")
        except Exception:  # pragma: no cover - import machinery, not our logic
            _psutil = None
    return _psutil


def _reset_cache() -> None:
    """Forget the import probe. For tests only."""
    global _psutil
    _psutil = _UNPROBED


def probe(
    pid: int | None, create_time: float | None, *, tolerance_s: float | None = None
) -> Liveness:
    """Classify a claimed process, distinguishing "gone" from "cannot tell".

    ``DEAD`` is returned only on positive evidence: no such pid, or a pid whose process
    started at a different time and is therefore somebody else's.
    """
    if pid is None or pid <= 0:
        return Liveness.UNKNOWN
    tolerance = DEFAULT_TOLERANCE_S if tolerance_s is None else tolerance_s
    psutil = _load_psutil()
    if psutil is not None:
        return _probe_psutil(psutil, pid, create_time, tolerance)
    return _probe_stdlib(pid, create_time)


def _probe_psutil(psutil: Any, pid: int, create_time: float | None, tolerance_s: float) -> Liveness:
    try:
        process = psutil.Process(pid)
        started = float(process.create_time())
    except psutil.NoSuchProcess:
        return Liveness.DEAD
    except (psutil.AccessDenied, OSError, ValueError):
        return Liveness.UNKNOWN
    if create_time is None:
        return Liveness.UNKNOWN
    return Liveness.ALIVE if abs(started - create_time) <= tolerance_s else Liveness.DEAD


def _probe_stdlib(pid: int, _create_time: float | None) -> Liveness:
    """The documented weaker check, used when ``psutil`` is not installed.

    ``os.kill(pid, 0)`` sends no signal and reports whether a process with that pid exists
    and is signallable. It cannot read a creation time, so it can never upgrade an answer to
    ``ALIVE`` when a creation time was recorded -- the pid may have been reused and this
    check has no way to tell -- so it returns ``DEAD`` or ``UNKNOWN`` and never ``ALIVE``.
    ``DEAD`` is the answer that matters anyway: it is what releases a claim held by a closed
    terminal.

    Never on Windows. Signal 0 is ``CTRL_C_EVENT`` there, so the same call does not ask
    whether the process exists: it presses Ctrl-C in the user's console.
    """
    if sys.platform == "win32":
        return Liveness.UNKNOWN
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return Liveness.DEAD
    except PermissionError:
        return Liveness.UNKNOWN
    except OSError as exc:  # pragma: no cover - defensive
        return Liveness.DEAD if exc.errno == errno.ESRCH else Liveness.UNKNOWN
    return Liveness.UNKNOWN


def is_alive(pid: int | None, create_time: float | None) -> bool:
    """Whether this is still the *same* process, not merely a process with that pid.

    True requires positive confirmation of both parts of the identity. Anything weaker --
    a pid with no creation time, a creation time that cannot be read, no ``psutil`` -- is
    False, because a coherence tool that says "still running" on a guess reintroduces
    exactly the silent wrongness it exists to remove.

    Callers that need to distinguish "gone" from "cannot tell" -- deciding whether to
    discard a live claim, for instance -- must use :func:`probe` instead.
    """
    if pid is None or create_time is None:
        return False
    return probe(pid, create_time) is Liveness.ALIVE


def is_dead(pid: int | None, create_time: float | None) -> bool:
    """Positive evidence the claimant is gone. The safe test for discarding a claim."""
    return probe(pid, create_time) is Liveness.DEAD
