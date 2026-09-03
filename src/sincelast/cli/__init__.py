"""Layer 5 -- CLI, hook entry point, context diff, rollcall interop. OWNER: agent 5."""

from __future__ import annotations

from collections.abc import Sequence

__all__ = ["export_rollcall_events", "main", "render_check", "render_diff"]


def main(argv: Sequence[str] | None = None) -> int:
    raise NotImplementedError


def render_check(check: object, *, color: bool = True) -> str:
    """Terminal rendering of a CoherenceCheck. Pure: value in, string out."""
    raise NotImplementedError


def render_diff(check: object, *, color: bool = True) -> str:
    """'What changed that matters to me since I last acted.' The flagship view."""
    raise NotImplementedError


def export_rollcall_events(events: Sequence[object]) -> list[dict[str, object]]:
    """Emit `rollcall`'s own ActivityEvent shape -- ``at``/``kind``/``subject``/``detail``/
    ``source``. It declares that type, ships a schema and a deserialiser for it, and never
    populates it. This fills the array, with no dependency in either direction."""
    raise NotImplementedError
