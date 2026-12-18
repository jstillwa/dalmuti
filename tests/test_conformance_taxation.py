"""Conformance tests for the taxation clauses of the vendored digests.

Covers GD-020 (exchanges are simultaneous), GD-052 (the Peon's forced
exchange is asymmetric by design) and PR-043 (the Scum's forced exchange is
asymmetric by design).

Every test here drives the real `dalmuti4.engine.taxation` saga and asserts
the concrete cards that move, seat by seat. Fixtures give each seat a
disjoint set of ranks, so "seat X holds rank R" identifies where a specific
card came from rather than merely counting cards: an implementation that
delivered one pair before the next was chosen, or that let a low-role seat
pick what it surrenders, fails on an exact-value assertion rather than on a
truthiness check.

# oft: test -> req~dom.dalmuti4.taxation~1
"""

from __future__ import annotations

from dalmuti4.contracts import Variant
from dalmuti4.engine import taxation as tx
from dalmuti4.engine import variants
from dalmuti4.engine.deck import beats


def build_run(variant: Variant,
              hands: dict[int, dict[int, int]]) -> tx.ExchangeRun:
    """A four-seat run whose hierarchy is seat i at hierarchy rank i.

    The schedule comes from the registered rule set, never a literal, so the
    fixture exercises the pairing the variant actually ships.
    """
    rules = variants.resolve(variant.value)
    hierarchy = tuple(sorted(hands))
    return tx.ExchangeRun(
        game_id="CONF", round_number=2, variant=variant,
        transfers=tx.resolve_schedule(hierarchy, rules.taxation_schedule),
        completed_steps=())


def landed_transfers(run: tx.ExchangeRun,
                     hands: dict[int, dict[int, int]]) -> int:
    """How many escrowed transfers are already visible in their destination.

    Ranks are disjoint per seat in these fixtures, so a destination holds an
    escrowed rank if and only if that transfer has been delivered.
    """
    destination = {t.from_seat: t.to_seat for t in run.transfers}
    return sum(
        1
        for seat, cards in run.escrow.items()
        if all(hands[destination[seat]].get(rank, 0) >= count
               for rank, count in cards.items())
    )


def assert_surrendered_beats_everything_kept(
        variant: Variant, surrendered: dict[int, int],
        kept: dict[int, int]) -> None:
    """Every card the low seat gave up out-ranks every card it kept.

    Stated through `deck.beats`, so it means "best" in the variant's own rank
    direction rather than "numerically lowest".
    """
    for given in surrendered:
        for held in kept:
            assert beats(variant, given, held), (
                f"a forced giver must surrender its best cards: rank {given} "
                f"was given away while stronger rank {held} was kept"
            )


def test_no_card_is_delivered_until_every_seat_has_chosen() -> None:
    """GD-020: "All exchanges happen at the same time." Neither Dalmuti may
    see the cards they are receiving before choosing the cards they give
    away.

    The saga's escrow is what implements this: `collect_required` removes the
    Peons' forced cards from their hands but delivers nothing, `await_returns`
    takes the Dalmutis' freely chosen returns while their hands still hold no
    incoming card, and `apply_transfers` lands all four transfers in one step.
    A sequential implementation — deliver the Greater Peon's cards, then ask
    the Greater Dalmuti to choose — passes every hand-size and conservation
    check but fails here.
    """
    hands = {0: {5: 1, 6: 1, 7: 1},   # Greater Dalmuti
             1: {8: 1, 9: 1},         # Lesser Dalmuti
             2: {10: 1, 11: 1},       # Lesser Peon
             3: {1: 1, 2: 1, 12: 1}}  # Greater Peon
    run = build_run(Variant.GREAT_DALMUTI, hands)

    run = tx.collect_required(run, hands)
    assert run.escrow == {3: {1: 1, 2: 1}, 2: {10: 1}}, \
        "the Peons' forced cards must sit in escrow, not in a Dalmuti's hand"
    assert hands == {0: {5: 1, 6: 1, 7: 1}, 1: {8: 1, 9: 1},
                     2: {11: 1}, 3: {12: 1}}, \
        "no Dalmuti may hold an incoming card before choosing its return"

    run = tx.await_returns(run, chosen={0: {5: 1, 6: 1}, 1: {8: 1}},
                           stalled_seats=(), hands=hands)
    assert hands == {0: {7: 1}, 1: {9: 1}, 2: {11: 1}, 3: {12: 1}}, \
        "choosing a return must not deliver anything either"
    assert landed_transfers(run, hands) == 0, \
        "all four transfers must still be undelivered once every seat has chosen"
    assert len(run.escrow) == 4

    delivered, run = tx.apply_transfers(run, hands)
    assert landed_transfers(run, delivered) == 4, \
        "apply_transfers must land every transfer in the same step"
    assert delivered == {0: {7: 1, 1: 1, 2: 1},
                         1: {9: 1, 10: 1},
                         2: {11: 1, 8: 1},
                         3: {12: 1, 5: 1, 6: 1}}, \
        "every seat must receive exactly the cards escrowed for it"


def test_peon_cannot_choose_what_it_surrenders_while_the_dalmuti_can() -> None:
    """GD-052 (see GD-018/GD-019): the Peon must give its *best* cards while
    the Dalmuti gives back *any* cards of its own choosing. "An implementation
    that lets the Peon choose which cards to surrender is wrong."

    Both halves are asserted from one `await_returns` call: the Greater Peon
    names its junk rank 9 in `chosen` and is ignored — `collect_required` has
    already taken ranks 1 and 5, its two best — while the Greater Dalmuti
    returns its two worst cards and keeps the strongest card it holds.
    """
    hands = {0: {2: 1, 11: 2},        # Greater Dalmuti
             1: {3: 1, 12: 1},        # Lesser Dalmuti
             2: {4: 1, 10: 1},        # Lesser Peon
             3: {1: 1, 5: 1, 9: 1}}   # Greater Peon
    run = build_run(Variant.GREAT_DALMUTI, hands)

    run = tx.collect_required(run, hands)
    assert run.escrow[3] == {1: 1, 5: 1}, \
        "the Greater Peon must surrender its two best cards, not its junk"
    assert run.escrow[2] == {4: 1}, \
        "the Lesser Peon must surrender its single best card"
    assert_surrendered_beats_everything_kept(
        Variant.GREAT_DALMUTI, run.escrow[3], hands[3])

    # Seats 2 and 3 try to name what they hand over. The digest gives them no
    # discretion, so their entries must be ignored outright - not honored, and
    # not merged with the forced selection.
    run = tx.await_returns(run,
                           chosen={0: {11: 2}, 1: {12: 1},
                                   2: {10: 1}, 3: {9: 1}},
                           stalled_seats=(), hands=hands)
    assert run.escrow[3] == {1: 1, 5: 1}, \
        "a Peon's attempt to choose must not change what it surrenders"
    assert hands[3] == {9: 1}, \
        "the Greater Peon keeps the junk it tried to give away"
    assert hands[2] == {10: 1}, \
        "the Lesser Peon keeps the junk it tried to give away"

    assert run.escrow[0] == {11: 2}, \
        "the Greater Dalmuti returns any two cards it chooses"
    assert hands[0] == {2: 1}, \
        "the Dalmuti may keep its strongest card - it has total discretion"
    assert run.escrow[1] == {12: 1}
    assert hands[1] == {3: 1}

    delivered, run = tx.apply_transfers(run, hands)
    assert delivered == {0: {2: 1, 1: 1, 5: 1},
                         1: {3: 1, 4: 1},
                         2: {10: 1, 12: 1},
                         3: {9: 1, 11: 2}}, \
        "the asymmetric exchange must land best-cards-up, chosen-cards-down"


def test_scum_cannot_choose_what_it_surrenders_while_the_president_can() -> None:
    """PR-043 (see PR-015/PR-016): the Scum must surrender its genuinely best
    cards while the President returns anything at all — Wikipedia's "not
    obliged to pass back their lowest cards". "An implementation that lets the
    Scum choose which card to surrender is wrong."

    The mirror of GD-052 under the opposite rank direction (PR-023,
    low_is_strong=False): "best" here is rank 12/11, not the numerically
    lowest 6/7 the Scum offers in `chosen`. The President keeps rank 15 (the
    2, the strongest card in the deck) and returns two 3s.
    """
    hands = {0: {3: 2, 15: 1},               # President
             1: {4: 1, 14: 1},               # Vice-President
             2: {5: 1, 13: 1},               # Vice-Scum
             3: {6: 1, 7: 1, 11: 1, 12: 1}}  # Scum
    run = build_run(Variant.PRESIDENT, hands)

    run = tx.collect_required(run, hands)
    assert run.escrow[3] == {12: 1, 11: 1}, \
        "the Scum must surrender its two highest cards, not its lowest"
    assert run.escrow[2] == {13: 1}, \
        "the Vice-Scum must surrender its single best card"
    assert_surrendered_beats_everything_kept(
        Variant.PRESIDENT, run.escrow[3], hands[3])

    # The Scum names a well-formed two-card return of its own. It must be
    # ignored - if it were honored the hand sizes would still balance, which
    # is exactly why this needs an identity assertion rather than a count.
    run = tx.await_returns(run,
                           chosen={0: {3: 2}, 1: {4: 1}, 3: {6: 1, 7: 1}},
                           stalled_seats=(), hands=hands)
    assert run.escrow[3] == {12: 1, 11: 1}, \
        "the Scum's attempt to choose must not change what it surrenders"
    assert hands[3] == {6: 1, 7: 1}, \
        "the Scum keeps the low cards it tried to give away"

    assert run.escrow[0] == {3: 2}, \
        "the President returns any two cards it chooses"
    assert hands[0] == {15: 1}, \
        "the President is not obliged to pass back its lowest cards"

    delivered, run = tx.apply_transfers(run, hands)
    assert delivered == {0: {15: 1, 12: 1, 11: 1},
                         1: {14: 1, 13: 1},
                         2: {5: 1, 4: 1},
                         3: {6: 1, 7: 1, 3: 2}}, \
        "the asymmetric exchange must land best-cards-up, chosen-cards-down"
