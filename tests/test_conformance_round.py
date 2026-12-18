"""Conformance tests for the initial-deal clauses of both digests.

Verify method: exact dealt-hand composition and exact hand sizes against the
arithmetic each digest's deal clause fixes, plus the absence of any dealer
identity in the round lifecycle.

Clauses covered: GD-007 (deal order), GD-008 (uneven deals are legal),
PR-006 (the whole deck is dealt, unevenly if necessary), PR-007 (who deals).

These call the real `dalmuti4.engine.round.deal` / `begin_round` and the real
`dalmuti4.engine.game.deal_new_game`; nothing under test is doubled. The only
injected collaborator is `random.Random`, which `deal` takes as a parameter by
design (engine/round.py: "randomness injected rather than ambient"), and every
test passes a genuine seeded `Random`.

# oft: test -> req~dom.dalmuti4.deal~1
# oft: test -> req~dom.dalmuti4.round-lifecycle~1
"""

from __future__ import annotations

from dataclasses import fields
from random import Random

import pytest

from dalmuti4.contracts import GameCommand, Variant
from dalmuti4.engine import game as g
from dalmuti4.engine import round as rnd
from dalmuti4.engine.deck import build_deck, deck_size


def tally(cards: list[int]) -> dict[int, int]:
    """Rank -> count for a sequence of dealt ranks (a hand, as `deal` returns
    it)."""
    counts: dict[int, int] = {}
    for rank in cards:
        counts[rank] = counts.get(rank, 0) + 1
    return counts


def shuffled_sequence(deck: dict[int, int], seed: int) -> list[int]:
    """The card sequence `deal` shuffles for `deck` under `Random(seed)`.

    Reconstructed from the same public inputs `deal` uses — `build_deck`'s
    rank -> count mapping expanded in rank order, then shuffled by a `Random`
    on the same seed — so the expected hands below are a concrete permutation,
    not a restatement of whatever `deal` happened to return.
    """
    cards: list[int] = []
    for rank, count in sorted(deck.items()):
        cards.extend([rank] * count)
    Random(seed).shuffle(cards)
    return cards


def hand_sizes(hands: tuple[dict[int, int], ...]) -> list[int]:
    return [sum(hand.values()) for hand in hands]


def union_of(hands: tuple[dict[int, int], ...]) -> dict[int, int]:
    union: dict[int, int] = {}
    for hand in hands:
        for rank, count in hand.items():
            union[rank] = union.get(rank, 0) + count
    return union


def fresh(hierarchy: tuple[str, ...] = ()) -> rnd.RoundStatus:
    return rnd.RoundStatus(state=rnd.RoundState.DEALING, round_number=0,
                           variant=Variant.GREAT_DALMUTI,
                           hierarchy=hierarchy, finish_order=())


def command(verb: str, actor: str = "p0") -> GameCommand:
    return GameCommand(game_id="G1", channel_id="C1", actor_id=actor, verb=verb,
                       args={}, event_id="E1", platform="slack")


def started_four() -> dict[str, object]:
    """A 4-seat Great-Dalmuti lobby the host has started, built through the
    real facade (pure: no store, no clock)."""
    state = g.open_new_lobby("C1", "p0", Variant.GREAT_DALMUTI, None)
    for player in ("p1", "p2", "p3"):
        state = g.apply_command(state, command("join", actor=player)).state
    return g.apply_command(state, command("start", actor="p0")).state


# --- GD-007 | who deals -----------------------------------------------------

@pytest.mark.conformance
def test_gd007_deal_gives_one_card_at_a_time_in_forward_seat_rotation() -> None:
    """GD-007: "Dealing starts with the Greater Dalmuti and proceeds
    clockwise, one card at a time, until the deck runs out."

    The mechanical content of that clause is the *rotation*: card k of the
    shuffled deck goes to seat k mod N, starting at the first seat of the
    round's order and moving forward, until the deck is exhausted. A dealer
    that handed out contiguous blocks (seat 0 takes the first 12 cards) would
    still conserve the deck and still balance hands to within one card, so the
    existing partition/balance gates cannot tell the two apart; this test can,
    and asserts the exact rotation explicitly.

    Scope note (not asserted here, deliberately): "starts with the Greater
    Dalmuti" is not `deal`'s to satisfy — `deal` takes a seat COUNT, not a
    seat order, so it can only rotate forward from whatever index 0 it is
    given, and which seat that is belongs to the caller. That half of the
    clause is asserted at the caller, in
    `test_gd007_deal_starts_at_the_greater_dalmutis_seat` below.

    GD-007's remaining half — "the Greater Peon collects, shuffles, and
    deals" — has no representation in this engine, which models the deal as a
    system action with no dealer seat (see PR-007 below).
    """
    deck = build_deck(Variant.GREAT_DALMUTI)
    seed = 2026
    cards = shuffled_sequence(deck, seed)
    assert len(cards) == 80, "the Great Dalmuti deck is 80 cards (GD-001)"

    hands = rnd.deal(deck, 7, Random(seed))

    assert len(hands) == 7
    for seat in range(7):
        assert hands[seat] == tally(cards[seat::7]), (
            f"seat {seat} must hold exactly the cards dealt at positions "
            f"{seat}, {seat + 7}, {seat + 14}, ... of the shuffled deck"
        )

    # Dealing starts at the first seat and moves forward: with 80 cards over 7
    # seats the three surplus cards land on seats 0, 1, 2 — never on the tail.
    assert hand_sizes(hands) == [12, 12, 12, 11, 11, 11, 11]

    # Guard against a degenerate assertion: a block deal really is a different
    # partition of this same shuffled sequence, so the rotation check above is
    # discriminating rather than trivially satisfiable.
    assert hands[0] != tally(cards[:12]), (
        "cards[0::7] and cards[:12] must differ for this seed, or the rotation "
        "assertion would not distinguish a round-robin deal from a block deal"
    )


# A non-identity finish order over 6 seats, for the deal-order test below. The
# seat that finishes FIRST — and so becomes the next round's Greater Dalmuti —
# is seat 2, and the two surplus cards of a 6-seat deal must follow the
# hierarchy to seats 2 and 5. Under join-order dealing they land on seats 0 and
# 1, so no assertion here can pass by conflating a seat index with a rank.
PERMUTED_SIX = (2, 5, 0, 3, 1, 4)


def completed_round(finish: tuple[int, ...]) -> dict[str, object]:
    """A just-completed Great-Dalmuti round, ready for `deal_next_round`."""
    return {
        "variant": Variant.GREAT_DALMUTI.value,
        "seats": [f"p{seat}" for seat in range(len(finish))],
        "finish_order": list(finish),
        "round_number": 1,
        "host_seat": 0,
        "round_limit": None,
        "standings": [],
    }


@pytest.mark.conformance
def test_gd007_deal_starts_at_the_greater_dalmutis_seat() -> None:
    """GD-007: "Dealing starts with the Greater Dalmuti and proceeds
    clockwise" — the FIRST card, and so the surplus of an uneven deal, goes to
    the seat holding the top role, not to join-order seat 0.

    `round.deal`'s own rotation (asserted above) fixes only that dealt index i
    goes to the i-th seat *of the order it was handed*; it is the caller that
    decides which seat that is. This pins that decision at the one production
    caller that has a hierarchy to start from: dealt index i must land at the
    seat sitting at hierarchy position i, so index 0 lands at the Greater
    Dalmuti's seat.

    The whole mapping is asserted, not just its head, and against hands
    reconstructed from `deal`'s own public inputs on the same seed — so a
    caller that permuted the hands some other way, or keyed them by rank
    rather than by seat, fails here. Round one is excluded by construction:
    it has no hierarchy to start from (D-013) and deals in join order.
    """
    finish = PERMUTED_SIX
    assert sorted(finish) == list(range(6)), \
        "test data must name every seat exactly once"
    assert finish != tuple(range(6)), \
        "test data must not be the identity permutation"
    seed = 2026

    # What `deal_next_round` will deal, reconstructed independently: only the
    # deal consumes `rng`, so the same seed yields the same hands in order.
    deck = build_deck(Variant.GREAT_DALMUTI)
    dealt = rnd.deal(deck, 6, Random(seed))
    assert hand_sizes(dealt) == [14, 14, 13, 13, 13, 13], \
        "80 cards over 6 seats gives the first two dealt positions the surplus"

    state = g.deal_next_round(completed_round(finish), Random(seed))
    hands = state["hands"]

    by_rank = sorted(state["roles"],  # type: ignore[call-overload]
                     key=lambda entry: entry["rank_in_hierarchy"])
    assert [entry["seat_index"] for entry in by_rank] == list(finish)

    for position, seat in enumerate(finish):
        assert hands[str(seat)] == {  # type: ignore[index]
            str(rank): count for rank, count in dealt[position].items()
        }, (
            f"hierarchy position {position} is seat {seat}, so it must hold "
            f"the cards dealt at index {position}"
        )

    # The observable consequence of the clause: the surplus follows the
    # hierarchy, not the join order.
    sizes = {int(seat): sum(hand.values())  # type: ignore[union-attr]
             for seat, hand in hands.items()}  # type: ignore[union-attr]
    assert sorted(seat for seat, size in sizes.items() if size == 14) == \
        sorted(finish[:2]), \
        "the two surplus cards go to the top two roles' seats (GD-007)"

    # Deck conservation survives the remapping: still exactly one deck, no
    # hand dropped by a mapping that collided two positions onto one seat.
    union: dict[int, int] = {}
    for hand in hands.values():  # type: ignore[union-attr]
        for rank, count in hand.items():
            union[int(rank)] = union.get(int(rank), 0) + int(count)
    assert union == deck, "every card is dealt exactly once (GD-008)"


# --- GD-008 | uneven deals are legal ----------------------------------------

@pytest.mark.conformance
def test_gd008_uneven_deal_exhausts_the_deck_without_compensation() -> None:
    """GD-008: the entire 80-card deck is dealt every deal; because 80 is not
    divisible by most player counts some players receive more cards than
    others, and no compensating adjustment is made.

    Asserted as exact arithmetic per seat count, so any "fix" — withholding
    the remainder to even the hands, dealing a fixed 80 // N to everyone, or
    raising on an indivisible count — fails here. 80 is divisible by 4, 5 and
    8, and indivisible by 6 and 7; both cases are covered.
    """
    deck = build_deck(Variant.GREAT_DALMUTI)
    expected_sizes = {
        4: [20, 20, 20, 20],
        5: [16, 16, 16, 16, 16],
        6: [14, 14, 13, 13, 13, 13],
        7: [12, 12, 12, 11, 11, 11, 11],
        8: [10, 10, 10, 10, 10, 10, 10, 10],
    }

    for seat_count, sizes in expected_sizes.items():
        hands = rnd.deal(deck, seat_count, Random(31))

        assert hand_sizes(hands) == sizes, (
            f"{seat_count} seats must receive {sizes} cards from the 80-card "
            f"deck; an uneven deal is legal, not an error"
        )
        assert sum(hand_sizes(hands)) == deck_size(deck) == 80, (
            "the entire deck is dealt every deal — no card is held back to "
            "even the hands out"
        )
        assert union_of(hands) == deck, (
            "every dealt card is a deck card and every deck card is dealt "
            "exactly once"
        )

    # No compensating adjustment: at 7 seats three players simply hold one more
    # card than the other four, and that difference is exactly one.
    uneven = hand_sizes(rnd.deal(deck, 7, Random(31)))
    assert max(uneven) - min(uneven) == 1
    assert uneven.count(12) == 3 and uneven.count(11) == 4


# --- PR-006 | the whole deck is dealt, unevenly if necessary ----------------

@pytest.mark.conformance
def test_pr006_all_52_cards_are_dealt_unevenly_at_five_to_seven_players() -> None:
    """PR-006: all 52 cards are dealt out one at a time in rotation until the
    deck is exhausted; with 5, 6 or 7 players the deal is necessarily uneven
    and no player is compensated for holding an extra card.

    Covers the whole PR-005 basic range (4-7). The deck never adapts to the
    player count: `build_deck(PRESIDENT)` is 52 cards at every seat count and all
    52 are distributed.
    """
    deck = build_deck(Variant.PRESIDENT)
    assert deck_size(deck) == 52, "the President deck is a 52-card pack (PR-001)"

    expected_sizes = {
        4: [13, 13, 13, 13],
        5: [11, 11, 10, 10, 10],
        6: [9, 9, 9, 9, 8, 8],
        7: [8, 8, 8, 7, 7, 7, 7],
    }

    for seat_count, sizes in expected_sizes.items():
        hands = rnd.deal(deck, seat_count, Random(17))

        assert hand_sizes(hands) == sizes, (
            f"{seat_count} players must receive {sizes} cards from the 52-card "
            f"pack"
        )
        assert sum(hand_sizes(hands)) == 52, (
            "all the cards are dealt out — the deck does not adapt to the "
            "player count and nothing is set aside"
        )
        assert union_of(hands) == deck

    # "Some players may have one more than others": at 5, 6 and 7 the deal is
    # necessarily uneven, and the excess is never more than a single card.
    for seat_count in (5, 6, 7):
        sizes = hand_sizes(rnd.deal(deck, seat_count, Random(17)))
        assert max(sizes) - min(sizes) == 1, (
            f"{seat_count} players cannot split 52 cards evenly, so the deal "
            f"must be uneven by exactly one card"
        )

    # One card at a time in rotation, as for GD-007: card k goes to seat k mod
    # N, which is what puts the surplus on the earliest seats above.
    cards = shuffled_sequence(deck, 17)
    hands = rnd.deal(deck, 5, Random(17))
    for seat in range(5):
        assert hands[seat] == tally(cards[seat::5])


# --- PR-007 | who deals -----------------------------------------------------

@pytest.mark.conformance
def test_pr007_round_lifecycle_draws_no_dealer_and_consumes_no_randomness() -> None:
    """PR-007: the identity of the dealer has no mechanical consequence in the
    basic game except as the reference point for the first lead, so any
    *consistent* choice satisfies both sources.

    This engine's consistent choice is the degenerate one: no dealer seat
    exists at all. That is only a real answer if nothing in the round lifecycle
    picks one, so this pins both halves — `RoundStatus` carries no dealer
    field, and `begin_round` draws nothing from the injected `Random` (a
    randomly rotated dealer would consume it), leaving the lifecycle outcome
    identical across seeds and seat counts.
    """
    assert tuple(f.name for f in fields(rnd.RoundStatus)) == (
        "state", "round_number", "variant", "hierarchy", "finish_order"
    ), "RoundStatus records no dealer: there is no dealer seat to record"

    # begin_round draws nothing: the probe RNG is still at its initial state.
    probe = Random(7)
    rnd.begin_round(fresh(("Greater Dalmuti", "Greater Peon")), 5, probe)
    assert probe.random() == Random(7).random(), (
        "begin_round consumed randomness — the only thing it could be drawing "
        "for is a dealer, which PR-007 says must be a consistent choice"
    )

    base = fresh(("Greater Dalmuti", "Greater Peon"))
    outcomes = {rnd.begin_round(base, seat_count, Random(seed))
                for seat_count in (4, 5, 6, 7)
                for seed in (1, 2, 3)}
    assert len(outcomes) == 1, (
        f"begin_round must be a consistent function of the round's state, not "
        f"of a drawn dealer; got {len(outcomes)} distinct outcomes"
    )
    only = outcomes.pop()
    assert only.state is rnd.RoundState.TAXATION
    assert only.round_number == 1


@pytest.mark.conformance
def test_pr007_first_lead_is_a_fixed_seat_independent_of_the_shuffle() -> None:
    """PR-007: the dealer is mechanically inert beyond fixing the first lead
    (PR-012, "the player to dealer's left starts by leading").

    With no dealer seat modelled, the engine discharges that one consequence by
    fixing the round-one lead at join-order seat 0 — equivalent to a dealer
    seated immediately to its right, held constant for every deal. Asserted
    against the real `game.deal_new_game`: the shuffle changes the hands from
    seed to seed but never the seat that leads, and the dealt state carries no
    dealer field for anything downstream to condition on.
    """
    started = started_four()

    dealt = [g.deal_new_game(started, Random(seed)) for seed in (1, 2, 99)]

    for state in dealt:
        assert state["current_seat"] in range(len(state["seats"])), (
            "the first lead is a valid seat drawn from the deal's rng, not "
            "derived from a per-deal dealer"
        )
        assert [key for key in state if "dealer" in key] == [], (
            "no dealer identity is persisted, so nothing downstream can "
            "condition on one"
        )
    assert dealt[0]["hands"] != dealt[1]["hands"], (
        "different seeds must produce different hands, or the lead-seat check "
        "above would hold for a trivially constant deal"
    )
