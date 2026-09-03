"""The decision ledger: does a proposed action contradict a recorded constraint?

This is the rule most likely to make the whole tool ignorable, so it is the most conservative
one here. A ledger that fires on loose text similarity is strictly worse than no ledger: the
false positives arrive attached to an architectural claim, which is exactly the kind of
warning an agent learns to route around. v0.1 therefore matches *prohibitions* only, by exact
token sequence, inside a matched scope -- and stays silent everywhere else.

Pure: no clock, no I/O. The proposal is judged only against the text handed in.

The full rule, so that a reader can predict every fire and every silence:

1. ``decision.status`` must be ``ACTIVE``. Superseded and withdrawn decisions never fire.
2. Some glob in ``decision.scope`` must match some entry in ``resources``. An empty scope
   covers nothing.
3. ``decision.text`` must contain a **negation marker** from :data:`NEGATION_MARKERS` -- a
   closed list of literal token sequences. A decision phrased as a mandate ("always validate
   on the server") never fires, because deciding whether an action fails to do something
   requires understanding the action, and v0.1 does not have that.
4. The **prohibited phrase** is the tokens following the first marker, up to the end of that
   clause (clauses split on ``.`` and ``;``). After removing :data:`STOP_TOKENS` it must have
   at least two content tokens; one token is too weak to distinguish a real contradiction
   from an incidental mention.
5. Those content tokens must appear in one clause of the proposal as a **contiguous run** of
   its content tokens, in order. Presence-anywhere is not enough: "cache the results and
   refresh the tokens" must not trip a decision about caching refresh tokens.
6. The proposal must not itself negate the phrase: if a negation token appears within
   :data:`NEGATION_WINDOW` raw tokens before the run, the proposal is read as compliance and
   nothing fires.

Matching is on whole normalised tokens with no stemming, so a decision written about
"tokens" will not fire on a proposal that says "token". That is a deliberate miss. Scope
globs are matched case-sensitively against repo-relative POSIX paths.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from ..model import (
    Conflict,
    ConflictKind,
    Decision,
    DecisionStatus,
    Relevance,
    RelevanceSignal,
)
from .explain import order_conflicts

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_CLAUSE_RE = re.compile(r"[.;]")

NEGATION_MARKERS: tuple[tuple[str, ...], ...] = (
    ("do", "not"),
    ("dont",),
    ("does", "not"),
    ("doesnt",),
    ("must", "not"),
    ("mustnt",),
    ("should", "not"),
    ("shouldnt",),
    ("never",),
    ("no", "longer"),
    ("avoid",),
)
"""Closed list. A decision with none of these is not read as a prohibition and never fires."""

NEGATION_TOKENS = frozenset(
    {
        "not",
        "never",
        "no",
        "avoid",
        "without",
        "dont",
        "doesnt",
        "wont",
        "cant",
        "cannot",
        "shouldnt",
        "mustnt",
        "stop",
        "remove",
        "removing",
        "removed",
    }
)
"""Read as the proposal complying with, rather than breaching, the prohibition. Erring
towards silence: a proposal to *remove* the prohibited thing must not be flagged."""

STOP_TOKENS = frozenset(
    {
        "a",
        "an",
        "the",
        "to",
        "of",
        "in",
        "on",
        "for",
        "and",
        "or",
        "any",
        "all",
        "is",
        "are",
        "be",
        "it",
        "this",
        "that",
    }
)
"""Dropped before comparison so that "cache refresh tokens" matches "cache the refresh
tokens". Verbs are never dropped -- removing ``use`` would reduce "do not use localStorage"
to a single content token and silence it entirely."""

NEGATION_WINDOW = 3
"""How far before a matched run a negation token still counts as negating it."""

MIN_PHRASE_TOKENS = 2


# ------------------------------------------------------------------------- scope globs


def _segment_matches(pattern: str, segment: str) -> bool:
    """One path segment. ``*`` and ``?`` never cross a separator; everything else is literal.

    Character classes are not supported and are matched literally, so ``a[bc].ts`` matches
    only a file with brackets in its name. Supporting them would widen what a scope can
    silently reach, which is the wrong direction for this rule.
    """
    built = []
    for char in pattern:
        if char == "*":
            built.append("[^/]*")
        elif char == "?":
            built.append("[^/]")
        else:
            built.append(re.escape(char))
    return re.fullmatch("".join(built), segment) is not None


def _expand(pattern: Sequence[str], states: set[int]) -> set[int]:
    """Follow the zero-segment branch of every ``**`` reachable from ``states``."""
    seen: set[int] = set()
    stack = list(states)
    while stack:
        state = stack.pop()
        if state in seen:
            continue
        seen.add(state)
        if state < len(pattern) and pattern[state] == "**":
            stack.append(state + 1)
    return seen


def glob_matches(pattern: str, path: str) -> bool:
    """Deterministic glob over repo-relative POSIX paths.

    ``**`` matches zero or more whole segments, so ``src/auth/**`` covers ``src/auth`` and
    everything beneath it. ``*`` and ``?`` stay inside one segment. Evaluated as a small
    state machine rather than by recursion so that a pattern with several ``**`` cannot
    backtrack exponentially on a deep path.
    """
    cleaned = pattern.strip().lstrip("/")
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or not path:
        return False
    segments = tuple(cleaned.split("/"))
    states = _expand(segments, {0})
    for part in path.split("/"):
        nxt: set[int] = set()
        for state in states:
            if state >= len(segments):
                continue
            if segments[state] == "**":
                nxt.add(state)
            elif _segment_matches(segments[state], part):
                nxt.add(state + 1)
        states = _expand(segments, nxt)
        if not states:
            return False
    return len(segments) in states


def resources_in_scope(decision: Decision, resources: Sequence[str]) -> tuple[str, ...]:
    """Every resource covered by any of the decision's scope patterns, sorted."""
    hits = {
        resource
        for resource in resources
        for pattern in decision.scope
        if glob_matches(pattern, resource)
    }
    return tuple(sorted(hits))


def matching_pattern(decision: Decision, resource: str) -> str | None:
    for pattern in decision.scope:
        if glob_matches(pattern, resource):
            return pattern
    return None


# ------------------------------------------------------------------------- text rule


def _clauses(text: str) -> list[str]:
    return [clause for clause in _CLAUSE_RE.split(text) if clause.strip()]


def _tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower().replace("'", "").replace("\u2019", ""))


def _content(tokens: Sequence[str]) -> list[tuple[int, str]]:
    """Content tokens paired with their index in the raw token list."""
    return [(i, tok) for i, tok in enumerate(tokens) if tok not in STOP_TOKENS]


def _find_marker(tokens: Sequence[str]) -> int | None:
    """Index just past the first negation marker, or None."""
    for index in range(len(tokens)):
        for marker in NEGATION_MARKERS:
            if tuple(tokens[index : index + len(marker)]) == marker:
                return index + len(marker)
    return None


def prohibited_phrase(text: str) -> tuple[str, ...]:
    """The content tokens a prohibition forbids, or ``()`` when the text is not one.

    The first clause carrying a marker and at least :data:`MIN_PHRASE_TOKENS` content tokens
    after it wins; ties cannot arise because clauses are scanned in order.
    """
    for clause in _clauses(text):
        tokens = _tokens(clause)
        start = _find_marker(tokens)
        if start is None:
            continue
        phrase = [tok for _, tok in _content(tokens[start:])]
        if len(phrase) >= MIN_PHRASE_TOKENS:
            return tuple(phrase)
    return ()


def _run_start(haystack: Sequence[str], needle: Sequence[str]) -> int | None:
    """Index of the first contiguous occurrence of ``needle`` in ``haystack``."""
    span = len(needle)
    if span == 0 or span > len(haystack):
        return None
    for index in range(len(haystack) - span + 1):
        if tuple(haystack[index : index + span]) == tuple(needle):
            return index
    return None


def asserts_phrase(text: str, phrase: Sequence[str]) -> bool:
    """Does ``text`` propose doing ``phrase``, rather than not doing it?

    True only when some clause contains the phrase as a contiguous run of its content tokens
    with no negation token in the :data:`NEGATION_WINDOW` raw tokens preceding it.
    """
    if not phrase:
        return False
    for clause in _clauses(text):
        tokens = _tokens(clause)
        content = _content(tokens)
        start = _run_start([tok for _, tok in content], phrase)
        if start is None:
            continue
        raw_start = content[start][0]
        window = tokens[max(0, raw_start - NEGATION_WINDOW) : raw_start]
        if not any(tok in NEGATION_TOKENS for tok in window):
            return True
    return False


def detect_decision_conflicts(
    decisions: Sequence[Decision], text: str, resources: Sequence[str]
) -> list[Conflict]:
    """Proposed actions that contradict an ACTIVE decision covering the resources touched."""
    conflicts: list[Conflict] = []
    for decision in decisions:
        if decision.status is not DecisionStatus.ACTIVE:
            continue
        covered = resources_in_scope(decision, resources)
        if not covered:
            continue
        phrase = prohibited_phrase(decision.text)
        if not asserts_phrase(text, phrase):
            continue
        pattern = matching_pattern(decision, covered[0])
        conflicts.append(
            Conflict(
                kind=ConflictKind.DECISION_CONFLICT,
                relevance=Relevance.HIGH,
                summary=f"the proposed action contradicts decision {decision.id}",
                reason=(
                    f"decision {decision.id} by {decision.author.display} records "
                    f'"{decision.text.strip()}"; its scope pattern {pattern!r} covers '
                    f"{covered[0]}, and the proposal states "
                    f'"{" ".join(phrase)}" without negating it'
                ),
                subjects=covered,
                evidence=(f"decision:{decision.id}", *decision.evidence),
                signal=RelevanceSignal.DECISION_SCOPE,
            )
        )
    return order_conflicts(conflicts)
