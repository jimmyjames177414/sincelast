"""The core rule: does this peer change invalidate this observation, and how much.

Pure. No clock, no filesystem, no network, no subprocess. Everything time-relative is
decided from the timestamps already carried on the ``Observation`` and the ``Change``.

The whole product lives in the ``None`` returns. Detecting that a file moved is arithmetic;
deciding that *this* agent should be interrupted about it is the hard part, and it is the
part a coordinator-based system never has to solve, because with a coordinator every peer
write to a held artifact is relevant by construction. Here a peer touches hundreds of files
this agent does not care about, so a rule that fires too eagerly is not merely noisy -- one
confident false alarm teaches an agent to ignore the tool permanently, at which point the
true positives stop being read too.

Four decisions in here are load-bearing and each has a negative test beside its positive one:

1. **An observation made after the change is not stale.** Getting this backwards produces a
   permanent false alarm -- the change never ages out, so the warning never stops.
2. **Hash equality, not edit count.** A file edited and reverted to what the agent read is
   not stale, no matter how many writes landed in between.
3. **An agent never invalidates itself**, compared on ``AgentIdentity.key`` rather than on
   ``session_id``, because a subagent's hook payload carries its *parent's* session id.
4. **``DIFFERENT_SYMBOL`` is never emitted.** v0.1 has no symbol tracking, and a signal that
   claims knowledge the implementation does not have is worse than a missing one.
"""

from __future__ import annotations

import dataclasses

from ..model import (
    Change,
    Invalidation,
    Observation,
    ObservationKind,
    Relevance,
    RelevanceSignal,
    Revision,
)
from .explain import GRANULARITY_CAVEAT, cap, describe_agent, describe_revision
from .explain import observation_strength as _strength

REPO_ROOT_PATH = "."
"""``identity.resource_key`` returns ``"."`` for the repository root itself, so a Change on
that pseudo-resource is how a base move -- HEAD moving under the agent -- arrives here."""

TEST_DIR_SEGMENTS = frozenset({"test", "tests", "__tests__", "spec", "specs"})
"""Directory names ignored when deciding whether two files live in matching trees."""

SOURCE_ROOT_SEGMENTS = frozenset({"src", "lib", "app"})
"""At most one leading segment from this set is dropped from each side, so that
``src/auth/token.py`` and ``tests/auth/test_token.py`` line up without ``src/a`` and
``lib/b`` colliding."""


# --------------------------------------------------------------- test-for-resource mapping


def _split_dir(path: str) -> tuple[str, str]:
    head, _, base = path.rpartition("/")
    return head, base


def _split_ext(base: str) -> tuple[str, str]:
    stem, dot, ext = base.rpartition(".")
    return (base, "") if not dot else (stem, "." + ext)


def _normalise_dir(directory: str) -> tuple[str, ...]:
    segments = [s for s in directory.split("/") if s and s not in TEST_DIR_SEGMENTS]
    if segments and segments[0] in SOURCE_ROOT_SEGMENTS:
        segments = segments[1:]
    return tuple(segments)


def candidate_test_names(stem: str, ext: str) -> tuple[str, ...]:
    """The only four basenames v0.1 will accept as a test for ``stem + ext``.

    Deliberately a closed list of exact strings rather than a substring or fuzzy rule. The
    cost of missing ``AuthTest.java`` is a signal that does not fire; the cost of a loose
    rule is a signal that fires on unrelated files, and only one of those is recoverable.
    """
    return (f"{stem}.test{ext}", f"{stem}.spec{ext}", f"{stem}_test{ext}", f"test_{stem}{ext}")


def is_test_for(source_path: str, changed_path: str) -> bool:
    """Is ``changed_path`` plausibly a test covering ``source_path``?

    Three conditions, all required:

    * the extensions are identical -- ``auth.ts`` is not covered by ``auth.test.js``;
    * the changed basename is one of :func:`candidate_test_names` for the source's stem, matched
      as an exact string;
    * the two directories agree after removing every ``test``/``tests``/``__tests__``/
      ``spec``/``specs`` segment and dropping at most one leading ``src``/``lib``/``app``.

    Known conservative misses, stated rather than papered over: the Maven layout
    (``src/main/java`` against ``src/test/java``) does not line up under the single leading
    drop, and ``AuthTest.java``-style suffixes are not in the candidate list. Both are
    silence, which is the failure this rule is tuned for.
    """
    if source_path == changed_path:
        return False
    source_dir, source_base = _split_dir(source_path)
    changed_dir, changed_base = _split_dir(changed_path)
    stem, ext = _split_ext(source_base)
    if not ext or not stem:
        return False
    if not changed_base.endswith(ext):
        return False
    if changed_base not in candidate_test_names(stem, ext):
        return False
    return _normalise_dir(source_dir) == _normalise_dir(changed_dir)


# --------------------------------------------------------------------------- the rule


def _is_self(observation: Observation, change: Change) -> bool:
    """An agent's own writes are not peer changes.

    Compared on ``AgentIdentity.key``, which carries ``agent_id``. Comparing on
    ``session_id`` would fold a subagent into its parent -- they share one session id -- and
    silently swallow every invalidation a subagent causes for the agent that spawned it.
    """
    return change.by is not None and change.by.key == observation.agent.key


def _is_real_change(change: Change) -> bool:
    """A Change whose two sides are the same revision moved nothing."""
    if change.before is None and change.after is None:
        return False
    return not (
        change.before is not None
        and change.after is not None
        and change.before.value == change.after.value
    )


def _same_value(left: Revision | None, right: Revision) -> bool:
    return left is not None and left.value == right.value


def _how_read(observation: Observation) -> str:
    if observation.kind is ObservationKind.SEARCH:
        return "matched a search you ran over"
    if observation.kind is ObservationKind.LIST:
        return "appeared in a listing you took of"
    if observation.kind is ObservationKind.WRITE:
        return "wrote"
    return "read"


def _weak_evidence_note(observation: Observation) -> str:
    if observation.kind in (ObservationKind.READ, ObservationKind.WRITE):
        return ""
    return (
        "; a search or listing hit shows only that the file matched, not what it contains, "
        "so this is weak evidence that you were relying on it"
    )


def _same_resource(observation: Observation, change: Change) -> Invalidation | None:
    """The agent consumed exactly this resource and it moved.

    Revisions decide; time breaks the ties revisions cannot. In order:

    * the agent already holds ``change.after`` -- nothing to say, and this is what makes an
      edit-and-revert silent, since hash equality is the test, not the number of writes;
    * the agent holds ``change.before`` -- stale, unless it read *strictly after* the change
      landed, which can only mean the file was reverted by a write we did not record;
    * neither side matches -- fall back to timestamps, and stay silent on a tie.
    """
    observed = observation.revision
    if _same_value(change.after, observed):
        return None

    holds_before = _same_value(change.before, observed)
    if holds_before and observation.at > change.at:
        return None
    if not holds_before and observation.at >= change.at:
        return None

    actor = describe_agent(change.by)
    verb = _how_read(observation)
    now_at = describe_revision(change.after)
    became = "deleted it" if change.after is None else f"changed it to {now_at}"
    if holds_before:
        basis = ""
    else:
        basis = (
            "; the revision chain does not link your read to this change, so the two are "
            "tied together by timestamp alone"
        )
    reason = (
        f"you {verb} {observation.resource.path} at {describe_revision(observed)} and "
        f"{actor} {became}{basis}{_weak_evidence_note(observation)}; {GRANULARITY_CAVEAT}"
    )
    return Invalidation(
        agent=observation.agent,
        resource=observation.resource,
        observed=observed,
        current=change.after,
        change=change,
        relevance=cap(Relevance.HIGH, _strength(observation.kind)),
        signal=RelevanceSignal.SAME_RESOURCE,
        reason=reason,
        observed_at=observation.at,
    )


def _base_moved(observation: Observation, change: Change) -> Invalidation | None:
    """HEAD moved under the agent.

    Only a git-derived scan sees this: a session running ``git checkout`` in the shared
    primary tree swaps the working tree out from under every other session, and the hook
    payload carries the command string but never its effects. ``current`` is left ``None``
    because a base move says nothing about whether *this* file moved with it, and inventing
    a revision here would be a claim rather than an observation.
    """
    if observation.at >= change.at:
        return None
    actor = describe_agent(change.by)
    reason = (
        f"the repository base moved from {describe_revision(change.before)} to "
        f"{describe_revision(change.after)} under you ({actor}) after you "
        f"{_how_read(observation)} {observation.resource.path}; that file may or may not "
        f"have moved with it, which is why this is not reported at the strength of a change "
        f"seen directly on the file"
    )
    return Invalidation(
        agent=observation.agent,
        resource=observation.resource,
        observed=observation.revision,
        current=None,
        change=change,
        relevance=cap(Relevance.MEDIUM, _strength(observation.kind)),
        signal=RelevanceSignal.BASE_MOVED,
        reason=reason,
        observed_at=observation.at,
    )


def _test_for_resource(observation: Observation, change: Change) -> Invalidation | None:
    """A test that plausibly covers a resource the agent read has changed.

    ``current`` is the revision the agent already holds, because the source file itself did
    not move -- the reason says so explicitly so that the pairing is not read as a claim
    about the file's content.
    """
    if observation.at >= change.at:
        return None
    actor = describe_agent(change.by)
    reason = (
        f"{actor} changed {change.resource.path}, which by the naming convention is a test "
        f"for {observation.resource.path} -- a file you {_how_read(observation)} at "
        f"{describe_revision(observation.revision)}; the source file itself is unchanged, so "
        f"what may have moved is what is expected of it"
    )
    return Invalidation(
        agent=observation.agent,
        resource=observation.resource,
        observed=observation.revision,
        current=observation.revision,
        change=change,
        relevance=cap(Relevance.MEDIUM, _strength(observation.kind)),
        signal=RelevanceSignal.TEST_FOR_RESOURCE,
        reason=reason,
        observed_at=observation.at,
    )


WRITE_INTENT_UPGRADE_NOTE = (
    "; you also hold a live write intent on this resource, so you are about to write from an "
    "understanding that has already moved -- the strongest case this tool can make"
)


def upgrade_for_write_intent(invalidation: Invalidation) -> Invalidation:
    """Raise an invalidation to CRITICAL because the agent is about to write that resource.

    ``classify`` cannot make this call: it sees one observation against one change and never
    sees write intents. The upgrade therefore happens in ``build_check``, which does -- but it
    is a relevance rule rather than a rendering choice, so it lives here beside its siblings
    and stays a pure function of the invalidation it is handed.

    The weak-observation cap is deliberately *not* re-applied. That cap exists because a grep
    hit is poor evidence the agent understood the file; a declared intent to write the same
    file is strong evidence it is about to act on it either way.
    """
    return dataclasses.replace(
        invalidation,
        relevance=Relevance.CRITICAL,
        signal=RelevanceSignal.WRITE_INTENT_OVERLAP,
        reason=invalidation.reason + WRITE_INTENT_UPGRADE_NOTE,
    )


def classify(observation: Observation, change: Change) -> Invalidation | None:
    """Decide whether a peer change invalidates one observation, and how much it matters.

    Signals are tried strongest first and are mutually exclusive by construction: a change
    is either on the observed resource, on the repository root pseudo-resource, or on some
    other path. ``DIFFERENT_SYMBOL`` never appears -- see the module docstring.
    """
    if _is_self(observation, change):
        return None
    if not _is_real_change(change):
        return None

    observed_resource, changed_resource = observation.resource, change.resource
    if changed_resource.key == observed_resource.key:
        return _same_resource(observation, change)
    if changed_resource.repo_root != observed_resource.repo_root:
        return None
    if changed_resource.path == REPO_ROOT_PATH:
        return _base_moved(observation, change)
    if is_test_for(observed_resource.path, changed_resource.path):
        return _test_for_resource(observation, change)
    return None
