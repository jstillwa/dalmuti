"""Gate for dom.dalmuti4.legal-plays.

Verify method: solver checked by the independent validator.
Skeletal by design at Phase 6: each function names the invariant it
will enforce once the node's body is filled.

# oft: test -> req~dom.dalmuti4.legal-plays~1
"""

from __future__ import annotations

import pytest

from dalmuti4.contracts import PlayProposal, Variant
from dalmuti4.engine.deck import build_deck
from dalmuti4.engine.validation import (Pile, enumerate_legal_plays,
                                        prompt_needs_picker, validate_play)
from dalmuti4.engine.variants import resolve

OPEN = Pile(is_open=True, rank=0, count=0, played_by_seat=-1)

# Hands used across the scenarios below. The Great Dalmuti hands deliberately
# vary the number of Jesters (the wild rank, 13) held:
#   - two Jesters make a play describable two ways for the *same* two
#     physical cards: (rank=13, count=2, wilds=0) ["both natural"] and
#     (rank=13, count=1, wilds=1) ["one natural, one wild"]. validate_play
#     accepts both, but enumerate_legal_plays's main loop `continue`s on
#     rank == wild_rank and its Jester-only loop only ever emits wilds=0, so
#     it never emits the second spelling. See `_physical_cards` below.
#   - one Jester exercises wild-assisted plays without reaching that alias
#     (holds() requires 2 Jesters in hand before both spellings are legal).
#   - zero Jesters exercises the no-wild-cards path.
_GD_HAND_TWO_JESTERS = {4: 1, 7: 2, 8: 3, 13: 2}
_GD_HAND_ONE_JESTER = {4: 1, 7: 2, 8: 3, 13: 1}
_GD_HAND_NO_JESTERS = {4: 1, 7: 2, 8: 3}
_PRESIDENT_HAND = {5: 1, 9: 2, 11: 3}  # President has no wild rank at all.

_SCENARIOS = (
    pytest.param(Variant.GREAT_DALMUTI, _GD_HAND_TWO_JESTERS, OPEN,
                 id="gd-two-jesters-open"),
    pytest.param(Variant.GREAT_DALMUTI, _GD_HAND_TWO_JESTERS,
                 Pile(False, 8, 3, 0), id="gd-two-jesters-standing"),
    pytest.param(Variant.GREAT_DALMUTI, _GD_HAND_ONE_JESTER, OPEN,
                 id="gd-one-jester-open"),
    pytest.param(Variant.GREAT_DALMUTI, _GD_HAND_ONE_JESTER,
                 Pile(False, 8, 2, 0), id="gd-one-jester-standing"),
    pytest.param(Variant.GREAT_DALMUTI, _GD_HAND_NO_JESTERS, OPEN,
                 id="gd-no-jesters-open"),
    pytest.param(Variant.GREAT_DALMUTI, _GD_HAND_NO_JESTERS,
                 Pile(False, 8, 2, 0), id="gd-no-jesters-standing"),
    pytest.param(Variant.PRESIDENT, _PRESIDENT_HAND, OPEN, id="president-open"),
    pytest.param(Variant.PRESIDENT, _PRESIDENT_HAND, Pile(False, 9, 2, 0),
                 id="president-standing"),
)


def _physical_cards(play: PlayProposal, wild_rank: int | None
                    ) -> frozenset[tuple[int, int]]:
    """The multiset of physical cards `play` consumes, as a frozenset of
    (rank, count) pairs with zero counts omitted.

    This mirrors the domain fact `holds()` (dalmuti4/engine/hand.py) already
    encodes: when `play.rank` *is* the wild rank, "natural" copies and
    "wild" copies are drawn from the very same pool (`hand[wild_rank]`) — a
    Jester has no separate identity as "played straight" versus "played as
    a wild" of itself. So (rank=13, count=1, wilds=1) and
    (rank=13, count=2, wilds=0) name the same two physical cards and
    collapse to one entry here. When `play.rank` is not the wild rank,
    `count` and `wilds` draw from genuinely different physical cards (a
    natural rank-7 card versus a Jester standing in for one), so they stay
    distinct entries.
    """
    if wild_rank is not None and play.rank == wild_rank:
        total = play.count + play.wilds
        return frozenset({(wild_rank, total)}) if total else frozenset()
    parts: dict[int, int] = {}
    if play.count:
        parts[play.rank] = play.count
    if play.wilds:
        parts[wild_rank] = play.wilds
    return frozenset(parts.items())


def _brute_force_legal_plays(variant: Variant, hand: dict[int, int],
                             pile: Pile, seat_index: int
                             ) -> list[PlayProposal]:
    """Every legal play found by independently trying every plausible
    (rank, count, wilds) triple over the variant's deck against
    validate_play.

    Deliberately shaped differently from enumerate_legal_plays so it cannot
    inherit the same blind spot: it walks every rank the *deck* defines (not
    just ranks the hand holds), and sweeps (count, wilds) together in one
    pass bounded by the deck's own card counts (not the hand's counts, and
    not split into a "naturals" pass plus a separate "wilds-only" pass the
    way enumerate_legal_plays is). validate_play is the sole arbiter of
    legality here — this function only proposes candidates.
    """
    deck = build_deck(variant)
    wild_rank = resolve(variant.value).wild_rank
    max_wild = deck.get(wild_rank, 0) if wild_rank is not None else 0
    legal: list[PlayProposal] = []
    for rank in sorted(deck):
        for count in range(0, deck[rank] + 1):
            for wilds in range(0, max_wild + 1):
                proposal = PlayProposal(variant=variant, seat_index=seat_index,
                                        rank=rank, count=count, wilds=wilds)
                if validate_play(proposal, hand, pile, seat_index) is None:
                    legal.append(proposal)
    return legal


@pytest.mark.parametrize("variant,hand,pile", _SCENARIOS)
def test_every_enumerated_play_passes_validation(
        variant: Variant, hand: dict[int, int], pile: Pile) -> None:
    """The enumeration is non-empty and offers no physical play twice.

    enumerate_legal_plays only ever appends a proposal immediately after
    checking `validate_play(proposal, ...) is None`, so "every returned
    proposal validates" is true by construction for any candidate list this
    function could produce — asserting it again here would catch nothing
    and is deliberately NOT what this test checks (see
    `test_no_legal_play_is_omitted` for the property that can actually
    fail). What *can* fail, and is asserted below: the fixture yields at
    least one legal play (a broken filter could vacuously return none), and
    no two returned plays consume the same physical cards (see
    `_physical_cards`) — offering the same physical play twice under two
    different (rank, count, wilds) spellings is a real UI defect.
    """
    rules = resolve(variant.value)
    plays = enumerate_legal_plays(variant, hand, pile, seat_index=1)
    assert plays, "at least one legal play must exist for this fixture"
    multisets = [_physical_cards(play, rules.wild_rank) for play in plays]
    assert len(multisets) == len(set(multisets)), (
        f"enumerate_legal_plays returned duplicate physical plays: {plays}"
    )


@pytest.mark.parametrize("variant,hand,pile", _SCENARIOS)
def test_no_legal_play_is_omitted(
        variant: Variant, hand: dict[int, int], pile: Pile) -> None:
    """Completeness, modulo the wild-card aliasing described on
    `_physical_cards`: the set of physical card multisets enumerate_legal_
    plays offers equals the set of physical card multisets *some*
    (rank, count, wilds) triple makes legal per validate_play.

    Raw (rank, count, wilds) equality is deliberately not the property
    checked: for a hand with 2+ Jesters, validate_play legally accepts both
    (13, count=2, wilds=0) and (13, count=1, wilds=1) for the same two
    physical cards, and enumerate_legal_plays only ever emits the former
    (its main loop skips rank == wild_rank; its Jester-only loop only emits
    wilds=0). That is not a missing play — it is the same physical play
    named twice — so comparing raw triples would flag a false positive.
    Comparing physical-card multisets states the property that actually
    matters to a player: every distinct physical play the rules allow is
    offered, exactly once.

    `_brute_force_legal_plays` is built independently of
    enumerate_legal_plays's own loop shape (see its docstring), so this
    comparison can catch a genuine missing category of legal play.
    """
    rules = resolve(variant.value)
    wild_rank = rules.wild_rank

    found = enumerate_legal_plays(variant, hand, pile, seat_index=1)
    found_multisets = {_physical_cards(p, wild_rank) for p in found}

    brute = _brute_force_legal_plays(variant, hand, pile, seat_index=1)
    brute_multisets = {_physical_cards(p, wild_rank) for p in brute}

    assert found_multisets == brute_multisets


def test_oversized_option_set_signals_a_picker() -> None:
    """prompt_needs_picker is exactly `len(plays) > control_budget`, tested
    at the boundary: budget == len(plays) (False), one below (True), and
    one above (False).

    Uses a synthetic play list sized independently of any hand fixture, so
    the boundary values are exact and never depend on a magic constant the
    source itself does not use.
    """
    plays = tuple(
        PlayProposal(variant=Variant.GREAT_DALMUTI, seat_index=1, rank=4,
                    count=n, wilds=0)
        for n in range(1, 6)
    )
    n = len(plays)
    assert prompt_needs_picker(plays, control_budget=n) is False
    assert prompt_needs_picker(plays, control_budget=n - 1) is True
    assert prompt_needs_picker(plays, control_budget=n + 1) is False
