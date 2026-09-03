"""Layer 5 -- CLI, hook entry point, context diff, rollcall interop. OWNER: agent 5.

The four functions below are the layer's public surface and their signatures are fixed by
the principal. Everything real lives in the sibling modules; these delegate.

``check`` is typed ``object`` in the contract rather than ``CoherenceCheck`` so a caller can
use this module without importing the model. The casts are where that widening is paid back.

**The sibling modules are imported here, at the top, deliberately.** ``cli/main.py`` and the
package attribute ``cli.main`` collide by name, and importing a submodule binds it onto its
parent package -- so a lazy ``from .main import main`` inside the function body replaces
``sincelast.cli.main`` with the *module* the first time the function runs, and every
subsequent call raises. Importing first and defining second means the function wins and
keeps winning; a later ``import sincelast.cli.main`` from anywhere else is a ``sys.modules``
hit that does not re-bind. None of these modules import ``core``, ``gitscan``, ``relevance``
or ``providers`` at module scope, so this costs nothing and ``--help`` still works while
those layers are unimplemented.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, cast

from . import interop as _interop
from . import main as _main_module
from . import render as _render

if TYPE_CHECKING:
    from ..events import Event
    from ..model import CoherenceCheck

__all__ = ["export_rollcall_events", "main", "render_check", "render_diff"]


def main(argv: Sequence[str] | None = None) -> int:
    return _main_module.main(argv)


def render_check(check: object, *, color: bool = True) -> str:
    """Terminal rendering of a CoherenceCheck. Pure: value in, string out."""
    return _render.render_check(cast("CoherenceCheck", check), color=color)


def render_diff(check: object, *, color: bool = True) -> str:
    """'What changed that matters to me since I last acted.' The flagship view."""
    return _render.render_diff(cast("CoherenceCheck", check), color=color)


def export_rollcall_events(events: Sequence[object]) -> list[dict[str, object]]:
    """Emit `rollcall`'s own ActivityEvent shape -- ``at``/``kind``/``subject``/``detail``/
    ``source``. It declares that type, ships a schema and a deserialiser for it, and never
    populates it. This fills the array, with no dependency in either direction."""
    return _interop.export_rollcall_events(cast("Sequence[Event]", events))
