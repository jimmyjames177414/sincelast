"""sincelast -- tell a coding agent what changed underneath it, before it acts.

Several agents work one repository at once. One reads a file and reasons about it; another
edits that file; the first keeps going from an understanding that is no longer true. This
records what each agent read, watches the repository for changes, and surfaces only the
changes that matter to that agent -- with the reason.

It observes rather than intermediates: agents are launched normally and never route their
state through this library.
"""

from __future__ import annotations

from .events import Event, EventKind
from .identity import AgentIdentity, content_revision, path_key, resource_key
from .model import (
    SPEC_VERSION,
    ActionKind,
    Change,
    CoherenceCheck,
    CoherenceState,
    Conflict,
    ConflictKind,
    Decision,
    DecisionStatus,
    Invalidation,
    Lease,
    Observation,
    ObservationKind,
    Relevance,
    RelevanceSignal,
    Resource,
    Revision,
    Source,
    WriteIntent,
)
from .version import __version__

__all__ = [
    "SPEC_VERSION",
    "ActionKind",
    "AgentIdentity",
    "Change",
    "CoherenceCheck",
    "CoherenceState",
    "Conflict",
    "ConflictKind",
    "Decision",
    "DecisionStatus",
    "Event",
    "EventKind",
    "Invalidation",
    "Lease",
    "Observation",
    "ObservationKind",
    "Relevance",
    "RelevanceSignal",
    "Resource",
    "Revision",
    "Source",
    "WriteIntent",
    "__version__",
    "content_revision",
    "path_key",
    "resource_key",
]
