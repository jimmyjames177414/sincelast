"""The append-only event log record. Principal-owned.

This is the one thing `rollcall` deliberately does not have -- it is stateless and
point-in-time -- and it is why the two projects cannot be merged. Coherence is a temporal
question: *what did this agent observe, and when, and has it changed since*.

Ordering and idempotency are properties of the log, not of the writer. Hooks fire
concurrently from several processes, can be retried, and can arrive out of order.
"""

from __future__ import annotations

import dataclasses
import enum
from datetime import datetime
from typing import Any


class EventKind(enum.Enum):
    SESSION_START = "session_start"
    SESSION_END = "session_end"
    TASK = "task"
    """The user's prompt text, from UserPromptSubmit. The only place free text enters."""
    OBSERVE = "observe"
    CHANGE = "change"
    WRITE_INTENT = "write_intent"
    DECISION = "decision"
    LEASE_ACQUIRE = "lease_acquire"
    LEASE_RELEASE = "lease_release"
    REFRESH = "refresh"
    NOTE = "note"


@dataclasses.dataclass(frozen=True)
class Event:
    """One durable record.

    ``seq`` is assigned by the store, never by the caller: several hook processes append
    concurrently and only the store can order them.

    ``idempotency_key`` is how a retried or duplicated hook is collapsed. Claude supplies
    ``tool_use_id`` per tool call, which is exactly the right key; where none exists the
    producer must synthesise a deterministic one from its content rather than a timestamp,
    because two events one millisecond apart are not the same event and one event delivered
    twice is.
    """

    kind: EventKind
    at: datetime
    agent_key: str
    repo_root: str
    payload: dict[str, Any]
    idempotency_key: str
    seq: int = 0
    schema: str = "sincelast/0.1"

    def to_json(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "kind": self.kind.value,
            "at": self.at.isoformat(),
            "agent_key": self.agent_key,
            "repo_root": self.repo_root,
            "idempotency_key": self.idempotency_key,
            "schema": self.schema,
            "payload": self.payload,
        }
