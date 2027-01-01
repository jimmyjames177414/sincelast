"""Terminal rendering. Pure: value in, string out.

Nothing here touches the filesystem, git, a socket or the clock, and nothing here imports
another implementation layer. That is what lets the flagship view be tested entirely from
fixtures, and what stops a rendering bug from being able to block an agent.

Three rules are load-bearing:

**The suppressed count is always printed, including zero.** A suppressed line is how the
user sees the filter working. Without it they cannot tell "nothing was relevant" from
"nothing ran", and those are different answers.

**``degraded`` reasons are always shown, and suppress the word COHERENT.** A confident
COHERENT from a system that cannot see is the worst possible output, so a check that
carries degradation reads ``UNVERIFIED`` even when it found nothing.

**Colour only when asked, ASCII always.** No glyph outside ASCII is emitted, and
``encode_safe`` gives a caller a last-resort conversion for a console whose encoding cannot
carry text that arrived in the data.
"""

from __future__ import annotations

import textwrap
from collections.abc import Sequence

from ..model import CoherenceCheck, Conflict, Invalidation, Relevance, Revision

__all__ = [
    "DEMO_BANNER",
    "encode_safe",
    "render_check",
    "render_diff",
    "render_injection",
    "short_revision",
]

DEMO_BANNER = (
    "================================================================================\n"
    "  DEMO DATA - synthetic. Nothing here was observed on this machine.\n"
    "================================================================================"
)

WIDTH = 96
_LABEL_W = 8
_INDENT = " " * (2 + _LABEL_W)


def _label(text: str) -> str:
    """Severity padded to the column, with at least one space after it.

    ``CRITICAL`` is exactly the column width, so plain ``ljust`` ran it into the path:
    ``CRITICALsrc/auth.ts``. HIGH and MEDIUM keep the documented 8-column form; the one
    label that cannot fit overflows by a single space rather than widening every row.
    """
    return text.ljust(_LABEL_W) if len(text) < _LABEL_W else text + " "


_RESET = "\033[0m"
_BOLD = "\033[1m"
_DIM = "\033[2m"
_RED = "\033[31m"
_YELLOW = "\033[33m"
_GREEN = "\033[32m"

_RELEVANCE_COLOR = {
    Relevance.CRITICAL: _RED,
    Relevance.HIGH: _RED,
    Relevance.MEDIUM: _YELLOW,
    Relevance.LOW: _DIM,
    Relevance.NONE: _DIM,
}


def short_revision(revision: Revision | None) -> str:
    """A revision short enough to read in a warning, never so short it is ambiguous.

    ``None`` renders as ``unknown`` rather than an empty string: "we could not read the
    current revision" must be visible, not silently blank.
    """
    if revision is None:
        return "unknown"
    value = revision.value
    _, _, digest = value.partition(":")
    return (digest or value)[:7] or "unknown"


def encode_safe(text: str, encoding: str | None) -> str:
    """Drop what a console cannot encode, rather than raising in the agent's path.

    Reasons and paths arrive from the data, so they can carry characters a legacy console
    encoding has no room for. Losing an accent is acceptable; a ``UnicodeEncodeError``
    thrown while warning an agent is not.
    """
    if not encoding:
        return text
    try:
        text.encode(encoding)
    except (LookupError, UnicodeEncodeError):
        try:
            return text.encode(encoding, "replace").decode(encoding, "replace")
        except (LookupError, UnicodeError):
            return text.encode("ascii", "replace").decode("ascii")
    return text


def _paint(text: str, code: str, *, color: bool) -> str:
    return f"{code}{text}{_RESET}" if color and code else text


def _wrap(text: str, indent: str, subsequent: str | None = None) -> list[str]:
    body = " ".join(text.split())
    if not body:
        return []
    # Neither breaking on hyphens nor splitting long words: a repository path is one token,
    # and a reason that chops ``/home/dev/src/web-api`` across three lines is harder to read
    # than one that overflows the margin.
    return textwrap.wrap(
        body,
        width=WIDTH,
        initial_indent=indent,
        subsequent_indent=subsequent or indent,
        break_long_words=False,
        break_on_hyphens=False,
    ) or [indent + body]


def _headline(check: CoherenceCheck) -> str:
    if not check.coherent:
        return "NEEDS ATTENTION"
    if check.degraded:
        return "UNVERIFIED"
    return "NOTHING TO COMPARE" if check.notes else "COHERENT"


def _headline_color(check: CoherenceCheck) -> str:
    if not check.coherent:
        return _RELEVANCE_COLOR.get(check.worst, _RED)
    return _YELLOW if check.degraded else _GREEN


def _invalidation_lines(inv: Invalidation, *, color: bool) -> list[str]:
    label = _label(inv.relevance.value)
    head = "  " + _paint(label, _RELEVANCE_COLOR[inv.relevance], color=color) + inv.resource.path
    lines = [head]
    lines.extend(_wrap(inv.reason, _INDENT))
    return lines


def _conflict_lines(conflict: Conflict, *, color: bool) -> list[str]:
    label = _label(conflict.relevance.value)
    head = (
        "  "
        + _paint(label, _RELEVANCE_COLOR[conflict.relevance], color=color)
        + f"{conflict.kind.value}  {conflict.summary}"
    )
    lines = [head]
    lines.extend(_wrap(conflict.reason, _INDENT))
    return lines


def _suppressed_line(check: CoherenceCheck) -> str:
    plural = "" if check.suppressed == 1 else "s"
    return f"  {check.suppressed} peer event{plural} suppressed as irrelevant"


def _degraded_lines(check: CoherenceCheck, *, color: bool) -> list[str]:
    lines = [line for note in check.notes for line in ["", *_wrap(note, "  ")]]
    if not check.degraded:
        return lines
    lines += ["", "  " + _paint("DEGRADED", _YELLOW, color=color)]
    for reason in check.degraded:
        lines.extend(_wrap(reason, "  - ", "    "))
    return lines


def _banner_lines(demo: bool) -> list[str]:
    return [DEMO_BANNER, ""] if demo else []


def _limited(
    items: Sequence[Invalidation], limit: int | None
) -> tuple[Sequence[Invalidation], int]:
    if limit is None or limit <= 0 or len(items) <= limit:
        return items, 0
    return items[:limit], len(items) - limit


def render_check(
    check: CoherenceCheck, *, color: bool = True, demo: bool = False, limit: int | None = 5
) -> str:
    """'Is it safe for this agent to do this now?' Invalidations and conflicts together."""
    shown, hidden = _limited(check.invalidations, limit)
    lines = _banner_lines(demo)
    lines.append(
        _paint(_headline(check), _headline_color(check), color=color)
        + f"  {check.action.value}  {check.agent.display}  {check.at.isoformat()}"
    )

    if shown:
        lines.append("")
        for inv in shown:
            lines.extend(_invalidation_lines(inv, color=color))
        if hidden:
            lines.append(f"  ... and {hidden} more invalidation{'' if hidden == 1 else 's'}")

    if check.conflicts:
        lines.append("")
        lines.append("  " + _paint("CONFLICTS", _BOLD, color=color))
        for conflict in check.conflicts:
            lines.extend(_conflict_lines(conflict, color=color))

    lines.append("")
    lines.append(_suppressed_line(check))
    lines.extend(_degraded_lines(check, color=color))
    return "\n".join(lines)


def render_diff(
    check: CoherenceCheck, *, color: bool = True, demo: bool = False, limit: int | None = 5
) -> str:
    """'What changed that matters to me since I last acted.' The flagship view.

    Deliberately narrower than ``render_check``: this answers what moved under the agent,
    not whether some other agent is about to collide with it. Collisions and decision
    conflicts are a property of the *action*, so they live in ``check``.
    """
    shown, hidden = _limited(check.invalidations, limit)
    lines = _banner_lines(demo)
    lines.append(_paint("WHAT CHANGED SINCE YOU LAST ACTED", _BOLD, color=color))
    lines.append("")

    if shown:
        for inv in shown:
            lines.extend(_invalidation_lines(inv, color=color))
        if hidden:
            lines.append(f"  ... and {hidden} more invalidation{'' if hidden == 1 else 's'}")
    else:
        lines.append("  nothing you read has changed")

    lines.append("")
    lines.append(_suppressed_line(check))
    lines.extend(_degraded_lines(check, color=color))
    return "\n".join(lines)


def render_injection(
    check: CoherenceCheck, *, limit: int = 3, max_chars: int = 600, max_lines: int = 8
) -> str:
    """The ``additionalContext`` string injected at ``PreToolUse``. Deliberately tiny.

    Volume is how a warning becomes invisible, and this one is spent out of the agent's own
    context window. Show the worst few, count the rest, and never echo a command string --
    a captured shell command can carry a secret and this text is handed straight back to
    the model.
    """
    # A check that could not run says so, and says nothing else. "0 of your reads may be
    # stale" reads as an all-clear, and a suppressed count of zero implies a filter that ran.
    # Both are the silent false negative this whole module exists to prevent.
    if not check.invalidations and not check.conflicts and check.degraded:
        blind = [f"sincelast: could NOT verify your reads before this {check.action.value}."]
        for reason in check.degraded[:2]:
            blind.append("  " + " ".join(reason.split())[:110])
        return "\n".join(blind)[:max_chars]

    # The headline names what was actually found. "0 of your reads may be stale" above a
    # decision conflict describes the one thing that is fine and buries the thing that is not.
    stale = len(check.invalidations)
    if stale:
        head = f"sincelast: {stale} of your reads may be stale before this {check.action.value}."
    else:
        n = len(check.conflicts)
        noun, verb = ("conflict", "applies") if n == 1 else ("conflicts", "apply")
        head = f"sincelast: {n} {noun} {verb} to this {check.action.value}."
    lines = [head]
    for inv in check.invalidations[:limit]:
        reason = " ".join(inv.reason.split())
        if len(reason) > 90:
            reason = reason[:87] + "..."
        lines.append(f"  {inv.relevance.value} {inv.resource.path} - {reason}")
    extra = len(check.invalidations) - limit
    if extra > 0:
        lines.append(f"  + {extra} more")
    if check.conflicts:
        worst = check.conflicts[0]
        hidden = len(check.conflicts) - 1
        tail = f" (+{hidden} more)" if hidden else ""
        lines.append(f"  CONFLICT {worst.kind.value}: {worst.summary}{tail}")
    plural = "" if check.suppressed == 1 else "s"
    # Only tell the agent to re-read files when files were named. The instruction is the
    # whole point of the injection, so pointing at nothing wastes the one line that matters.
    advice = " Re-read the files above first." if stale else ""
    lines.append(f"  {check.suppressed} peer event{plural} suppressed.{advice}")
    if check.degraded:
        first = " ".join(check.degraded[0].split())
        lines.append("  partial view: " + first[:80].rstrip())

    # Both bounds are enforced on the rendered text, including the elision marker, so the
    # returned string can never be one line or one character over what the caller asked for.
    text = "\n".join(lines)
    while (len(text) > max_chars or len(text.splitlines()) > max_lines) and len(lines) > 1:
        lines.pop()
        text = "\n".join([*lines, "  ..."])
    return text[:max_chars]
