"""Conformance tests for the role-assignment clauses of both vendored digests.

One test per clause, each citing its clause id in its own docstring and each
calling the real engine — `roles.assign_roles`, `roles.seat_order_for_round`,
`taxation.resolve_schedule`, `game.advance_to_next_round` — rather than
restating the rule in a comment:

    GD-011 role roster and multiplicity    PR-008 title roster
    GD-012 clockwise seating order         PR-010 titles are positional
    GD-021 Merchants pay no tax            PR-011 re-seating is cosmetic
    GD-046 finish order -> next roles      PR-040 finish order -> next titles
                                           PR-041 scoring is optional

Every finish order used here is deliberately NOT the identity permutation, so
no assertion can pass by conflating a seat index with a hierarchy rank.

Pure lane: no database, no ambient randomness — every deal takes an injected
`Random`.

# oft: test -> req~dom.dalmuti4.role-assignment~1
# oft: test -> req~dom.dalmuti4.standings~1
"""

from __future__ import annotations

from collections import Counter
from random import Random

import pytest

from dalmuti4.contracts import Variant
from dalmuti4.engine import game, roles, taxation, variants

GREAT_DALMUTI = Variant.GREAT_DALMUTI
PRESIDENT = Variant.PRESIDENT

# Finish orders (first player out first, the seat still holding cards last).
# None is the identity permutation.
PERMUTED: dict[int, tuple[int, ...]] = {
    4: (2, 0, 3, 1),
    5: (3, 1, 4, 0, 2),
    6: (2, 5, 0, 3, 1, 4),
    7: (4, 0, 6, 2, 5, 1, 3),
    8: (3, 7, 1, 5, 0, 6, 2, 4),
}


def finish_for(player_count: int) -> tuple[int, ...]:
    """A non-identity finish order over `player_count` seats."""
    order = PERMUTED[player_count]
    assert sorted(order) == list(range(player_count)), \
        "test data must name every seat exactly once"
    assert order != tuple(range(player_count)), \
        "test data must not be the identity permutation"
    return order


def completed_state(variant_id: str, finish: tuple[int, ...],
                    **extra: object) -> dict[str, object]:
    """A just-completed round, ready for `game.advance_to_next_round`."""
    state: dict[str, object] = {
        "variant": variant_id,
        "seats": [f"p{seat}" for seat in range(len(finish))],
        "finish_order": list(finish),
        "round_number": 1,
        "host_seat": 0,
        "round_limit": None,
        "standings": [],
    }
    state.update(extra)
    return state


@pytest.mark.parametrize("player_count", range(4, 9))
def test_gd011_one_of_each_named_role_and_n_minus_four_merchants(
        player_count: object) -> None:
    """GD-011: there is exactly one Greater Dalmuti, exactly one Lesser
    Dalmuti, exactly one Lesser Peon and exactly one Greater Peon; every
    remaining player is a Merchant, so a 4-player deal has zero Merchants and
    an N-player deal has N-4. Merchants are strictly ordered among themselves,
    never interchangeable.
    """
    n = int(player_count)
    ruleset = variants.resolve("great-dalmuti")
    finish = finish_for(n)
    assigned = roles.assign_roles(GREAT_DALMUTI, finish, ruleset.role_names)

    expected = {"Greater Dalmuti": 1, "Lesser Dalmuti": 1,
                "Lesser Peon": 1, "Greater Peon": 1}
    if n > 4:
        expected["Merchant"] = n - 4
    assert dict(Counter(seat.role_name for seat in assigned)) == expected, \
        f"{n} players must fill each named role once plus {n - 4} Merchants"

    merchants = [seat for seat in assigned if seat.role_name == "Merchant"]
    assert len(merchants) == n - 4
    # "Varying classes": each Merchant holds its own hierarchy rank, in the
    # order the seats went out - two Merchants are never interchangeable.
    assert [seat.rank_in_hierarchy for seat in merchants] == list(range(2, n - 2))
    assert [seat.seat_index for seat in merchants] == list(finish[2:n - 2]), \
        "Merchant seats must keep their strict order, not be pooled"


def test_gd012_clockwise_order_runs_dalmutis_merchants_peons_and_closes() -> None:
    """GD-012: going clockwise from the Greater Dalmuti the order is Greater
    Dalmuti, Lesser Dalmuti, Merchants in descending class, Lesser Peon,
    Greater Peon, and then back around to the Greater Dalmuti.
    """
    n = 8
    ruleset = variants.resolve("great-dalmuti")
    finish = finish_for(n)
    assigned = roles.assign_roles(GREAT_DALMUTI, finish, ruleset.role_names)
    order = roles.seat_order_for_round(assigned)

    role_of = {seat.seat_index: seat.role_name for seat in assigned}
    assert [role_of[seat] for seat in order] == [
        "Greater Dalmuti", "Lesser Dalmuti", "Merchant", "Merchant",
        "Merchant", "Merchant", "Lesser Peon", "Greater Peon"], \
        "the clockwise order must descend the hierarchy without a gap"

    assert sorted(order) == list(range(n)), "every seat sits exactly once"
    # The circle closing back to the Greater Dalmuti is NOT asserted
    # separately. `order` is the cyclic turn order, so "the seat after the
    # last entry is the first entry" holds for any distinct tuple whatever —
    # it stays true even when `seat_order_for_round` is inverted outright, so
    # no mutation can make such a check fail. The role-sequence assertion
    # above is what pins the Greater Peon last and the Greater Dalmuti first;
    # the closure is a consequence of it, not an independent property.
    assert role_of[order[-2]] == "Lesser Peon", \
        "the Lesser Peon sits on the Greater Peon's right"

    # The order is the hierarchy itself, not the order the roles arrive in:
    # feeding the same roles reversed must not move a single seat.
    assert roles.seat_order_for_round(tuple(reversed(assigned))) == order


@pytest.mark.parametrize("player_count", range(5, 9))
def test_gd021_merchants_neither_give_nor_receive_cards(
        player_count: object) -> None:
    """GD-021: Merchants neither give nor receive cards during taxation in the
    base game - the only seats that exchange anything are the two Dalmutis and
    the two Peons.
    """
    n = int(player_count)
    ruleset = variants.resolve("great-dalmuti")
    finish = finish_for(n)
    assigned = roles.assign_roles(GREAT_DALMUTI, finish, ruleset.role_names)

    merchant_seats = {seat.seat_index for seat in assigned
                      if seat.role_name == "Merchant"}
    assert len(merchant_seats) == n - 4, "this player count must have Merchants"
    for seat in assigned:
        if seat.seat_index in merchant_seats:
            assert seat.tax_cards == 0, \
                f"Merchant at seat {seat.seat_index} must pay and receive nothing"

    assert {seat.seat_index for seat in assigned if seat.tax_cards != 0} == \
        set(finish[:2]) | set(finish[-2:]), \
        "only the two Dalmutis and the two Peons may exchange cards"
    assert sum(seat.tax_cards for seat in assigned) == 0

    # The taxation schedule the engine actually runs names no Merchant seat.
    transfers = taxation.resolve_schedule(roles.seat_order_for_round(assigned),
                                          ruleset.taxation_schedule)
    assert len(transfers) == 4, "two pairs, each transferring in both directions"
    touched = {t.from_seat for t in transfers} | {t.to_seat for t in transfers}
    assert touched.isdisjoint(merchant_seats), \
        "no transfer may name a Merchant seat"


def test_gd046_finish_order_maps_to_next_deals_roles() -> None:
    """GD-046: for the next deal the first player to go out becomes the Greater
    Dalmuti, the second becomes the Lesser Dalmuti, each subsequent finisher
    fills the Merchant seats in descending class, the second-to-last finisher
    becomes the Lesser Peon, and the one player who never went out becomes the
    Greater Peon.
    """
    ruleset = variants.resolve("great-dalmuti")
    finish = finish_for(6)  # (2, 5, 0, 3, 1, 4)
    assigned = roles.assign_roles(GREAT_DALMUTI, finish, ruleset.role_names)

    assert {seat.seat_index: (seat.role_name, seat.rank_in_hierarchy,
                              seat.tax_cards)
            for seat in assigned} == {
        2: ("Greater Dalmuti", 0, 2),
        5: ("Lesser Dalmuti", 1, 1),
        0: ("Merchant", 2, 0),
        3: ("Merchant", 3, 0),
        1: ("Lesser Peon", 4, -1),
        4: ("Greater Peon", 5, -2),
    }, "every seat's next-deal role is fixed by where it finished"

    # The single player who never emptied a hand is last in finish_order and
    # takes the bottom role; the first out takes the top role and leads.
    assert assigned[-1].seat_index == finish[-1]
    assert assigned[-1].role_name == "Greater Peon"
    assert roles.seat_order_for_round(assigned)[0] == finish[0]


@pytest.mark.parametrize("player_count", range(4, 8))
def test_pr008_titles_run_president_through_citizens_to_scum(
        player_count: object) -> None:
    """PR-008: the titles, highest to lowest, are President, Vice-President,
    Citizen(s), Vice-Scum and Scum; the first player out is the President and
    the last player left holding cards is the Scum.

    PR-009a (derived, D-005) resolves the `[SOURCE SILENT]` gap it derives
    from - neither source tables role composition by player count - as:
    exactly one President and one Scum at every count, Vice-President and
    Vice-Scum present at 5+ players (and, as the special case below, at 4
    too), every remaining seat a Citizen. The `.count()` assertions below
    pin that multiplicity across every supported player count, not merely
    the roster order PR-008 alone would require. Citizens' zero tax_cards -
    the other half of PR-009a's claim - is pinned separately by
    test_pr040_finish_order_maps_to_next_hands_titles.

    The bare gap id is deliberately not named here: per D-005 it is exempted
    in test_gate_q_rules_fidelity.py precisely because the derived clause,
    not the gap, is what a test can assert. The gap clause's own content is
    a statement ABOUT the sources ("neither tables role composition"), for
    which no assertion exists or could exist.
    """
    n = int(player_count)
    ruleset = variants.resolve("president")
    assert ruleset.role_names == ("President", "Vice-President", "Citizen",
                                  "Vice-Scum", "Scum"), \
        "the roster must be ordered highest title to lowest"

    finish = finish_for(n)
    assigned = roles.assign_roles(PRESIDENT, finish, ruleset.role_names)
    titles = [seat.role_name for seat in assigned]

    assert titles[0] == "President" and titles.count("President") == 1
    assert titles[-1] == "Scum" and titles.count("Scum") == 1
    assert titles[1] == "Vice-President" and titles.count("Vice-President") == 1
    assert titles[-2] == "Vice-Scum" and titles.count("Vice-Scum") == 1
    assert titles[2:n - 2] == ["Citizen"] * (n - 4), \
        "every seat between the Vice-President and the Vice-Scum is a Citizen"
    assert assigned[0].seat_index == finish[0], "first out is the President"
    assert assigned[-1].seat_index == finish[-1], "last with cards is the Scum"


def test_pr010_titles_are_re_derived_from_each_hands_finish_order() -> None:
    """PR-010: a title is held for exactly one hand and is entirely re-derived
    from that hand's finish order - no title carries over independently of
    finish order.
    """
    ruleset = variants.resolve("president")
    hand_one = (3, 0, 1, 2)
    hand_two = (2, 1, 0, 3)

    first = roles.assign_roles(PRESIDENT, hand_one, ruleset.role_names)
    assert {s.seat_index: s.role_name for s in first}[3] == "President"

    second = roles.assign_roles(PRESIDENT, hand_two, ruleset.role_names)
    titles = {s.seat_index: s.role_name for s in second}
    assert titles[3] == "Scum", \
        "the previous President keeps nothing: finishing last makes it Scum"
    assert titles[2] == "President"

    # Nothing accumulates between calls: hand two's titles are identical
    # whether or not hand one was ever assigned.
    assert roles.assign_roles(PRESIDENT, hand_two, ruleset.role_names) == second

    # Same at the round-lifecycle seam: a completed round carrying a stale
    # `roles` list that names seat 1 President is ignored outright - the next
    # hand's titles come from finish_order and nothing else.
    completed = completed_state(
        "president", hand_two,
        roles=[{"seat_index": 1, "role_name": "President",
                "rank_in_hierarchy": 0, "tax_cards": 2}])
    completed["lesser_roles"] = True
    advanced = game.advance_to_next_round(completed, Random(11))

    assert advanced["roles"] == [
        {"seat_index": s.seat_index, "role_name": s.role_name,
         "rank_in_hierarchy": s.rank_in_hierarchy, "tax_cards": s.tax_cards}
        for s in second], "a stale title must never survive into the next hand"
    assert advanced["current_seat"] == hand_two[0]


def test_pr011_rank_order_is_computed_and_seats_are_never_renumbered() -> None:
    """PR-011: seating order and rank order coincide after reassignment, but
    whether players physically move is cosmetic - the engine computes the
    clockwise rank order and never renumbers a seat to express it.
    """
    ruleset = variants.resolve("great-dalmuti")
    finish = finish_for(6)
    assigned = roles.assign_roles(GREAT_DALMUTI, finish, ruleset.role_names)

    # The roles name the ORIGINAL seat indices, in finish order - they are not
    # re-stamped 0..n-1 in rank order.
    assert [s.seat_index for s in assigned] == list(finish)
    assert [s.rank_in_hierarchy for s in assigned] == list(range(6))
    # Rank order and the (computed) seating order coincide, over those seats.
    order = roles.seat_order_for_round(assigned)
    assert order == finish
    assert sorted(order) == list(range(6))

    # At the round seam the physical seat map is untouched: `seats` keeps its
    # join order and hands stay keyed by the original seat index, with the
    # hierarchy carried separately in `roles`.
    completed = completed_state("great-dalmuti", finish)
    seats_before = list(completed["seats"])  # type: ignore[call-overload]
    advanced = game.advance_to_next_round(completed, Random(5))

    assert advanced["seats"] == seats_before, \
        "players are never physically re-seated by rank"
    by_rank = sorted(advanced["roles"],  # type: ignore[call-overload]
                     key=lambda entry: entry["rank_in_hierarchy"])
    assert [entry["seat_index"] for entry in by_rank] == list(finish)

    # The hands are keyed by ORIGINAL SEAT, not renumbered into rank order.
    # Asserting only that the key SET is {0..5} would be satisfied by any
    # keying scheme at all, rank order included, so it is the mapping that is
    # pinned here: rank r's hand must be filed under that role's seat index.
    # Taxation has already moved cards by the time `advance` returns, so the
    # discriminator is hand SIZE — 80 cards over 6 seats give the top two
    # ranks the surplus (GD-007 starts the deal at the Greater Dalmuti), and
    # taxation preserves every hand's size.
    sizes = {int(seat): sum(hand.values())  # type: ignore[union-attr]
             for seat, hand in advanced["hands"].items()}  # type: ignore[union-attr]
    assert sorted(sizes) == list(range(6)), \
        "every seat is dealt a hand, keyed by its own index"
    assert [sizes[seat] for seat in finish] == [14, 14, 13, 13, 13, 13], \
        "hands are filed under the seat that holds them, never renumbered " \
        "into rank order — the surplus is at the top two RANKS' seats"
    # Not vacuous: rank order and seat order genuinely differ for this finish
    # order, so the assertion above distinguishes the two keyings.
    assert [sizes[seat] for seat in range(6)] != \
        [sizes[seat] for seat in finish]


def test_pr040_finish_order_maps_to_next_hands_titles() -> None:
    """PR-040: titles for the next hand are assigned strictly by the finish
    order of the hand just completed - first out President, second out
    Vice-President, middle finishers Citizens in finish order, second-to-last
    Vice-Scum, and the single player left holding cards the Scum.

    Also pins the half of PR-009a's role-composition ruling that
    test_pr008_titles_run_president_through_citizens_to_scum does not: the
    two Citizen seats below (0 and 3) both carry tax_cards == 0 - they
    exchange no cards.
    """
    ruleset = variants.resolve("president")
    finish = finish_for(6)  # (2, 5, 0, 3, 1, 4)
    assigned = roles.assign_roles(PRESIDENT, finish, ruleset.role_names)

    assert {seat.seat_index: (seat.role_name, seat.rank_in_hierarchy,
                              seat.tax_cards)
            for seat in assigned} == {
        2: ("President", 0, 2),
        5: ("Vice-President", 1, 1),
        0: ("Citizen", 2, 0),
        3: ("Citizen", 3, 0),
        1: ("Vice-Scum", 4, -1),
        4: ("Scum", 5, -2),
    }, "every seat's next-hand title is fixed by where it finished"

    # Citizens keep the finish order between them; the Scum is the seat that
    # never emptied its hand.
    assert [s.seat_index for s in assigned if s.role_name == "Citizen"] == \
        list(finish[2:4])
    assert assigned[-1].seat_index == finish[-1]
    assert roles.seat_order_for_round(assigned) == finish


def test_pr041_scoring_is_optional_and_never_feeds_play() -> None:
    """PR-041: the game can be played indefinitely without scoring - the title
    itself is the reward, and pagat awards points only "if keeping score". A
    caller that never folds standings still gets a full next hand, and that
    hand is identical to the one a score-keeping caller gets.
    """
    finish = finish_for(4)
    unscored = completed_state("president", finish)
    del unscored["standings"]  # this table never kept score at all
    scored = completed_state(
        "president", finish,
        standings=[{"player_id": "p2", "rounds_played": 1,
                    "finishes": [1], "points": 3}])

    unscored_next = game.advance_to_next_round(unscored, Random(3))
    scored_next = game.advance_to_next_round(scored, Random(3))

    assert unscored_next["standings"] == [], \
        "an unscored game must advance without inventing standings"
    assert scored_next["standings"] == scored["standings"], \
        "an opted-in caller's standings ride through untouched"
    assert {k: v for k, v in unscored_next.items() if k != "standings"} == \
        {k: v for k, v in scored_next.items() if k != "standings"}, \
        "scoring must not change a single dealt card, title, or leader"

    # And play continues indefinitely unscored: each further hand still
    # derives a full hierarchy, and no point is ever required to proceed.
    state = unscored_next
    for expected_round in (3, 4, 5):
        state["finish_order"] = list(finish)
        state = game.advance_to_next_round(state, Random(expected_round))
        assert state["round_number"] == expected_round
        assert state["standings"] == []
        assert len(state["roles"]) == len(finish)  # type: ignore[arg-type]
        assert state["current_seat"] == finish[0]
