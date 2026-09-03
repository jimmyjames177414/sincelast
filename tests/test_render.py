"""Rendering. Pure functions, so these are the cheapest tests in the project and the ones
that guard the three properties a user actually relies on: the suppressed count is always
printed, degradation is never hidden behind the word COHERENT, and nothing outside ASCII
reaches a console that cannot carry it.
"""

from __future__ import annotations

import dataclasses

import pytest

from conftest import make_check, make_invalidation, make_resource
from sincelast.cli import render
from sincelast.model import Relevance, RelevanceSignal, Revision

ANSI = "\033["


# ------------------------------------------------------------------ the suppressed count


@pytest.mark.parametrize("renderer", [render.render_check, render.render_diff])
def test_suppressed_count_is_printed_at_zero(renderer: object) -> None:
    """A suppressed line is how the user sees the filter working.

    Without it, "nothing was relevant" is indistinguishable from "nothing ran", and only
    one of those means the tool is doing its job.
    """
    out = renderer(make_check(suppressed=0), color=False)  # type: ignore[operator]
    assert "0 peer events suppressed as irrelevant" in out


@pytest.mark.parametrize("renderer", [render.render_check, render.render_diff])
def test_suppressed_count_is_singular_at_one(renderer: object) -> None:
    out = renderer(make_check(suppressed=1), color=False)  # type: ignore[operator]
    assert "1 peer event suppressed as irrelevant" in out


@pytest.mark.parametrize("renderer", [render.render_check, render.render_diff])
def test_suppressed_count_is_the_real_number(renderer: object) -> None:
    out = renderer(make_check(suppressed=28), color=False)  # type: ignore[operator]
    assert "28 peer events suppressed as irrelevant" in out


# ------------------------------------------------------------------ degradation


@pytest.mark.parametrize("renderer", [render.render_check, render.render_diff])
def test_degraded_reasons_are_always_shown(renderer: object) -> None:
    out = renderer(  # type: ignore[operator]
        make_check(degraded=["hooks are not firing", "git is not on PATH"]), color=False
    )
    assert "DEGRADED" in out
    assert "hooks are not firing" in out
    assert "git is not on PATH" in out


def test_a_degraded_check_never_says_coherent() -> None:
    """The worst possible output is a confident COHERENT from a system that cannot see."""
    check = make_check(degraded=["hooks are not firing"])
    assert check.coherent is True
    out = render.render_check(check, color=False)
    assert "COHERENT" not in out
    assert "UNVERIFIED" in out


def test_an_undegraded_empty_check_does_say_coherent() -> None:
    out = render.render_check(make_check(), color=False)
    assert out.startswith("COHERENT")


def test_findings_outrank_degradation_in_the_headline() -> None:
    out = render.render_check(make_check(invalidations=[make_invalidation()]), color=False)
    assert out.startswith("NEEDS ATTENTION")


# ------------------------------------------------------------------ the flagship diff


def test_diff_renders_the_flagship_shape() -> None:
    check = make_check(
        invalidations=[
            make_invalidation(
                relevance=Relevance.HIGH,
                reason="you read this at a1b2c3d; codex/payments changed it to e4f5a6b",
            ),
            make_invalidation(
                resource=make_resource("tests/auth.test.ts"),
                relevance=Relevance.MEDIUM,
                signal=RelevanceSignal.TEST_FOR_RESOURCE,
                reason="a test covering a file you read changed",
            ),
        ],
        suppressed=28,
    )
    lines = render.render_diff(check, color=False).splitlines()
    assert lines[0] == "WHAT CHANGED SINCE YOU LAST ACTED"
    assert "  HIGH    src/auth.ts" in lines
    assert "          you read this at a1b2c3d; codex/payments changed it to e4f5a6b" in lines
    assert "  MEDIUM  tests/auth.test.ts" in lines
    assert "          a test covering a file you read changed" in lines
    assert "  28 peer events suppressed as irrelevant" in lines


def test_diff_says_so_when_nothing_changed() -> None:
    out = render.render_diff(make_check(suppressed=4), color=False)
    assert "nothing you read has changed" in out
    assert "4 peer events suppressed as irrelevant" in out


def test_diff_leaves_conflicts_to_check() -> None:
    """`diff` answers what moved under the agent; `check` answers whether it is safe to act.

    Keeping the split means the flagship view stays the length of the thing it reports.
    """
    from conftest import make_conflict

    check = make_check(conflicts=[make_conflict()])
    assert "write_collision" not in render.render_diff(check, color=False)
    assert "write_collision" in render.render_check(check, color=False)


def test_the_worst_are_shown_and_the_rest_counted() -> None:
    check = make_check(invalidations=[make_invalidation() for _ in range(9)])
    out = render.render_diff(check, color=False, limit=3)
    assert out.count("src/auth.ts") == 3
    assert "... and 6 more invalidations" in out


def test_limit_none_shows_everything() -> None:
    check = make_check(invalidations=[make_invalidation() for _ in range(9)])
    out = render.render_diff(check, color=False, limit=None)
    assert out.count("src/auth.ts") == 9
    assert "more invalidation" not in out


# ------------------------------------------------------------------ colour and encoding


@pytest.mark.parametrize("renderer", [render.render_check, render.render_diff])
def test_no_escape_sequences_when_color_is_off(renderer: object) -> None:
    out = renderer(  # type: ignore[operator]
        make_check(invalidations=[make_invalidation()], degraded=["x"]), color=False
    )
    assert ANSI not in out
    assert out.isascii()


@pytest.mark.parametrize("renderer", [render.render_check, render.render_diff])
def test_escape_sequences_only_when_asked(renderer: object) -> None:
    out = renderer(make_check(invalidations=[make_invalidation()]), color=True)  # type: ignore[operator]
    assert ANSI in out


def test_encode_safe_survives_a_console_that_cannot_encode() -> None:
    """Losing an accent beats raising UnicodeEncodeError while warning an agent."""
    text = "you read café.ts ✓"
    assert render.encode_safe(text, "utf-8") == text
    downgraded = render.encode_safe(text, "ascii")
    downgraded.encode("ascii")  # must not raise
    assert "caf" in downgraded


def test_encode_safe_tolerates_a_nonsense_encoding() -> None:
    assert render.encode_safe("plain", "not-a-real-codec") == "plain"
    assert render.encode_safe("plain", None) == "plain"


def test_rendering_never_emits_a_glyph_of_its_own() -> None:
    """Data may carry anything; the frame around it is ASCII so a legacy console can print
    the warning even when it has to mangle the payload."""
    check = make_check(
        invalidations=[make_invalidation(reason="peer changed café.ts → v2")],
        suppressed=3,
        degraded=["✓ hooks fired"],
    )
    for renderer in (render.render_check, render.render_diff):
        out = renderer(check, color=False)
        frame = "".join(c for c in out if c.isascii())
        assert "peer events suppressed" in frame
        assert render.encode_safe(out, "ascii").isascii()


def test_demo_banner_is_prominent_and_ascii() -> None:
    out = render.render_diff(make_check(), color=False, demo=True)
    assert out.startswith(render.DEMO_BANNER)
    assert "DEMO DATA" in out
    assert render.DEMO_BANNER.isascii()
    assert render.DEMO_BANNER not in render.render_diff(make_check(), color=False)


# ------------------------------------------------------------------ revisions


def test_short_revision_strips_the_algorithm_prefix() -> None:
    assert render.short_revision(Revision("sha256:abcdef1234567890")) == "abcdef1"
    assert render.short_revision(Revision("0123456789abcdef", kind="blob")) == "0123456"


def test_short_revision_says_unknown_rather_than_nothing() -> None:
    """A blank would read as "current"; the absence of a reading is itself information."""
    assert render.short_revision(None) == "unknown"
    assert render.short_revision(Revision("")) == "unknown"


# ------------------------------------------------------------------ the injection string


def test_injection_stays_short() -> None:
    check = make_check(
        invalidations=[make_invalidation(reason="r " * 200) for _ in range(20)],
        conflicts=[],
        suppressed=99,
        degraded=["d " * 200],
    )
    text = render.render_injection(check)
    assert len(text) <= 600
    assert len(text.splitlines()) <= 8


def test_injection_shows_the_worst_and_counts_the_rest() -> None:
    check = make_check(invalidations=[make_invalidation() for _ in range(7)], suppressed=12)
    text = render.render_injection(check, limit=3)
    assert text.count("src/auth.ts") == 3
    assert "+ 4 more" in text
    assert "12 peer events suppressed" in text


def test_injection_names_the_action() -> None:
    from sincelast.model import ActionKind

    check = dataclasses.replace(
        make_check(invalidations=[make_invalidation()]), action=ActionKind.COMMIT
    )
    assert "before this commit" in render.render_injection(check)


def test_an_unattributed_change_never_renders_as_none() -> None:
    """``Change.by`` is None whenever the writer had no hook surface, which is the common
    case. It must read as an unknown author, never as the word None and never as silence."""
    from conftest import make_change, make_resource

    orphan = make_invalidation(resource=make_resource("src/config.ts"))
    orphan = dataclasses.replace(
        orphan,
        change=make_change(make_resource("src/config.ts"), by=None),
        reason="you read this at 9f0e1d2; it is now 7c8b3a4 (author unknown)",
    )
    assert orphan.change.by is None
    for renderer in (render.render_check, render.render_diff):
        out = renderer(make_check(invalidations=[orphan]), color=False)
        assert "src/config.ts" in out
        assert "author unknown" in out
        assert "None" not in out


def test_a_conflict_only_injection_leads_with_the_conflict() -> None:
    """ "0 of your reads may be stale" above a decision conflict describes the one thing that
    is fine and buries the thing that is not."""
    from conftest import make_conflict

    text = render.render_injection(make_check(conflicts=[make_conflict()]))
    assert text.startswith("sincelast: 1 conflict applies to this edit.")
    assert "of your reads may be stale" not in text
    assert "Re-read the files above" not in text, "no files were named"
    assert "write_collision" in text


def test_two_conflicts_read_as_plural() -> None:
    from conftest import make_conflict

    text = render.render_injection(make_check(conflicts=[make_conflict(), make_conflict()]))
    assert text.startswith("sincelast: 2 conflicts apply to this edit.")


def test_stale_reads_still_lead_with_the_reads() -> None:
    from conftest import make_conflict

    text = render.render_injection(
        make_check(invalidations=[make_invalidation()], conflicts=[make_conflict()])
    )
    assert text.startswith("sincelast: 1 of your reads may be stale")
    assert "Re-read the files above first." in text


def test_a_blind_injection_says_only_that_it_could_not_look() -> None:
    """No findings and a degraded reason is not an all-clear. "0 of your reads may be stale"
    and a suppressed count of zero both imply a filter that ran."""
    text = render.render_injection(make_check(degraded=["the store could not be opened"]))
    assert text.startswith("sincelast: could NOT verify your reads")
    assert "may be stale" not in text
    assert "suppressed" not in text
    assert "the store could not be opened" in text
    assert len(text.splitlines()) <= 3


def test_injection_reports_degradation() -> None:
    check = make_check(
        invalidations=[make_invalidation()], degraded=["the store could not be read"]
    )
    assert "partial view:" in render.render_injection(check)
