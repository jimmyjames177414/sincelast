"""Layer 1 -- provider integration. OWNER: implementation agent 1.

Turns provider hook payloads into `Event`s. The signatures below are fixed by the principal.
"""

from __future__ import annotations

from typing import Any

from ..config import Config
from ..events import Event
from ..identity import AgentIdentity

__all__ = ["identity_from_payload", "install_plan", "translate_hook", "verify_hooks"]


def identity_from_payload(payload: dict[str, Any]) -> AgentIdentity | None:
    """Build an identity from a hook payload.

    ``agent_id`` MUST be carried when present: a subagent's payload repeats its parent's
    ``session_id``, so identity keyed on session alone merges a parent with its children.
    """
    raise NotImplementedError


def translate_hook(config: Config, payload: dict[str, Any]) -> list[Event]:
    """Map one hook payload to zero or more events. Pure: no I/O, no clock beyond the
    payload's own timestamps where present."""
    raise NotImplementedError


def install_plan(config: Config, project_dir: str) -> list[str]:
    """Human-readable steps to install hooks for a project. Never writes silently."""
    raise NotImplementedError


def verify_hooks(config: Config, project_dir: str) -> tuple[bool, list[str]]:
    """Prove hooks actually fire, by observing a real event -- not by reading config text.

    Hook failure is silent in at least four ways (untrusted directory, trust dialog skipped
    under ``-p``, settings that fail validation ignored without error, and matchers that
    match nothing). A coherence tool that is silently not running is worse than none.
    """
    raise NotImplementedError
