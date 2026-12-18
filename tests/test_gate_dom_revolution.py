"""Gate for dom.dalmuti4.revolution.

Verify method: predicate over dealt hands.

# oft: test -> req~dom.dalmuti4.revolution~1
"""

from __future__ import annotations

import pytest

from conftest import VARIANTS

from dalmuti4.contracts import Variant
from dalmuti4.engine import round as rnd
from dalmuti4.engine.deck import JESTER_RANK


@pytest.mark.parametrize("variant", VARIANTS)
def test_detection_on_qualifying_hands_only(variant: object) -> None:
    """Revolution is detected exactly on hands satisfying the variant's
    clause.

    Great Dalmuti: GD-023 — holding both Jesters is a genuine base-rule
    revolution trigger; anything short of two Jesters is not.

    President: per decisions.md D-008 (rfi.md R-001), PR-018's revolution is
    a pagat *variant* rule triggered by cards played during a trick (four
    singles in succession, or a played set of four) — not by a dealt
    hand's contents — and PR-020a rules that President has no escalated
    or taxation-cancelling revolution at all. So this engine's President
    baseline has no revolution: detect_revolution returns False for every
    hand, including one that would trigger Great Dalmuti's rule (two
    rank-13 cards), confirming GD-023 does not leak across variants.
    """
    v = Variant(variant)
    if v is Variant.GREAT_DALMUTI:
        assert rnd.detect_revolution(v, {JESTER_RANK: 2, 5: 3}) is True
        assert rnd.detect_revolution(v, {JESTER_RANK: 1, 5: 3}) is False
        assert rnd.detect_revolution(v, {5: 3}) is False
    else:
        # Four of a kind — the pagat (VARIANT) trigger PR-018 describes for
        # *played* cards, not a dealt hand. Not adopted (D-008): False.
        assert rnd.detect_revolution(v, {7: 4}) is False
        # More than four of a rank — still no revolution in this baseline.
        assert rnd.detect_revolution(v, {7: 5}) is False
        # Two rank-13 cards: Great Dalmuti's own Jester-pair trigger (GD-023)
        # dressed up in President's deck. Confirms the rule does not leak.
        assert rnd.detect_revolution(v, {JESTER_RANK: 2, 5: 3}) is False
        # An ordinary hand with no special structure at all.
        assert rnd.detect_revolution(v, {3: 2, 9: 1, 11: 4}) is False


_HIERARCHY = ("Greater Dalmuti", "Lesser Dalmuti", "Merchant",
             "Lesser Peon", "Greater Peon")


def test_greater_peon_declaration_reverses_hierarchy() -> None:
    """GD-024: when the declarer is specifically the Greater Peon
    (`hierarchy[-1]`), a declared revolution reverses the entire social
    order for the deal in addition to GD-023's taxation cancellation —
    every player exchanges seats with their opposite. This reopens D-009
    through its own stated door (the revisit condition was exactly
    `apply_revolution`'s signature carrying the declarer); see
    decisions.md D-015.
    """
    status = rnd.RoundStatus(state=rnd.RoundState.TAXATION, round_number=2,
                             variant=Variant.GREAT_DALMUTI,
                             hierarchy=_HIERARCHY, finish_order=())
    after = rnd.apply_revolution(status, declarer_id=_HIERARCHY[-1])
    assert after.state is rnd.RoundState.PLAYING
    assert after.hierarchy == tuple(reversed(_HIERARCHY))

    # GD-026: "After a greater revolution, [the leader] is the player who
    # was the Greater Peon before the reversal." RoundStatus has no separate
    # leader field, so the reversed hierarchy's head IS who leads — and that
    # head is the former Greater Peon.
    assert after.hierarchy[0] == _HIERARCHY[-1]

    # The declaration window is before taxation resolves (GD-025a); a
    # greater revolution declared straight from DEALING must invert too.
    dealing = rnd.RoundStatus(state=rnd.RoundState.DEALING, round_number=2,
                              variant=Variant.GREAT_DALMUTI,
                              hierarchy=_HIERARCHY, finish_order=())
    after_dealing = rnd.apply_revolution(dealing, declarer_id=_HIERARCHY[-1])
    assert after_dealing.state is rnd.RoundState.PLAYING
    assert after_dealing.hierarchy == tuple(reversed(_HIERARCHY))


def test_non_greater_peon_declaration_cancels_taxation_without_reversal() -> None:
    """GD-023: any other Jester-holder's declaration still cancels taxation,
    but withholds GD-024's inversion — the hierarchy is untouched because
    the declarer is not specifically the Greater Peon. Also covers the
    no-op behaviour outside TAXATION/DEALING."""
    status = rnd.RoundStatus(state=rnd.RoundState.TAXATION, round_number=2,
                             variant=Variant.GREAT_DALMUTI,
                             hierarchy=_HIERARCHY, finish_order=())
    for declarer in (_HIERARCHY[0], _HIERARCHY[2]):
        after = rnd.apply_revolution(status, declarer_id=declarer)
        assert after.state is rnd.RoundState.PLAYING
        assert after.hierarchy == _HIERARCHY

    dealing = rnd.RoundStatus(state=rnd.RoundState.DEALING, round_number=2,
                              variant=Variant.GREAT_DALMUTI,
                              hierarchy=_HIERARCHY, finish_order=())
    after_dealing = rnd.apply_revolution(dealing, declarer_id=_HIERARCHY[0])
    assert after_dealing.state is rnd.RoundState.PLAYING
    assert after_dealing.hierarchy == _HIERARCHY

    # Every state outside DEALING/TAXATION is a no-op, returned unchanged.
    for inert in (rnd.RoundState.COMPLETE, rnd.RoundState.PLAYING,
                  rnd.RoundState.ABANDONED):
        untouched = rnd.RoundStatus(state=inert, round_number=2,
                                    variant=Variant.GREAT_DALMUTI,
                                    hierarchy=(), finish_order=(0, 1))
        assert rnd.apply_revolution(untouched, declarer_id="p0") == untouched


def test_round_one_cannot_produce_greater_revolution() -> None:
    """D-013: round one has no hierarchy to invert (this engine does not
    implement the first-session seating draw), so GD-024 can never fire
    there. A declared revolution in round one must not raise and must not
    fabricate a hierarchy from nothing."""
    status = rnd.RoundStatus(state=rnd.RoundState.DEALING, round_number=1,
                             variant=Variant.GREAT_DALMUTI,
                             hierarchy=(), finish_order=())
    after = rnd.apply_revolution(status, declarer_id="p0")
    assert after.state is rnd.RoundState.PLAYING
    assert after.hierarchy == ()


def test_president_never_inverts_even_with_a_matching_declarer() -> None:
    """D-008: revolution is a Great-Dalmuti-only mechanic. `apply_revolution`
    enforces this itself (not merely by relying on callers to gate on
    `detect_revolution` first): even a `Variant.PRESIDENT` status whose
    `declarer_id` happens to equal `hierarchy[-1]` must cancel taxation
    without reversing the hierarchy — GD-024 never applies outside Great
    Dalmuti."""
    status = rnd.RoundStatus(state=rnd.RoundState.TAXATION, round_number=2,
                             variant=Variant.PRESIDENT,
                             hierarchy=_HIERARCHY, finish_order=())
    after = rnd.apply_revolution(status, declarer_id=_HIERARCHY[-1])
    assert after.state is rnd.RoundState.PLAYING
    assert after.hierarchy == _HIERARCHY
