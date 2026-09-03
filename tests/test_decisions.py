"""The decision ledger, and the glob that scopes it.

This is the rule most able to discredit the whole tool, because its false positives arrive
attached to an architectural claim. The negatives below are therefore the important half: a
mandate, a superseded decision, an out-of-scope resource, a complying proposal, a scattered
mention and a singular/plural near miss must all stay silent.
"""

from __future__ import annotations

import dataclasses

import pytest

from conftest import make_agent, make_decision
from sincelast.model import ConflictKind, DecisionStatus, Relevance, RelevanceSignal
from sincelast.relevance import detect_decision_conflicts
from sincelast.relevance.decisions import (
    asserts_phrase,
    glob_matches,
    prohibited_phrase,
)

AUTH_FILE = ["src/auth/session.ts"]
PROPOSAL = "add a redis layer so we cache refresh tokens between requests"


# ------------------------------------------------------------------------- positive


def test_a_proposal_that_does_the_prohibited_thing_conflicts() -> None:
    conflicts = detect_decision_conflicts([make_decision()], PROPOSAL, AUTH_FILE)
    assert len(conflicts) == 1
    assert conflicts[0].kind is ConflictKind.DECISION_CONFLICT
    assert conflicts[0].relevance is Relevance.HIGH
    assert conflicts[0].signal is RelevanceSignal.DECISION_SCOPE
    assert conflicts[0].subjects == ("src/auth/session.ts",)
    assert "decision:dec-1" in conflicts[0].evidence
    assert "tests/auth/rotation.test.ts" in conflicts[0].evidence
    assert "Do not cache refresh tokens." in conflicts[0].reason


def test_stop_words_between_the_content_tokens_still_match() -> None:
    proposal = "we will cache the refresh tokens in redis"
    assert detect_decision_conflicts([make_decision()], proposal, AUTH_FILE) != []


def test_two_matching_decisions_produce_two_conflicts_in_a_stable_order() -> None:
    second = dataclasses.replace(make_decision(), id="dec-2")
    forwards = detect_decision_conflicts([make_decision(), second], PROPOSAL, AUTH_FILE)
    backwards = detect_decision_conflicts([second, make_decision()], PROPOSAL, AUTH_FILE)
    assert len(forwards) == 2
    assert forwards == backwards


@pytest.mark.parametrize(
    "text",
    [
        "Do not cache refresh tokens.",
        "Don't cache refresh tokens.",
        "Never cache refresh tokens.",
        "We must not cache refresh tokens.",
        "Services should not cache refresh tokens.",
        "Avoid caching refresh tokens; use the rotation endpoint.",
    ],
)
def test_every_negation_marker_is_recognised(text: str) -> None:
    phrase = prohibited_phrase(text)
    assert len(phrase) >= 2, text


# ------------------------------------------------------------------------- negative


@pytest.mark.parametrize("status", [DecisionStatus.SUPERSEDED, DecisionStatus.WITHDRAWN])
def test_a_decision_that_is_not_active_never_fires(status: DecisionStatus) -> None:
    retired = dataclasses.replace(make_decision(), status=status)
    assert detect_decision_conflicts([retired], PROPOSAL, AUTH_FILE) == []


def test_a_resource_outside_the_scope_never_fires() -> None:
    assert detect_decision_conflicts([make_decision()], PROPOSAL, ["src/cache.ts"]) == []


def test_an_empty_scope_covers_nothing() -> None:
    unscoped = dataclasses.replace(make_decision(), scope=())
    assert detect_decision_conflicts([unscoped], PROPOSAL, AUTH_FILE) == []


def test_no_resources_at_all_fires_nothing() -> None:
    assert detect_decision_conflicts([make_decision()], PROPOSAL, []) == []


def test_a_mandate_is_not_a_prohibition_and_never_fires() -> None:
    """Deciding whether an action fails to do something needs an understanding of the action
    that v0.1 does not have, so mandates are silent rather than guessed at."""
    mandate = make_decision("Always validate the session on the server.")
    assert prohibited_phrase(mandate.text) == ()
    assert detect_decision_conflicts([mandate], "validate on the client", AUTH_FILE) == []


def test_a_proposal_that_negates_the_phrase_is_compliance_not_conflict() -> None:
    complying = "we will not cache refresh tokens; the rotation endpoint stays authoritative"
    assert detect_decision_conflicts([make_decision()], complying, AUTH_FILE) == []


def test_removing_the_prohibited_thing_is_compliance() -> None:
    assert (
        detect_decision_conflicts([make_decision()], "remove cache refresh tokens", AUTH_FILE) == []
    )


def test_the_content_tokens_scattered_across_a_clause_do_not_match() -> None:
    """Presence-anywhere would make this rule fire on unrelated work in the same file."""
    scattered = "cache the results and refresh the tokens on the next request"
    assert detect_decision_conflicts([make_decision()], scattered, AUTH_FILE) == []


def test_the_phrase_split_across_two_clauses_does_not_match() -> None:
    split = "we cache aggressively. refresh tokens are rotated hourly"
    assert detect_decision_conflicts([make_decision()], split, AUTH_FILE) == []


def test_a_single_content_token_is_too_weak_to_fire() -> None:
    vague = make_decision("Never cache.")
    assert prohibited_phrase(vague.text) == ()
    assert detect_decision_conflicts([vague], "we cache everything", AUTH_FILE) == []


def test_matching_is_on_whole_tokens_with_no_stemming() -> None:
    """A deliberate miss, documented in decisions.py: silence beats a fuzzy fire."""
    singular = "we cache refresh token values in redis"
    assert detect_decision_conflicts([make_decision()], singular, AUTH_FILE) == []


def test_an_empty_proposal_fires_nothing() -> None:
    assert detect_decision_conflicts([make_decision()], "", AUTH_FILE) == []


def test_no_decisions_at_all_fires_nothing() -> None:
    assert detect_decision_conflicts([], PROPOSAL, AUTH_FILE) == []


# ------------------------------------------------------------------------ scope globs


@pytest.mark.parametrize(
    ("pattern", "path"),
    [
        ("src/auth/**", "src/auth/token.ts"),
        ("src/auth/**", "src/auth/deep/nested/token.ts"),
        ("src/auth/**", "src/auth"),
        ("src/**", "src/a/b/c.ts"),
        ("**/auth.ts", "src/x/auth.ts"),
        ("**/auth.ts", "auth.ts"),
        ("src/*.ts", "src/auth.ts"),
        ("src/?.ts", "src/a.ts"),
        ("src/auth.ts", "src/auth.ts"),
        ("/src/auth/**", "src/auth/token.ts"),
        ("./src/auth/**", "src/auth/token.ts"),
    ],
)
def test_glob_positive(pattern: str, path: str) -> None:
    assert glob_matches(pattern, path)


@pytest.mark.parametrize(
    ("pattern", "path", "why"),
    [
        ("src/*.ts", "src/a/b.ts", "a star does not cross a separator"),
        ("src/?.ts", "src/ab.ts", "a question mark is exactly one character"),
        ("src/auth/**", "src/authz/token.ts", "a prefix is not a segment"),
        ("src/auth/**", "lib/auth/token.ts", "wrong root"),
        ("src/auth/**", "src/cache.ts", "outside the scope"),
        ("SRC/auth/**", "src/auth/token.ts", "matching is case-sensitive"),
        ("", "src/auth.ts", "an empty pattern covers nothing"),
        ("src/auth/**", "", "an empty path is covered by nothing"),
        ("src/auth", "src/auth/token.ts", "a bare directory is not a wildcard"),
    ],
)
def test_glob_negative(pattern: str, path: str, why: str) -> None:
    assert not glob_matches(pattern, path), why


def test_a_pattern_with_several_globstars_terminates() -> None:
    """Evaluated as a state machine rather than by recursion, so this cannot backtrack
    exponentially."""
    assert glob_matches("**/**/**/**/auth.ts", "a/b/c/d/e/f/g/h/auth.ts")
    assert not glob_matches("**/**/**/**/auth.ts", "a/b/c/d/e/f/g/h/cache.ts")


# ------------------------------------------------------------------------- mechanics


def test_the_prohibited_phrase_is_the_tokens_after_the_first_marker() -> None:
    assert prohibited_phrase("Do not cache refresh tokens.") == ("cache", "refresh", "tokens")


def test_the_phrase_stops_at_the_clause_boundary() -> None:
    text = "Do not cache refresh tokens; use the rotation endpoint instead."
    assert prohibited_phrase(text) == ("cache", "refresh", "tokens")


def test_asserts_phrase_needs_a_phrase() -> None:
    assert not asserts_phrase(PROPOSAL, ())


def test_a_decision_authored_by_anyone_binds_the_proposal() -> None:
    """Nothing here exempts an author from their own decision."""
    theirs = make_decision(agent=make_agent("sess-codex-1", provider="codex"))
    assert detect_decision_conflicts([theirs], PROPOSAL, AUTH_FILE) != []
