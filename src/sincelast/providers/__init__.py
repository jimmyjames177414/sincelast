"""Layer 1 -- provider integration. OWNER: implementation agent 1.

Turns provider hook payloads into `Event`s. The signatures below are fixed by the principal.

Claude Code is the only provider with a hook surface, so these four entry points dispatch to
`claude` and `install`. Codex is a **write-only peer** -- it publishes no hook surface and no
live tool-call stream, so `codex.observe_reads` raises rather than returning an empty list a
caller could mistake for "read nothing". Peer attribution for Codex comes from
`codex.codex_sessions`, and its file changes come from git like anyone else's.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..config import Config
from ..events import Event
from ..identity import AgentIdentity
from . import claude, codex, hookspec, install

__all__ = ["identity_from_payload", "install_plan", "translate_hook", "verify_hooks"]

HOOK_PROVIDERS = frozenset({claude.PROVIDER})
"""Providers with a hook surface. Codex is deliberately absent: it has none, and an adapter
returning empty lists would make an absent capability look like a quiet one."""


def _has_hook_surface(payload: dict[str, Any]) -> bool:
    """Whether this payload can be interpreted at all.

    An unlabelled payload is Claude's, because Claude is the only provider that can send one.
    A payload that names a different provider is refused rather than parsed as Claude's --
    guessing there would invent a read surface for a provider that has none.
    """
    named = payload.get("provider")
    return named is None or named == claude.PROVIDER


def identity_from_payload(payload: dict[str, Any]) -> AgentIdentity | None:
    """Build an identity from a hook payload.

    ``agent_id`` MUST be carried when present: a subagent's payload repeats its parent's
    ``session_id``, so identity keyed on session alone merges a parent with its children.
    """
    if not isinstance(payload, dict) or not _has_hook_surface(payload):
        return None
    return claude.identity_from_payload(payload)


def translate_hook(
    config: Config, payload: dict[str, Any], *, now: datetime | None = None
) -> list[Event]:
    """Map one hook payload to zero or more events.

    Pure: no I/O and no clock at all. The time comes from ``now`` when supplied, else from
    the payload's own timestamp; a payload with neither is not interpretable and yields
    nothing, exactly as one with no ``session_id`` does.
    """
    if not isinstance(payload, dict) or not _has_hook_surface(payload):
        return []
    return claude.translate_hook(config, payload, now=now)


def install_plan(config: Config, project_dir: str) -> list[str]:
    """Human-readable steps to install hooks for a project. Never writes silently."""
    return install.install_plan(config, project_dir)


def verify_hooks(config: Config, project_dir: str) -> tuple[bool, list[str]]:
    """Prove hooks actually fire, by observing a real event -- not by reading config text.

    Hook failure is silent in at least four ways (untrusted directory, trust dialog skipped
    under ``-p``, settings that fail validation ignored without error, and matchers that
    match nothing). A coherence tool that is silently not running is worse than none.
    """
    return install.verify_hooks(config, project_dir)


def capabilities() -> tuple[hookspec.ProviderCapabilities, ...]:
    """What each provider can and cannot be asked. Rendered wherever providers are listed,
    so an ``UNAVAILABLE`` is never a blank cell that reads as 'not yet'."""
    return (hookspec.CLAUDE_CAPABILITIES, codex.CAPABILITIES)
