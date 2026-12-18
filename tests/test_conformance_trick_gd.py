"""Conformance tests for the Great Dalmuti going-out and round-end clauses.

Verify method: each test drives the real trick machine
(`dalmuti4.engine.trick`) with scripted hands and asserts the concrete state
the clause requires — never a truthiness check, and never a mock of the code
under test.

Clauses covered here: GD-036 and PR-029 (passing is always available, even
holding a legal beating play — one behaviour, two clause ids, because
`apply_pass` never consults `Variant`; see the pair classification below the
helpers), GD-041 (going out is automatic, never declared),
GD-042 (a player may go out on a lead, on a following play, or on any set
size, including a lone Jester), GD-043 (play continues clockwise past seats
that are out), GD-044 (the full finish order is recorded, and ties are
impossible), GD-045 (the deal ends when all but one seat have gone out; the
survivor is last and keeps their cards) and GD-053 (the lead passes past a
trick winner who has gone out — the cross-reference clause for GD-040).

# oft: test -> req~dom.dalmuti4.trick-cycle~1
"""

from __future__ import annotations

from dataclasses import fields

import pytest

from dalmuti4.contracts import PlayProposal, Variant
from dalmuti4.engine import trick as tk
from dalmuti4.engine.validation import Pile, validate_play

pytestmark = pytest.mark.conformance

OPEN = Pile(is_open=True, rank=0, count=0, played_by_seat=-1)


def start(seats: tuple[int, ...] = (0, 1, 2, 3),
          lead: int | None = None) -> tk.TrickStatus:
    """A fresh trick with `seats` holding cards and `lead` to play."""
    return tk.TrickStatus(state=tk.TrickState.TRICK_OPEN,
                          current_seat=seats[0] if lead is None else lead,
                          pile=OPEN, consecutive_passes=0,
                          seats_holding_cards=seats, last_seat_to_play=None,
                          finish_order=())


def play(seat: int, rank: int, count: int, wilds: int = 0) -> PlayProposal:
    return PlayProposal(variant=Variant.GREAT_DALMUTI, seat_index=seat,
                        rank=rank, count=count, wilds=wilds)


def scripted_deal() -> tuple[tuple[tk.TrickOutcome, ...],
                             dict[int, dict[int, int]]]:
    """Drive one whole four-seat deal through the real trick machine.

    Every event below is a real `apply_play`/`apply_pass` call against the
    status the previous call returned, and each seat's hand is carried
    forward from `hand_after_play` rather than reasserted, so the finish
    order the deal produces is the engine's, not the script's. The hands are
    chosen so seats empty in the order 2, 0, 3 — deliberately not seat order
    — and so seat 1 never empties at all.

    Returns every outcome in order, plus the seats' final hands.
    """
    hands: dict[int, dict[int, int]] = {
        0: {8: 2, 3: 2},
        1: {7: 2, 12: 2, 5: 2},
        2: {6: 2},
        3: {9: 2, 4: 2},
    }
    outcomes: list[tk.TrickOutcome] = []
    status = start()

    def do_play(seat: int, rank: int, count: int) -> None:
        nonlocal status
        outcome = tk.apply_play(status, play(seat, rank, count), hands[seat])
        assert outcome.rejection is None, (
            f"seat {seat} playing {count}x{rank} was refused: "
            f"{outcome.rejection}")
        if outcome.hand_after_play is not None:
            hands[seat] = outcome.hand_after_play
        status = outcome.status
        outcomes.append(outcome)

    def do_pass(seat: int) -> None:
        nonlocal status
        outcome = tk.apply_pass(status, seat)
        assert outcome.rejection is None, (
            f"seat {seat} passing was refused: {outcome.rejection}")
        status = outcome.status
        outcomes.append(outcome)

    # Trick 1: seat 0 leads; seat 2 empties on its only set, then seat 0
    # empties later in the same trick.
    do_play(0, 8, 2)
    do_play(1, 7, 2)
    do_play(2, 6, 2)
    do_play(3, 4, 2)
    do_play(0, 3, 2)
    do_pass(1)
    do_pass(3)
    # Trick 2: only seats 1 and 3 are left; seat 3 empties and the deal ends.
    do_play(1, 12, 2)
    do_play(3, 9, 2)
    return tuple(outcomes), hands


# Pair classification against tests/test_conformance_trick_pr.py.
#
# `engine.trick` carries no `if variant` branch: the turn pointer, the pass
# count, `finish_order` and the round-end condition are all computed without
# consulting `Variant`. Its one variant-parameterised effect is the wild-card
# removal in `apply_play`, which reads `wild_rank` from the variant registry —
# and no test in either file reaches it, because every proposal in both files
# has `wilds=0`. So a GD test and its PR twin drive the same trick-machine
# code; only `validate_play`, used here as a gate to make a play legal at all,
# behaves differently per variant.
#
# That makes some pairs true duplicates. It does not make all of them
# duplicates, and the count matters: of the seven pairs below exactly ONE is
# identical. The other six each have a side asserting something its twin does
# not, so collapsing them on the shared-code-path argument alone would drop
# real coverage while the suite stayed green.
#
# The twins below are named by test name and NOT by their clause ids, on
# purpose. The q.rules-fidelity gate counts a clause id as cited wherever it
# appears under tests/, comments included — it is a plain regex over file text.
# Naming a President clause here would therefore satisfy that gate from this
# file, where nothing asserts it, and the gate would stop noticing if the test
# that really covers it were deleted. The test names are unique, so nothing is
# lost. PR-029 below is the one exception, and it is earned: the first test in
# this file genuinely asserts it.
#
#   test_pass_is_legal_even_holding_a_beating_play
#     == test_pass_is_legal_even_holding_a_beating_play (PR-029) — DELETED
#        Identical over `apply_pass`; both clause ids are cited here now, and
#        the President copy of this test has since been removed from
#        test_conformance_trick_pr.py, which is why it no longer appears in the
#        greps. Its only distinct content was its precondition's card values,
#        which prove President's rank ordering — a `validate_play` property
#        owned by test_conformance_validation.py, not by this rule — so the
#        deletion cost no coverage. This is the ONE pair resolved by removal.
#
#   test_going_out_is_the_automatic_consequence_of_an_emptying_play
#     != test_playing_the_last_card_goes_out_and_is_recorded
#        This side proves going out is never DECLARED (`PlayProposal` has no
#        field for it) and carries the negative control: the same proposal from
#        a hand with one card to spare is not a going-out. The twin instead
#        proves a later event from the seat that went out is refused. Neither
#        assertion exists on the other side.
#
#   test_a_player_may_go_out_on_any_legal_play_including_a_lone_jester
#     != test_no_restriction_on_going_out_via_a_lead_or_a_two
#        Same rule, but each side proves it against the card its own digest
#        singles out — the lone Jester, which also has to stand as rank 13, and
#        the 2, President's strongest card. Freedom of set size is asserted
#        only here.
#
#   test_play_continues_clockwise_past_a_seat_that_went_out
#     != test_play_continues_after_a_player_goes_out
#     != test_turn_rotation_skips_the_exhausted_seat
#        Not a pair at all: one test here against two there. This test covers
#        the skip-at-every-point claim of the rotation twin, but the
#        play-continues twin additionally runs three go-outs through to
#        ROUND_DONE, which this test does not.
#
#   test_finish_order_records_every_seat_in_the_order_they_went_out
#     != test_finish_order_is_a_total_order_with_no_ties
#        Same clause content, and both sides now discriminate: each runs a deal
#        that empties seats 2, 0, 3, so an implementation recording the finish
#        sorted fails on either. The twin's seats used to go out in seat order,
#        where sorted and went-out order are the same sequence and neither can
#        be told from the other; it was given a non-sorted deal at the same
#        time as the lead-handoff pair below. What still separates the two is
#        their assertions: this side pins the intermediate finish orders, the
#        twin pins how much `finish_order` grows on every single play.
#
#   test_the_deal_ends_when_all_but_one_seat_have_gone_out
#     != test_hand_ends_with_one_holder_whose_cards_are_never_played
#        This side asserts the deal stays live through the first two go-outs
#        and that the survivor's cards come out of the engine unplayed; the
#        twin asserts the refused play leaves the survivor's hand dict
#        unmutated. Different properties.
#
#   test_the_lead_passes_past_a_trick_winner_who_has_gone_out
#     != test_lead_passes_over_the_winner_who_went_out
#        Both sides now carry the discriminating control — a winner still
#        HOLDING cards keeps the lead, so the skip is conditional on having
#        gone out and not on being last to play. This side carried it alone for
#        a while, and without it the twin passed equally against an
#        implementation that skips every seat; the twin has since been brought
#        up to this one, using this test as the reference. Do not remove the
#        control from either side. What still separates them is which branch of
#        the wrap each drives: this side's winner is the TOP seat, so the lead
#        wraps around to seat 0, and the twin never reaches that wrap.
#
# test_trick_ends_only_on_passes_since_the_last_play, in the PR file, has no
# twin here; this file states no pass-counting clause.
#
# Nothing is deleted here. Each of the seven GD clauses above is cited by
# exactly one test, and this file is that citation — so removing a test either
# leaves its clause uncited, failing `test_every_digest_clause_cited_by_a_test`
# in the q.rules-fidelity gate, or parks the id in a docstring with no
# assertion behind it, which is the defect
# that gate's own EXEMPT_BY_DECISION notes were written to stop. The one
# identical pair therefore resolved on the PR side: that file's copy is gone
# and this test carries both clause ids, which is the only order in which the
# deletion leaves PR-029 cited by something that actually asserts it.


def test_pass_is_legal_even_holding_a_beating_play() -> None:
    """GD-036 and PR-029: nothing compels a seat to beat the pile — a pass is
    legal on any following turn even when the seat's own hand holds a play that
    would legally beat what is on the table.

    One test, two clause ids: `apply_pass` never consults `Variant`, so the GD
    and PR statements of this rule are the same code path. A separate
    per-variant test reports two tests' worth of confidence for one behaviour.

    Proven concretely, not merely by `apply_pass`'s signature carrying no
    hand parameter: seat 1's hand below holds a pair of 6s, which
    `validate_play` confirms legally beats the standing pair of 8s (6 is
    stronger than 8 under Great Dalmuti's low-is-strong ordering), and seat 1
    passes instead.
    """
    led = tk.apply_play(start(), play(0, 8, 2), {8: 3}).status
    seat_1_hand = {6: 2, 11: 1}

    would_beat = validate_play(play(1, 6, 2), seat_1_hand, led.pile, 1)
    assert would_beat is None, (
        "seat 1's pair of 6s must be a legal beating play against the "
        "standing pair of 8s, or this is not a compulsory-beating test at "
        "all")

    passed = tk.apply_pass(led, 1)
    assert passed.rejection is None, (
        "a seat holding a legal beating play must still be free to pass "
        "(GD-036: nothing compels beating the pile)")
    assert 1 in passed.status.seats_holding_cards, (
        "declining to play is not a going-out and does not remove the seat")


def test_going_out_is_the_automatic_consequence_of_an_emptying_play() -> None:
    """GD-041: a player who plays their last card has gone out, and going out
    is never a declared action — `PlayProposal` carries no field with which a
    player could announce it, so `apply_play` derives it solely from the hand
    the play leaves behind."""
    assert {f.name for f in fields(PlayProposal)} == {
        "variant", "seat_index", "rank", "count", "wilds"}, (
        "a play names cards only; there is no going-out declaration to make")

    emptying = tk.apply_play(start(), play(0, 8, 2), {8: 2})
    assert emptying.rejection is None
    assert emptying.hand_after_play == {}
    assert emptying.seat_went_out == 0
    assert emptying.status.finish_order == (0,)
    assert 0 not in emptying.status.seats_holding_cards, (
        "a seat that went out no longer holds cards")

    # The identical proposal from a hand with one card to spare is not a
    # going-out: emptiness, not the play, is the trigger.
    same_play_more_cards = tk.apply_play(start(), play(0, 8, 2), {8: 3})
    assert same_play_more_cards.rejection is None
    assert same_play_more_cards.hand_after_play == {8: 1}
    assert same_play_more_cards.seat_went_out is None
    assert same_play_more_cards.status.finish_order == ()
    assert 0 in same_play_more_cards.status.seats_holding_cards


def test_a_player_may_go_out_on_any_legal_play_including_a_lone_jester() -> None:
    """GD-042: nothing restricts which play may be a player's last. Going out
    on a lead, on a following play, on a set of any size, and on a lone
    Jester are all accepted by `validate_play` (through `apply_play`) and all
    record the finish."""
    on_a_lead = tk.apply_play(start(), play(0, 7, 3), {7: 3})
    assert on_a_lead.rejection is None, "going out on a lead is legal"
    assert on_a_lead.seat_went_out == 0
    assert on_a_lead.status.finish_order == (0,)

    led = tk.apply_play(start(), play(0, 8, 2), {8: 3}).status
    on_a_following_play = tk.apply_play(led, play(1, 6, 2), {6: 2})
    assert on_a_following_play.rejection is None, (
        "going out while following is legal")
    assert on_a_following_play.seat_went_out == 1
    assert on_a_following_play.status.finish_order == (1,)

    single = tk.apply_play(start(), play(0, 8, 1), {8: 2}).status
    on_a_single_card = tk.apply_play(single, play(1, 4, 1), {4: 1})
    assert on_a_single_card.rejection is None, "set size is unrestricted"
    assert on_a_single_card.seat_went_out == 1

    lone_jester = tk.apply_play(start(), play(0, 13, 1), {13: 1})
    assert lone_jester.rejection is None, (
        "no clause forbids ending the hand on a lone Jester")
    assert lone_jester.hand_after_play == {}
    assert lone_jester.seat_went_out == 0
    assert lone_jester.status.finish_order == (0,)
    assert lone_jester.status.pile.rank == 13, (
        "a Jester played alone stands as rank 13")


def test_play_continues_clockwise_past_a_seat_that_went_out() -> None:
    """GD-043: a seat that has gone out sits out the rest of the deal, but the
    deal does not stop — the remaining seats keep taking turns in clockwise
    order, skipping the seat that is out, including on the wrap from the
    highest seat back to seat 0."""
    pointers: list[int | None] = []
    status = tk.apply_play(start(), play(0, 9, 2), {9: 3, 1: 2}).status

    gone = tk.apply_play(status, play(1, 6, 2), {6: 2})
    assert gone.seat_went_out == 1
    assert gone.status.state is tk.TrickState.TRICK_LIVE, (
        "one seat out of four going out does not end the deal")
    assert gone.status.seats_holding_cards == (0, 2, 3)
    pointers.append(gone.status.current_seat)

    after_2 = tk.apply_play(gone.status, play(2, 4, 2), {4: 3})
    pointers.append(after_2.status.current_seat)
    after_3 = tk.apply_play(after_2.status, play(3, 2, 2), {2: 2, 11: 1})
    pointers.append(after_3.status.current_seat)
    after_0 = tk.apply_play(after_3.status, play(0, 1, 2), {9: 1, 1: 2})
    pointers.append(after_0.status.current_seat)

    assert pointers == [2, 3, 0, 2], (
        "the turn pointer cycles 0->2->3->0 around the seat that is out")
    assert 1 not in pointers, "a seat that went out is never offered a turn"
    assert after_0.status.state is tk.TrickState.TRICK_LIVE
    assert after_0.status.finish_order == (1,), (
        "the deal continues; only seat 1 has finished so far")
    assert tk.next_seat_holding_cards(after_0.status, 0) == 2
    assert tk.next_seat_holding_cards(after_0.status, 3) == 0


def test_finish_order_records_every_seat_in_the_order_they_went_out() -> None:
    """GD-044: the order in which players go out is recorded in full, and a
    tie is impossible because exactly one seat can go out per accepted play.
    The scripted deal empties seats in the order 2, 0, 3 — not seat order —
    so an implementation that recorded seats sorted, reversed, or only
    partially fails here."""
    outcomes, _ = scripted_deal()
    final = outcomes[-1].status

    went_out = [o.seat_went_out for o in outcomes if o.seat_went_out is not None]
    assert went_out == [2, 0, 3], (
        "each emptying play reports exactly one seat, in play order")

    go_outs = [o for o in outcomes if o.seat_went_out is not None]
    assert go_outs[0].status.finish_order == (2,)
    assert go_outs[1].status.finish_order == (2, 0)
    assert final.finish_order == (2, 0, 3, 1), (
        "finish order is the order seats emptied, not seat order")
    assert sorted(final.finish_order) == [0, 1, 2, 3], (
        "the record is complete: every seat has a finish position")
    assert len(set(final.finish_order)) == len(final.finish_order), (
        "no seat is recorded twice; the finish order can never hold a tie")


def test_the_deal_ends_when_all_but_one_seat_have_gone_out() -> None:
    """GD-045: the deal ends once all players but one have gone out. The
    single remaining seat — which never emptied its hand — takes last place
    in the finish order, and its remaining cards are simply not played."""
    outcomes, hands = scripted_deal()
    go_outs = [o for o in outcomes if o.seat_went_out is not None]

    assert go_outs[0].status.state is tk.TrickState.TRICK_LIVE
    assert len(go_outs[0].status.seats_holding_cards) == 3
    assert go_outs[1].status.state is tk.TrickState.TRICK_LIVE, (
        "with two seats still holding cards the deal is not over")
    assert len(go_outs[1].status.seats_holding_cards) == 2

    final = outcomes[-1]
    assert final.trick_ended is True
    assert final.status.state is tk.TrickState.ROUND_DONE, (
        "the third of four go-outs ends the deal in the same step")
    assert final.status.current_seat is None, "no seat is owed another turn"
    assert final.status.seats_holding_cards == ()
    assert final.status.finish_order[-1] == 1, (
        "the seat that never emptied occupies last place")
    assert 1 not in [o.seat_went_out for o in outcomes], (
        "seat 1 is placed last without ever going out")
    assert hands[1] == {5: 2}, (
        "the last player's remaining cards are simply not played")

    stale = tk.apply_play(final.status, play(1, 5, 2), hands[1])
    assert stale.rejection is not None, "the deal is over; seat 1 plays no more"
    assert stale.rejection.reason == "the round is over"


def test_the_lead_passes_past_a_trick_winner_who_has_gone_out() -> None:
    """GD-053 (which points at GD-040): when everyone passes, the lead goes to
    the seat that made the last play — unless that seat has gone out, in
    which case it passes clockwise to the next seat that still holds cards,
    wrapping past the top seat if need be. Both branches are exercised so a
    lead that always skipped, or never skipped, fails."""
    # Seat 3 wins the trick and goes out on the same play; the lead must wrap
    # forward from seat 3 to seat 0.
    led = tk.apply_play(start(), play(0, 8, 2), {8: 3}).status
    s = tk.apply_pass(led, 1).status
    s = tk.apply_pass(s, 2).status
    winner_out = tk.apply_play(s, play(3, 6, 2), {6: 2})
    assert winner_out.seat_went_out == 3
    assert winner_out.status.last_seat_to_play == 3
    assert winner_out.status.current_seat == 0

    s = tk.apply_pass(winner_out.status, 0).status
    s = tk.apply_pass(s, 1).status
    ended = tk.apply_pass(s, 2)
    assert ended.trick_ended is True
    assert ended.status.state is tk.TrickState.TRICK_OPEN
    assert ended.status.pile.is_open is True
    assert ended.status.current_seat == 0, (
        "the lead wraps clockwise past the winner that went out, to seat 0")
    assert ended.status.current_seat != 3

    # Control: the same all-pass sequence with a winner who still holds cards
    # returns the lead to that winner, so the skip above is conditional on
    # having gone out and not on being the last to play.
    still_in = tk.apply_play(start(), play(0, 8, 2), {8: 3}).status
    t = tk.apply_pass(still_in, 1).status
    t = tk.apply_pass(t, 2).status
    back_to_winner = tk.apply_pass(t, 3)
    assert back_to_winner.trick_ended is True
    assert back_to_winner.status.current_seat == 0, (
        "a winner still holding cards keeps the lead")
