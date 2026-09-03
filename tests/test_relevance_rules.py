"""The core rule, and the purity property the whole layer rests on.

Every rule below has a positive test and a negative test naming the near miss it must not
fire on. That pairing is the point: a rule that always fires is indistinguishable from one
that works, and false positives are the specific way this product dies -- one confident false
alarm and the agent learns to skip the warning, at which point the true positives stop being
read as well.
"""

from __future__ import annotations

import ast
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from conftest import (
    T0,
    make_agent,
    make_change,
    make_observation,
    make_resource,
    make_revision,
)
from sincelast.identity import AgentIdentity
from sincelast.model import (
    Change,
    ObservationKind,
    Relevance,
    RelevanceSignal,
    Resource,
    Revision,
    Source,
)
from sincelast.relevance import classify
from sincelast.relevance.rules import (
    candidate_test_names,
    is_test_for,
    upgrade_for_write_intent,
)

LATER = T0 + timedelta(minutes=5)
MUCH_LATER = T0 + timedelta(minutes=30)


def build_change(
    *,
    resource: Resource | None = None,
    before: Revision | None,
    after: Revision | None,
    at: datetime = LATER,
    by: AgentIdentity | None = None,
) -> Change:
    """Direct construction for the created/deleted cases the conftest builder cannot express
    -- it substitutes a default whenever a side is ``None``."""
    return Change(
        resource=resource or make_resource(),
        before=before,
        after=after,
        at=at,
        by=by,
        source=Source.GIT,
    )


# --------------------------------------------------------------------- SAME_RESOURCE


def test_same_resource_read_that_changed_is_high() -> None:
    result = classify(make_observation(), make_change())
    assert result is not None
    assert result.signal is RelevanceSignal.SAME_RESOURCE
    assert result.relevance is Relevance.HIGH
    assert result.observed == make_revision("v1")
    assert result.current == make_revision("v2")


def test_a_change_to_a_file_the_agent_never_read_produces_nothing() -> None:
    """v0.1 acceptance criterion 3. The near miss for SAME_RESOURCE."""
    assert classify(make_observation(), make_change(make_resource("src/cache.ts"))) is None


def test_a_change_in_another_repository_produces_nothing() -> None:
    other = make_resource("src/auth.ts", repo_root="/home/dev/src/other-api")
    assert classify(make_observation(), make_change(other)) is None


def test_deleting_a_file_the_agent_read_invalidates_with_no_current_revision() -> None:
    deleted = build_change(before=make_revision("v1"), after=None)
    result = classify(make_observation(), deleted)
    assert result is not None
    assert result.current is None
    assert "deleted" in result.reason


# ------------------------------------------------------- hash equality, not edit count


def test_a_file_edited_and_reverted_to_what_the_agent_read_is_not_stale() -> None:
    """The agent holds ``change.after``. How many writes landed in between is irrelevant."""
    reverted = make_change(before=make_revision("v2"), after=make_revision("v1"))
    assert classify(make_observation(), reverted) is None


def test_a_change_whose_two_sides_are_equal_is_not_a_change() -> None:
    noop = make_change(before=make_revision("v9"), after=make_revision("v9"))
    assert classify(make_observation(), noop) is None


def test_a_change_with_no_sides_at_all_is_not_a_change() -> None:
    assert classify(make_observation(), build_change(before=None, after=None)) is None


def test_an_onward_change_the_agent_has_not_seen_still_invalidates() -> None:
    """v1 was read; the file has since gone v2 -> v3. The revision chain does not link the
    read to this change, so the two are tied by timestamp -- but it is still stale."""
    onward = make_change(before=make_revision("v2"), after=make_revision("v3"), at=LATER)
    result = classify(make_observation(), onward)
    assert result is not None
    assert result.relevance is Relevance.HIGH
    assert "timestamp alone" in result.reason


# ------------------------------------------------------------------- read-after-change


def test_an_observation_made_after_the_change_is_not_stale() -> None:
    """Getting this backwards produces a permanent false alarm: the change never ages out,
    so the warning never stops."""
    late_read = make_observation(at=MUCH_LATER, revision=make_revision("v7"))
    assert classify(late_read, make_change(at=LATER)) is None


def test_an_observation_made_before_the_change_is_stale() -> None:
    early_read = make_observation(at=T0, revision=make_revision("v7"))
    assert classify(early_read, make_change(at=LATER)) is not None


def test_a_read_of_the_pre_change_content_strictly_after_the_change_is_not_stale() -> None:
    """Holding ``change.before`` after the change landed can only mean the file was reverted
    by a write nobody recorded, so what the agent holds is current."""
    late_read = make_observation(at=MUCH_LATER, revision=make_revision("v1"))
    assert classify(late_read, make_change(at=LATER)) is None


def test_a_read_of_the_pre_change_content_at_the_same_instant_is_stale() -> None:
    """Revisions decide; time only breaks the ties revisions cannot. A coarse clock must not
    silence a read that demonstrably holds the superseded content."""
    tied = make_observation(at=LATER, revision=make_revision("v1"))
    assert classify(tied, make_change(at=LATER)) is not None


def test_an_unlinked_read_at_the_same_instant_stays_silent() -> None:
    """No revision evidence either way, so the tie resolves towards saying nothing."""
    tied = make_observation(at=LATER, revision=make_revision("v7"))
    assert classify(tied, make_change(at=LATER)) is None


# ------------------------------------------------------------------ self-invalidation


def test_an_agent_never_invalidates_itself() -> None:
    assert classify(make_observation(), make_change(by=make_agent())) is None


def test_a_peer_in_a_different_session_does_invalidate() -> None:
    peer = make_change(by=make_agent("sess-codex-1", provider="codex"))
    assert classify(make_observation(), peer) is not None


def test_a_subagent_is_not_its_parent_so_its_write_still_invalidates() -> None:
    """v0.1 acceptance criterion 5. The subagent's hook payload carries the PARENT's
    session_id, so a session-keyed comparison would swallow this entirely."""
    subagent = make_agent(agent_id="agent-77", agent_type="general-purpose")
    assert subagent.session_id == make_agent().session_id
    assert subagent.key != make_agent().key
    assert classify(make_observation(), make_change(by=subagent)) is not None


def test_a_subagents_own_read_is_not_invalidated_by_its_own_write() -> None:
    subagent = make_agent(agent_id="agent-77", agent_type="general-purpose")
    assert classify(make_observation(agent=subagent), make_change(by=subagent)) is None


def test_an_unattributed_change_invalidates_and_says_so() -> None:
    result = classify(make_observation(), make_change(by=None))
    assert result is not None
    assert "unattributed" in result.reason


# ------------------------------------------------------------- how the agent looked


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        (ObservationKind.READ, Relevance.HIGH),
        (ObservationKind.SEARCH, Relevance.LOW),
        (ObservationKind.LIST, Relevance.LOW),
    ],
)
def test_severity_is_capped_by_how_the_agent_consumed_the_resource(
    kind: ObservationKind, expected: Relevance
) -> None:
    result = classify(make_observation(kind=kind), make_change())
    assert result is not None
    assert result.relevance is expected


def test_a_search_hit_says_why_it_is_weak_evidence() -> None:
    result = classify(make_observation(kind=ObservationKind.SEARCH), make_change())
    assert result is not None
    assert "weak evidence" in result.reason


# ------------------------------------------------------------------ TEST_FOR_RESOURCE


def test_a_change_to_the_matching_test_file_is_medium() -> None:
    result = classify(make_observation(), make_change(make_resource("src/auth.test.ts")))
    assert result is not None
    assert result.signal is RelevanceSignal.TEST_FOR_RESOURCE
    assert result.relevance is Relevance.MEDIUM
    assert result.resource.path == "src/auth.ts"
    assert "the source file itself is unchanged" in result.reason


def test_a_change_to_an_unrelated_test_file_produces_nothing() -> None:
    assert classify(make_observation(), make_change(make_resource("src/cache.test.ts"))) is None


def test_a_test_change_the_agent_already_read_past_produces_nothing() -> None:
    late = make_observation(at=MUCH_LATER)
    assert classify(late, make_change(make_resource("src/auth.test.ts"), at=LATER)) is None


def test_a_searched_resource_caps_its_test_signal_at_low() -> None:
    observation = make_observation(kind=ObservationKind.SEARCH)
    result = classify(observation, make_change(make_resource("src/auth.test.ts")))
    assert result is not None
    assert result.relevance is Relevance.LOW


@pytest.mark.parametrize(
    ("source", "changed"),
    [
        ("src/auth.ts", "src/auth.test.ts"),
        ("src/auth.ts", "src/auth.spec.ts"),
        ("src/auth.ts", "tests/auth.test.ts"),
        ("src/auth/token.py", "tests/auth/test_token.py"),
        ("src/auth/token.py", "src/auth/token_test.py"),
        ("src/auth/token.py", "src/auth/__tests__/test_token.py"),
        ("lib/parse.go", "lib/parse_test.go"),
        ("auth.ts", "auth.test.ts"),
    ],
)
def test_test_mapping_positive(source: str, changed: str) -> None:
    assert is_test_for(source, changed)


@pytest.mark.parametrize(
    ("source", "changed", "why"),
    [
        ("src/auth.ts", "src/cache.test.ts", "different stem"),
        ("src/auth.ts", "src/authenticator.test.ts", "stem is a prefix, not the stem"),
        ("src/auth.ts", "src/auth.test.js", "different extension"),
        ("src/auth.ts", "packages/other/auth.test.ts", "unrelated tree"),
        ("src/auth.ts", "src/auth.ts", "a file is not its own test"),
        ("src/auth.test.ts", "src/auth.ts", "the source is not a test for the test"),
        ("src/auth.ts", "src/authtest.ts", "no separator before the marker"),
        ("Makefile", "test_Makefile", "no extension to match on"),
        ("src/auth.ts", "src/tests/auth.test.js", "right tree, wrong extension"),
    ],
)
def test_test_mapping_negative(source: str, changed: str, why: str) -> None:
    assert not is_test_for(source, changed), why


def test_the_candidate_list_is_closed_and_exact() -> None:
    assert candidate_test_names("auth", ".ts") == (
        "auth.test.ts",
        "auth.spec.ts",
        "auth_test.ts",
        "test_auth.ts",
    )


# ------------------------------------------------------------------------ BASE_MOVED


def base_move(
    *,
    at: datetime = LATER,
    repo_root: str | None = None,
    by: AgentIdentity | None = None,
) -> Change:
    root = make_resource(".") if repo_root is None else make_resource(".", repo_root=repo_root)
    return build_change(
        resource=root,
        before=Revision(value="a" * 40, kind="commit"),
        after=Revision(value="b" * 40, kind="commit"),
        at=at,
        by=by,
    )


def test_head_moving_under_the_agent_is_medium() -> None:
    result = classify(make_observation(), base_move())
    assert result is not None
    assert result.signal is RelevanceSignal.BASE_MOVED
    assert result.relevance is Relevance.MEDIUM
    assert result.current is None, "a base move says nothing about this file's revision"


def test_head_moving_before_the_agent_read_is_not_stale() -> None:
    assert classify(make_observation(at=MUCH_LATER), base_move()) is None


def test_head_moving_in_another_repository_produces_nothing() -> None:
    assert classify(make_observation(), base_move(repo_root="/home/dev/src/other-api")) is None


def test_an_agent_moving_its_own_head_does_not_invalidate_itself() -> None:
    assert classify(make_observation(), base_move(by=make_agent())) is None


# ------------------------------------------------------------------- honesty invariants


ALL_CASES = [
    (make_observation(), make_change()),
    (make_observation(kind=ObservationKind.SEARCH), make_change()),
    (make_observation(kind=ObservationKind.LIST), make_change()),
    (make_observation(), make_change(make_resource("src/auth.test.ts"))),
    (make_observation(), base_move()),
    (make_observation(), build_change(before=make_revision("v1"), after=None)),
    (make_observation(), make_change(by=None)),
]


def test_different_symbol_is_never_emitted() -> None:
    """v0.1 has no symbol tracking. A signal claiming knowledge the implementation does not
    have is worse than a missing one."""
    for observation, change in ALL_CASES:
        result = classify(observation, change)
        if result is not None:
            assert result.signal is not RelevanceSignal.DIFFERENT_SYMBOL
            assert result.signal is not RelevanceSignal.SAME_SYMBOL


def test_every_invalidation_carries_a_checkable_reason() -> None:
    fired = 0
    for observation, change in ALL_CASES:
        result = classify(observation, change)
        if result is not None:
            fired += 1
            assert result.reason.strip()
            assert result.resource.path in result.reason
    assert fired == len(ALL_CASES), "every case in this list is meant to fire"


def test_every_file_level_invalidation_states_the_granularity_caveat() -> None:
    """COHERENCE-THESIS.md S2: the agent read ``validateToken`` and a peer changed
    ``refreshToken`` in the same file. v0.1 cannot tell that case from S1, so it says so at
    the point of delivery rather than only in the docs."""
    result = classify(make_observation(), make_change())
    assert result is not None
    assert "may be a change to a part of the file you did not rely on" in result.reason


def test_classify_never_emits_the_write_intent_signal() -> None:
    """``classify`` is handed one observation against one change and never sees intents. The
    upgrade to WRITE_INTENT_OVERLAP is `build_check`'s, precisely so this stays per-pair."""
    for observation, change in ALL_CASES:
        result = classify(observation, change)
        if result is not None:
            assert result.signal is not RelevanceSignal.WRITE_INTENT_OVERLAP


def test_the_write_intent_upgrade_keeps_everything_but_severity_signal_and_reason() -> None:
    original = classify(make_observation(), make_change())
    assert original is not None
    upgraded = upgrade_for_write_intent(original)
    assert upgraded.relevance is Relevance.CRITICAL
    assert upgraded.signal is RelevanceSignal.WRITE_INTENT_OVERLAP
    assert upgraded.reason.startswith(original.reason), "the original explanation is appended to"
    assert upgraded.resource == original.resource
    assert upgraded.observed == original.observed
    assert upgraded.current == original.current
    assert upgraded.change == original.change
    assert upgraded.observed_at == original.observed_at
    assert original.relevance is Relevance.HIGH, "the input is frozen and untouched"


def test_the_write_intent_upgrade_ignores_the_weak_observation_cap() -> None:
    """The cap exists because a grep hit is poor evidence the agent understood the file. A
    declared intent to write that same file is strong evidence it is about to act anyway."""
    searched = classify(make_observation(kind=ObservationKind.SEARCH), make_change())
    assert searched is not None and searched.relevance is Relevance.LOW
    assert upgrade_for_write_intent(searched).relevance is Relevance.CRITICAL


def test_classify_is_deterministic() -> None:
    for observation, change in ALL_CASES:
        assert classify(observation, change) == classify(observation, change)


# ------------------------------------------------------------------------- purity


PACKAGE = Path(__file__).resolve().parents[1] / "src" / "sincelast" / "relevance"

ALLOWED_IMPORT_ROOTS = frozenset(
    {"__future__", "collections", "dataclasses", "datetime", "enum", "re", "typing"}
)
BANNED_ATTRIBUTE_CALLS = frozenset(
    {"now", "utcnow", "today", "fromtimestamp", "time", "monotonic", "perf_counter"}
)
BANNED_NAME_CALLS = frozenset({"open", "input", "eval", "exec", "compile", "__import__"})
LIVENESS_ATTRIBUTES = frozenset({"pid", "create_time"})
"""``AgentIdentity`` carries these so a *store* can decide whether a claimant still exists.
This layer must never read them: process liveness is I/O, and an intent's TTL is the only
expiry rule here."""


def relevance_modules() -> list[Path]:
    files = sorted(PACKAGE.glob("*.py"))
    assert files, "the relevance package should not be empty"
    return files


@pytest.mark.parametrize("path", relevance_modules(), ids=lambda p: p.name)
def test_the_relevance_package_imports_nothing_impure(path: Path) -> None:
    """No clock, no filesystem, no network, no subprocess -- checked, not promised.

    An allowlist rather than a banned list, because the failure mode is the module nobody
    thought to ban.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in ALLOWED_IMPORT_ROOTS, f"{path.name} imports {alias.name}"
        elif isinstance(node, ast.ImportFrom) and not node.level:
            root = (node.module or "").split(".")[0]
            assert root in ALLOWED_IMPORT_ROOTS, f"{path.name} imports from {node.module}"


@pytest.mark.parametrize("path", relevance_modules(), ids=lambda p: p.name)
def test_the_relevance_package_never_reads_a_clock(path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute):
            assert func.attr not in BANNED_ATTRIBUTE_CALLS, (
                f"{path.name} calls .{func.attr}(); anything time-relative takes `now`"
            )
        elif isinstance(func, ast.Name):
            assert func.id not in BANNED_NAME_CALLS, f"{path.name} calls {func.id}()"


@pytest.mark.parametrize("path", relevance_modules(), ids=lambda p: p.name)
def test_the_relevance_package_never_consults_process_liveness(path: Path) -> None:
    """A structural guard, not a comment.

    ``AgentIdentity`` carries ``pid`` and ``create_time`` precisely so that something can
    decide whether a claimant is still alive -- and the pair is needed rather than the pid
    alone, because a pid can be recycled. That decision is a store's, not this layer's:
    liveness is I/O, and this package is pure. If it ever leaked in here, a fixture agent
    whose pid exists on no machine would be silently discarded and the rule it was meant to
    exercise would never run.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in LIVENESS_ATTRIBUTES, (
                f"{path.name} reads .{node.attr}; liveness belongs to the store, not here"
            )
