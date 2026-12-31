"""Provider-neutral hook vocabulary: capabilities, registrations, injection, redaction.

Three things live here because they are true of *providers in general* rather than of Claude
Code specifically, and because two of them are safety properties that must be impossible to
get wrong in one adapter and right in another.

**Capabilities are declared, never assumed.** ``Capability.UNAVAILABLE`` is a real answer and
must render as one. Codex publishes no hook surface for tool calls, so its reads are
``UNAVAILABLE`` -- not "coming soon", not silently absent from a table.

**A tool-matching hook is never registered with ``matcher: "*"``.** Probing a real machine on
2026-09-03 found a ``PostToolUse`` hook registered that way producing nothing across hundreds
of tool calls in a live session, while ``PreToolUse`` and ``UserPromptSubmit`` hooks in the
same settings file fired normally. ``HookRegistration`` rejects it in ``__post_init__``, so
the failure is a ``ContractError`` at construction rather than silence at runtime.

**Secrets are redacted before any captured string reaches an Event.** The event log is
durable and local; a pasted token in a shell command would outlive the session that leaked it.
"""

from __future__ import annotations

import dataclasses
import enum
import re
from datetime import datetime, timezone
from typing import Any

from ..errors import ContractError

__all__ = [
    "CLAUDE_CAPABILITIES",
    "CODEX_CAPABILITIES",
    "INJECTION_EVENTS",
    "READ_TOOLS",
    "REDACTION_PLACEHOLDER",
    "SHELL_TOOLS",
    "WRITE_TOOLS",
    "Capability",
    "HookRegistration",
    "ProviderCapabilities",
    "hook_command",
    "parse_timestamp",
    "pre_tool_use_output",
    "redact_secrets",
    "settings_fragment",
]


# --------------------------------------------------------------------------- capabilities


class Capability(enum.Enum):
    """How -- or whether -- a signal can be obtained from a provider."""

    HOOK = "hook"
    """The provider emits it through its own hook surface. Authoritative."""

    GIT = "git"
    """Derived from the repository. Needs no cooperation from the provider at all."""

    UNAVAILABLE = "unavailable"
    """No surface exists. Stated plainly wherever the provider appears, never smoothed
    over: a table that leaves this blank reads as 'not yet', which is a different claim."""


@dataclasses.dataclass(frozen=True)
class ProviderCapabilities:
    """What a provider can and cannot tell us, and why."""

    provider: str
    reads: Capability
    writes: Capability
    note: str

    @property
    def read_only_peer(self) -> bool:
        """True when this provider can be reported as a writer but never warned as a reader."""
        return self.reads is Capability.UNAVAILABLE and self.writes is not Capability.UNAVAILABLE

    def to_json(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "reads": self.reads.value,
            "writes": self.writes.value,
            "write_only_peer": self.read_only_peer,
            "note": self.note,
        }


CLAUDE_CAPABILITIES = ProviderCapabilities(
    provider="claude",
    reads=Capability.HOOK,
    writes=Capability.HOOK,
    note=(
        "Full participant. PostToolUse on Read/Grep/Glob is the only way an agent's reads "
        "become observable at all; writes are visible both here and in git."
    ),
)

CODEX_CAPABILITIES = ProviderCapabilities(
    provider="codex",
    reads=Capability.UNAVAILABLE,
    writes=Capability.GIT,
    note=(
        "Write-only peer. Codex publishes no hook surface and no live tool-call stream, so "
        "its reads cannot be observed. sincelast can tell Claude that Codex changed a file; "
        "it can never tell Codex that Claude did."
    ),
)


# --------------------------------------------------------------------------- registrations

READ_TOOLS = ("Read", "Grep", "Glob")
"""Read tools. Grep/Glob are weaker evidence than Read -- the agent saw that a file
matched, not what was in it."""

WRITE_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
SHELL_TOOLS = ("Bash",)

INJECTION_EVENTS = ("PreToolUse", "PostToolBatch")
"""The only two events that can put text into the agent's context. ``PostToolUse`` is
read-only and cannot inject, which is why it is used for capture only."""

_MATCHER_OK = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\|[A-Za-z_][A-Za-z0-9_]*)*$")
_MATCHER_BANNED = frozenset({"*", ".*", "**", ".+", "", "?"})


@dataclasses.dataclass(frozen=True)
class HookRegistration:
    """One line of provider settings: which event, which tools, which command.

    ``matcher`` is ``None`` for events that carry no tool (``SessionStart``, ``Stop``). For
    everything else it must be an explicit alternation of tool names. A wildcard is rejected
    here rather than debugged later, because its failure mode is silence.
    """

    event: str
    command: str
    matcher: str | None = None
    timeout_s: int = 2
    why: str = ""
    optional: bool = False
    """Not installed by default: either it costs a process spawn the v0.1 feature set does
    not yet use, or its payload shape has not been verified on a real machine."""

    def __post_init__(self) -> None:
        if not self.event.strip():
            raise ContractError("a hook registration must name an event")
        if self.matcher is None:
            return
        if self.matcher.strip() in _MATCHER_BANNED or not _MATCHER_OK.match(self.matcher):
            raise ContractError(
                f"refusing matcher {self.matcher!r} for {self.event}: a tool-matching hook "
                "must list tools explicitly (e.g. 'Read|Grep|Glob'). A wildcard matcher was "
                "observed producing no events at all across a live session, and it fails "
                "silently -- see docs/providers.md."
            )

    def to_settings_entry(self) -> dict[str, Any]:
        entry: dict[str, Any] = {}
        if self.matcher is not None:
            entry["matcher"] = self.matcher
        entry["hooks"] = [{"type": "command", "command": self.command, "timeout": self.timeout_s}]
        return entry


def hook_command(executable: str = "sincelast") -> str:
    """The command a provider runs on every registered event."""
    return f"{executable} hook"


def settings_fragment(registrations: tuple[HookRegistration, ...]) -> dict[str, Any]:
    """The ``hooks`` block to paste into a settings file. Never written by this library."""
    hooks: dict[str, list[dict[str, Any]]] = {}
    for reg in registrations:
        hooks.setdefault(reg.event, []).append(reg.to_settings_entry())
    return {"hooks": hooks}


def pre_tool_use_output(
    *,
    additional_context: str | None = None,
    system_message: str | None = None,
    permission_decision: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Build the stdout envelope that injects context at ``PreToolUse``.

    This is the whole delivery mechanism: it reaches an agent that was launched normally,
    with no wrapper and no cooperation. ``PostToolUse`` cannot do this, so it captures only.

    By default no decision is sent. sincelast reports; it does not block, and it does not
    approve either: ``allow`` makes Claude Code skip its own permission question. A tool that
    denies an edit on a heuristic would be a coordinator, which is the thing this is not.
    """
    if permission_decision is not None and permission_decision not in {
        "allow",
        "deny",
        "request_permission",
    }:
        raise ContractError(f"unknown permissionDecision {permission_decision!r}")
    specific: dict[str, Any] = {"hookEventName": "PreToolUse"}
    if permission_decision:
        specific["permissionDecision"] = permission_decision
    if reason:
        specific["permissionDecisionReason"] = reason
    if additional_context:
        specific["additionalContext"] = additional_context
    if system_message:
        specific["systemMessage"] = system_message
    return {"hookSpecificOutput": specific}


# --------------------------------------------------------------------------- redaction

REDACTION_PLACEHOLDER = "[REDACTED]"

# `(?<![A-Za-z0-9])` rather than `\b`: an underscore is a word character, so `\b` does not
# match inside `AWS_SECRET_ACCESS_KEY` and the obvious pattern misses the commonest shape.
_KEYWORD = (
    r"(?:secret[-_]?access[-_]?key|api[-_]?key|access[-_]?key|private[-_]?key|session[-_]?key"
    r"|auth[-_]?token|access[-_]?token|refresh[-_]?token|client[-_]?secret"
    r"|password|passwd|credential|secret|token|pwd)"
)
_VALUE = r"(\"[^\"]*\"|'[^']*'|\S+)"

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(rf"(?i)(?<![A-Za-z0-9])({_KEYWORD}\s*[=:]\s*){_VALUE}"),
        rf"\g<1>{REDACTION_PLACEHOLDER}",
    ),
    (
        re.compile(rf"(?i)(--{_KEYWORD}[= ]){_VALUE}"),
        rf"\g<1>{REDACTION_PLACEHOLDER}",
    ),
    (
        re.compile(r"(?i)(?<![A-Za-z0-9])(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
        rf"\g<1>{REDACTION_PLACEHOLDER}",
    ),
    (
        re.compile(r"(?i)(?<![A-Za-z0-9])([a-z][a-z0-9+.-]*://[^\s:/@]+:)[^\s@/]+(@)"),
        rf"\g<1>{REDACTION_PLACEHOLDER}\g<2>",
    ),
    (re.compile(r"(?<![A-Za-z0-9])(?:sk|rk)-[A-Za-z0-9_-]{16,}"), REDACTION_PLACEHOLDER),
    (re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{16,}"), REDACTION_PLACEHOLDER),
    (re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}"), REDACTION_PLACEHOLDER),
    (re.compile(r"(?<![A-Za-z0-9])xox[abprs]-[A-Za-z0-9-]{10,}"), REDACTION_PLACEHOLDER),
    (re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"), REDACTION_PLACEHOLDER),
    (
        re.compile(r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}"),
        REDACTION_PLACEHOLDER,
    ),
    (
        re.compile(r"(?s)-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----"),
        REDACTION_PLACEHOLDER,
    ),
)


def redact_secrets(text: str) -> str:
    """Remove credential-shaped substrings from a captured string.

    Deliberately over-eager. A redacted word in a commit message costs nothing; a token in a
    durable local log costs everything, and the log outlives the session that produced it.
    """
    if not text:
        return text
    out = text
    for pattern, replacement in _SECRET_PATTERNS:
        out = pattern.sub(replacement, out)
    return out


def parse_timestamp(value: Any) -> datetime | None:
    """A provider-supplied time as an aware UTC datetime, or None.

    Accepts ISO-8601 (with or without ``Z``) and epoch seconds or milliseconds, because
    hook payloads, session files and enrichment all use different ones. Returns None rather
    than raising: a record with an unreadable time is still a record.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = value / 1000.0 if value > 1e11 else float(value)
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str) and value.strip():
        text = value.strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None
