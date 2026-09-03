"""Configuration. Every field has a working default: the tool must be useful with none."""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path


def default_state_dir() -> Path:
    """Where the event log lives. Documented in SECURITY.md because it records paths,
    branch names and prompt text -- all local, all potentially sensitive."""
    env = os.environ.get("SINCELAST_HOME")
    if env:
        return Path(env)
    base = os.environ.get("XDG_STATE_HOME") or os.environ.get("LOCALAPPDATA")
    return Path(base or Path.home() / ".local" / "state") / "sincelast"


@dataclasses.dataclass(frozen=True)
class Config:
    state_dir: Path = dataclasses.field(default_factory=default_state_dir)

    dependency_ttl_s: float = 7200.0
    """How long a read stays a live dependency. An observation from four hours ago is
    history, not something the agent is still reasoning from."""

    write_intent_ttl_s: float = 900.0
    lease_ttl_s: float = 600.0

    heartbeat_stale_s: float = 300.0
    """After this with no event and no live process, a session is presumed gone."""

    max_invalidations_shown: int = 5
    """Volume is how a warning becomes invisible. Show the worst, count the rest."""

    min_relevance_to_report: str = "MEDIUM"
    capture_task_text: bool = True
    """UserPromptSubmit text. Opt-out, because it is the user's own words."""

    check_on_actions: tuple[str, ...] = ("edit", "commit", "merge", "deploy", "migrate", "delete")
    timeout_s: float = 2.0
    """Hard ceiling for anything on the agent's critical path. A coherence check that
    delays the loop is a tax on the thing it protects."""
