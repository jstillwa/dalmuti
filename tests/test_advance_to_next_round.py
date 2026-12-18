"""Multi-round advance: role assignment + automatic taxation into the next
playable round.

Proves `game.advance_to_next_round` composes the built-and-tested primitives
(roles, deal, the taxation saga) into a fully-playable next-round state that
conserves every card, seats the top role to lead, taxes in the correct
direction, and is deterministic under an injected `Random`.

# oft: test -> req~dom.dalmuti4.round-lifecycle~1
"""

from __future__ import annotations

from random import Random

import pytest

from conftest import VARIANTS
from dalmuti4.contracts import GameCommand, Variant
from dalmuti4.engine import deck as deckm
from dalmuti4.engine import game
from dalmuti4.engine import roles as rolesm
from dalmuti4.engine import round as rnd
from dalmuti4.engine import taxation as tx
from dalmuti4.engine import variants
from dalmuti4.engine.hand import add_cards, remove_cards

# A four-seat completed round. finish_order is deliberately NOT identity order
# so "seat index" and "hierarchy rank" cannot be silently conflated: seat 2
# finished first (takes the top role and leads), seat 1 finished last (takes
# the bottom role). standings is pre-populated to prove it is carried, never
# re-folded.
FINISH_ORDER = (2, 0, 3, 1)


def completed_state(variant: str, lesser_roles: bool = True) -> dict[str, object]:
    return {
        "variant": variant,
        "seats": ["p0", "p1", "p2", "p3"],
        "finish_order": list(FINISH_ORDER),
        "round_number": 1,
        "host_seat": 0,
        "round_limit": None,
        "lesser_roles": lesser_roles,
        "standings": [
            {"player_id": "p2", "rounds_played": 1, "finishes": [1], "points": 3},
        ],
    }


def settled(prior: dict[str, object], seed: int) -> dict[str, object]:
    """`advance_to_next_round` for a deal that genuinely REACHES taxation.

    A Great-Dalmuti deal that gives one seat both Jesters pauses at GD-025a's
    declaration window instead of taxing, so the state comes back with the
    UNTAXED deal and no seat to act. Every assertion in this file is about the
    taxed, playable round, and most of them would still pass against an untaxed
    one — the deck is conserved either way, the hands are str-keyed either way —
    so a seed that quietly started qualifying would hollow this suite out
    without turning it red. Asserting the window stayed shut is what keeps that
    failure loud. (tests/test_dispatch_revolution.py owns the paused case; this
    is the same guard tests/test_gate_q_functional_suitability.py already
    applies to its own fixture seed.)
    """
    state = game.advance_to_next_round(prior, Random(seed))
    assert not game.revolution_window_is_open(state), (
        f"seed {seed} dealt one seat both Jesters, so this round paused at the "
        f"revolution declaration window instead of taxing; every taxation "
        f"assertion below would be inspecting an untaxed deal. Pick a seed "
        f"whose deal qualifies no seat."
    )
    return state


def total(hands: dict[int, dict[int, int]]) -> dict[int, int]:
    out: dict[int, int] = {}
    for hand in hands.values():
        for rank, count in hand.items():
            out[rank] = out.get(rank, 0) + count
    return out


def int_hands(state: dict[str, object]) -> dict[int, dict[int, int]]:
    return {int(seat): {int(rank): count for rank, count in hand.items()}
            for seat, hand in state["hands"].items()}  # type: ignore[union-attr]


@pytest.mark.parametrize("variant", VARIANTS)
def test_advance_is_deterministic_under_the_injected_random(variant: object) -> None:
    """Same completed_state + same seed -> byte-identical next round; a
    different seed -> a different deal. Randomness is injected, never ambient:
    only `round.deal` consumes the `Random`, and it draws nothing from a
    module-level source."""
    v = str(variant)
    first = settled(completed_state(v), 42)
    again = settled(completed_state(v), 42)
    other = settled(completed_state(v), 99)

    assert first == again, "same seed must reproduce the round exactly"
    assert first["hands"] != other["hands"], \
        "a different seed must produce a different deal"


@pytest.mark.parametrize("variant", VARIANTS)
def test_taxation_conserves_the_whole_deck(variant: object) -> None:
    """The load-bearing invariant: after automatic taxation the multiset of
    every card across every hand equals `build_deck(variant)` exactly - no
    card duplicated, none lost - for BOTH variants."""
    v = Variant(str(variant))
    state = settled(completed_state(v.value), 42)
    assert total(int_hands(state)) == deckm.build_deck(v)


@pytest.mark.parametrize("variant", VARIANTS)
def test_top_role_seat_leads_the_new_round(variant: object) -> None:
    """The first finisher takes the top role and leads: current_seat is
    `seat_order_for_round(roles)[0]`, and the roles derive from finish_order."""
    v = Variant(str(variant))
    rs = variants.resolve(v.value)
    state = settled(completed_state(v.value), 42)

    roles = rolesm.assign_roles(v, FINISH_ORDER, rs.role_names)
    leader = rolesm.seat_order_for_round(roles)[0]
    assert state["current_seat"] == leader
    assert leader == FINISH_ORDER[0], \
        "the seat that finished first must lead the next round"
    assert state["current_seat"] in state["seats_holding_cards"]  # type: ignore[operator]


@pytest.mark.parametrize("variant", VARIANTS)
def test_taxation_direction_peon_gives_best_dalmuti_returns_worst(
        variant: object) -> None:
    """Direction proof by exact reconstruction: each low-role seat surrenders
    its BEST cards (forced) and each high-role seat returns its WORST cards
    (the digest default), so the produced hands equal the mechanical exchange
    computed independently from the same seeded deal. As a consequence the top
    seat ends at least as strong and the bottom seat no longer holds its former
    strongest card.

    Four seats means two disjoint taxation pairs and no neutral middle, so the
    whole post-tax hand set is reconstructable card-for-card."""
    v = Variant(str(variant))
    rs = variants.resolve(v.value)
    seed = 42

    state = settled(completed_state(v.value), seed)
    taxed = int_hands(state)

    roles = rolesm.assign_roles(v, FINISH_ORDER, rs.role_names)
    hierarchy = rolesm.seat_order_for_round(roles)

    # Reproduce the internal deal: taxation is deterministic, so a fresh
    # Random(seed) yields the exact hands advance dealt before taxing them.
    # Dealing starts at the Greater Dalmuti and proceeds down the hierarchy
    # (GD-007), so dealt position i belongs to `hierarchy[i]` — keying these by
    # join-order seat would compare the exchange against the wrong hands.
    pre_tuple = rnd.deal(deckm.build_deck(v), 4, Random(seed))
    pre = {hierarchy[position]: dict(hand)
           for position, hand in enumerate(pre_tuple)}

    expected = {seat: dict(hand) for seat, hand in pre.items()}
    for depth, cards in rs.taxation_schedule:
        top, bottom = hierarchy[depth], hierarchy[4 - 1 - depth]
        if depth >= 4 - 1 - depth:
            break
        surrendered = tx._select_cards(pre[bottom], cards, v, strongest=True)
        returned = tx._select_cards(pre[top], cards, v, strongest=False)
        for rank, count in returned.items():
            expected[top] = remove_cards(expected[top], rank, count)
        for rank, count in surrendered.items():
            expected[top] = add_cards(expected[top], rank, count)
        for rank, count in surrendered.items():
            expected[bottom] = remove_cards(expected[bottom], rank, count)
        for rank, count in returned.items():
            expected[bottom] = add_cards(expected[bottom], rank, count)

    assert taxed == expected, \
        "post-tax hands must equal the best-surrendered / worst-returned exchange"

    # Hand sizes are preserved: every seat gave exactly as many as it received.
    for seat in range(4):
        assert sum(taxed[seat].values()) == sum(pre[seat].values())

    # Spot-check the outer pair directly: the bottom seat's single strongest
    # rank is gone, and the top seat ends at least as strong.
    top, bottom = hierarchy[0], hierarchy[-1]
    strongest_rank = next(iter(tx._select_cards(pre[bottom], 1, v,
                                                strongest=True)))
    assert taxed[bottom].get(strongest_rank, 0) < pre[bottom].get(strongest_rank, 0), \
        "the bottom seat must have surrendered its former strongest card"

    def strength(hand: dict[int, int]) -> int:
        # Higher = stronger, reading the variant's direction rather than
        # hardcoding: low_is_strong flips the sign.
        return sum((-rank if rs.low_is_strong else rank) * count
                   for rank, count in hand.items())

    assert strength(taxed[top]) >= strength(pre[top]), \
        "the top role must end with at least as strong a hand as before tax"


@pytest.mark.parametrize("variant", VARIANTS)
def test_produced_state_is_playable(variant: object) -> None:
    """Feeding advance's output to apply_command for a card the new current
    seat holds is accepted (rejection None) and removes the card - proving the
    produced state is a real, playable trick_open state."""
    v = Variant(str(variant))
    state = settled(completed_state(v.value), 42)

    seat = int(state["current_seat"])  # type: ignore[arg-type]
    hand = state["hands"][str(seat)]  # type: ignore[index]
    rank = sorted(int(r) for r in hand)[0]
    before = hand[str(rank)]

    command = GameCommand(game_id="G1", channel_id="C1", actor_id="p0",
                          verb="play",
                          args={"seat": str(seat), "rank": str(rank),
                                "count": "1"},
                          event_id="E1", platform="slack")
    result = game.apply_command(state, command)

    assert result.rejection is None, "the leading seat's own card must be legal"
    after = result.state["hands"][str(seat)].get(str(rank), 0)  # type: ignore[union-attr]
    assert after == before - 1, "the played card must be removed from the hand"


@pytest.mark.parametrize("variant", VARIANTS)
def test_round_number_incremented_and_finish_order_reset(variant: object) -> None:
    """The round counter advances by one and finish_order is emptied; the
    lobby-carried fields (host_seat, round_limit) and standings ride through
    unchanged - standings is carried, never re-folded (D-010/R-004)."""
    v = str(variant)
    prior = completed_state(v)
    state = settled(prior, 1)

    assert state["round_number"] == 2
    assert state["finish_order"] == []
    assert state["trick_state"] == "trick_open"
    assert state["consecutive_passes"] == 0
    assert state["last_seat_to_play"] is None
    assert state["host_seat"] == prior["host_seat"]
    assert state["round_limit"] == prior["round_limit"]
    assert state["standings"] == prior["standings"], \
        "standings are carried forward unchanged, not re-folded"


@pytest.mark.parametrize("variant", VARIANTS)
def test_assigned_roles_are_persisted_and_projected(variant: object) -> None:
    """The hierarchy survives the return, in committed state.

    Before this, `assign_roles`' output existed only as a local and everything
    but `hierarchy[0]` was thrown away, so no reader downstream could tell who
    held which role — `seats` is the JOIN-order seat map and is carried
    forward unchanged, which this asserts directly so the two can never be
    conflated again."""
    v = Variant(str(variant))
    rs = variants.resolve(v.value)
    prior = completed_state(v.value)
    state = settled(prior, 42)

    expected = rolesm.assign_roles(v, FINISH_ORDER, rs.role_names)
    assert state["roles"] == [
        {"seat_index": role.seat_index, "role_name": role.role_name,
         "rank_in_hierarchy": role.rank_in_hierarchy,
         "tax_cards": role.tax_cards} for role in expected]

    # The persisted roles are the hierarchy; `seats` is NOT and never becomes it.
    assert state["seats"] == prior["seats"]
    by_rank = sorted(state["roles"],  # type: ignore[call-overload]
                     key=lambda r: r["rank_in_hierarchy"])
    assert [r["seat_index"] for r in by_rank] == list(FINISH_ORDER)
    assert by_rank[0]["seat_index"] == state["current_seat"]

    # The public projection carries them, so a public renderer can name a role
    # without ever touching full state (req~q.security~1's projection rule).
    projected = game.public_projection(state)
    assert projected["roles"] == state["roles"]
    assert projected["round_number"] == 2


def test_round_one_stamps_an_explicitly_empty_hierarchy() -> None:
    """Round one has no hierarchy to assign (D-013), and says so explicitly
    rather than leaving the field unwritten."""
    started = {"variant": "great-dalmuti", "seats": ["p0", "p1", "p2", "p3"],
               "host_seat": 0, "round_limit": 5, "lobby_state": "started"}
    dealt = game.deal_new_game(started, Random(3))
    assert dealt["roles"] == []
    assert game.public_projection(dealt)["roles"] == []


def test_revolution_window_is_total_over_malformed_persisted_state() -> None:
    """`revolution_window` degrades to `{}` for every malformed shape, and a
    NON-EMPTY result always carries an `int()`-able seat.

    That second half is the guarantee, not a nicety. Both readers index
    straight into the result once they see the window open —
    `pacing.next_deadline` does `int(window["seat"])` BEFORE `commit_turn`
    (so a raise 500s the command and commits nothing), and `commands.route`
    does the same AFTER (where the state is already committed, so a raise
    loses every view for that turn: the prompt, the board and any
    announcement). A window that cannot name its seat is therefore rejected
    whole rather than passed along half-formed.

    No production writer can produce these — `deal_next_round` is the only
    writer of the key and always writes both fields — so this pins a contract,
    not a live bug. It is worth pinning because the docstring previously
    CLAIMED this totality while guarding only `isinstance(window, dict)`.
    """
    malformed = [
        ({}, "a state predating the field"),
        ({"revolution": {"window": "open"}}, "open, but naming no seat"),
        ({"revolution": {"seat": "x", "window": "open"}}, "non-numeric seat"),
        ({"revolution": {"seat": "", "window": "open"}}, "empty seat"),
        ({"revolution": {"seat": "-1", "window": "open"}}, "negative seat"),
        ({"revolution": {"seat": "1.5", "window": "open"}}, "non-integer seat"),
        ({"revolution": {"seat": None, "window": "open"}}, "null seat"),
        # `"²".isdigit()` is True while `int("²")` raises, so a guard written
        # with `isdigit` would pass this through and crash both readers.
        ({"revolution": {"seat": "²", "window": "open"}}, "isdigit-not-decimal"),
        ({"revolution": "open"}, "value is a bare string"),
        ({"revolution": 5}, "value is an int"),
        ({"revolution": None}, "value is null"),
        ({"revolution": ["open"]}, "value is a list"),
        ({"revolution": {}}, "value is an empty dict"),
    ]
    for state, why in malformed:
        assert game.revolution_window(state) == {}, (
            f"{why}: a window a reader cannot act on must degrade to {{}}, "
            f"not pass through; got {game.revolution_window(state)!r}")
        assert game.revolution_window_is_open(state) is False, (
            f"{why}: nothing is pending when there is no usable window")

    # The postcondition holds where a window IS usable, so the guard rejects
    # only the unusable ones — a guard that rejected everything would pass the
    # loop above while breaking the feature outright.
    for seat, kind in [("2", "str seat, the persisted convention"),
                       (3, "int seat, coerced")]:
        window = game.revolution_window(
            {"revolution": {"seat": seat, "window": "open"}})
        assert window == {"seat": str(seat), "window": "open"}, kind
        assert int(window["seat"]) == int(seat), (
            f"{kind}: a non-empty window must always name an int()-able seat")
        assert game.revolution_window_is_open(
            {"revolution": {"seat": seat, "window": "open"}}) is True

    # A real dealt window still reads back — the guard must not reject the
    # shape PRODUCTION writes, which is the one case hand-built states cannot
    # prove on their own.
    state = completed_state("great-dalmuti")
    dealt = game.deal_next_round(state, Random(7))
    if game.revolution_window_is_open(dealt):
        assert int(game.revolution_window(dealt)["seat"]) >= 0


def test_round_number_defaults_to_one_when_absent() -> None:
    """A completed_state without an explicit round_number is treated as round
    one, so the produced round is round two."""
    state = completed_state("great-dalmuti")
    del state["round_number"]
    advanced = settled(state, 1)
    assert advanced["round_number"] == 2
