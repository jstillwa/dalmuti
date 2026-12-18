"""Conformance tests for the President trick-end and going-out clauses.

Verify method: one digest clause per test, each driving the real trick machine
(`dalmuti4.engine.trick`) with scripted hands and asserting the concrete state
the clause requires — never a truthiness check, and never a mock of the code
under test.

Clauses covered here: PR-032 (a trick ends only on consecutive passes since
the last play, and its cards then leave play), PR-034 (the lead moves on in
rotation when the player entitled to it has gone out), PR-036 (playing your
last card puts you out for the rest of the hand and records the finish),
PR-037 (the hand does not end at the first player going out), PR-038a
(no last-card restriction — a player may go out on a lead or on a 2), PR-039
(the hand ends with one holder left — the Scum — whose cards are never
played), PR-045 (the turn passes over exhausted players everywhere in the
rotation, the cross-reference clause for PR-034) and PR-046 (the finish
order is a total order; ties cannot arise).

The always-available pass — nothing compels beating the pile, even holding a
legal beating play — is no longer stated here. `apply_pass` never consults
`Variant`, so this file's test and its Great Dalmuti twin drove one code path
and reported two tests' worth of confidence for one behaviour. The surviving
test is
tests/test_conformance_trick_gd.py::test_pass_is_legal_even_holding_a_beating_play,
whose docstring carries both variants' clause ids. The President id is
deliberately not repeated here: nothing in this file asserts that rule any
more, and the q.rules-fidelity gate counts a clause id as cited wherever it
appears under `tests/`, so naming it here would satisfy that gate from a file
with no assertion behind it — the defect the gate exists to catch.

President is the variant under test throughout: its deck is ranks 3-15 with no
wild rank, and the higher rank beats the lower, so every play below is a
strictly higher rank than the pile at the count the pile was led at.

# oft: test -> req~dom.dalmuti4.trick-cycle~1
"""

from __future__ import annotations

import pytest

from dalmuti4.contracts import PlayProposal, Variant
from dalmuti4.engine import trick as tk
from dalmuti4.engine.validation import Pile

pytestmark = pytest.mark.conformance

OPEN = Pile(is_open=True, rank=0, count=0, played_by_seat=-1)


def start(seats: tuple[int, ...] = (0, 1, 2, 3)) -> tk.TrickStatus:
    return tk.TrickStatus(state=tk.TrickState.TRICK_OPEN, current_seat=seats[0],
                          pile=OPEN, consecutive_passes=0,
                          seats_holding_cards=seats, last_seat_to_play=None,
                          finish_order=())


def play(seat: int, rank: int, count: int = 1) -> PlayProposal:
    return PlayProposal(variant=Variant.PRESIDENT, seat_index=seat, rank=rank,
                        count=count, wilds=0)


def test_trick_ends_only_on_passes_since_the_last_play() -> None:
    """PR-032: the trick ends only when every other active player passes
    consecutively *after the last play*, and an intervening play resets that
    count; the completed trick's cards are then out of play.

    Four seats hold cards, so three consecutive passes end the trick. This
    spends two passes, interrupts them with a play, and then shows that two
    further passes still do not end the trick - which they would if the
    counter accumulated across the intervening play (2 + 2 >= 3). Only the
    third pass since that play ends it.
    """
    led = tk.apply_play(start(), play(0, 5), {5: 1, 9: 1})
    assert led.rejection is None
    assert led.status.pile.rank == 5

    first = tk.apply_pass(led.status, 1)
    second = tk.apply_pass(first.status, 2)
    assert second.trick_ended is False
    assert second.status.consecutive_passes == 2

    interrupt = tk.apply_play(second.status, play(3, 9), {9: 2})
    assert interrupt.rejection is None
    assert interrupt.status.consecutive_passes == 0, (
        "an intervening play resets the pass count")
    assert interrupt.status.current_seat == 0

    resumed = tk.apply_pass(interrupt.status, 0)
    resumed = tk.apply_pass(resumed.status, 1)
    assert resumed.trick_ended is False, (
        "passes before the intervening play must not count toward the end")
    assert resumed.status.consecutive_passes == 2

    ended = tk.apply_pass(resumed.status, 2)
    assert ended.trick_ended is True
    assert ended.status.state is tk.TrickState.TRICK_OPEN
    assert ended.status.consecutive_passes == 0
    assert ended.status.pile == OPEN, (
        "the completed trick's cards are set aside, out of play")


def test_lead_passes_over_the_winner_who_went_out() -> None:
    """PR-034: when the player entitled to lead has no cards left, the turn
    moves on.

    Seat 1 wins the trick with its last card; the three remaining holders then
    pass, and the fresh lead must land on seat 2 - the next seat clockwise
    still holding cards - never on the empty-handed winner.

    Carries a discriminating control -- a seat that still holds cards is NOT
    skipped -- because without it this test passes against an implementation
    that always skips. Its GD twin
    (tests/test_conformance_trick_gd.py::test_the_lead_passes_past_a_trick_winner_who_has_gone_out)
    has had that control all along; this test did not, so the property was
    covered only there and this file reported confidence it had not earned.
    """
    led = tk.apply_play(start(), play(0, 4), {4: 1, 6: 1})
    won_and_out = tk.apply_play(led.status, play(1, 10), {10: 1})
    assert won_and_out.seat_went_out == 1
    assert won_and_out.status.last_seat_to_play == 1
    assert 1 not in won_and_out.status.seats_holding_cards

    s = tk.apply_pass(won_and_out.status, 2).status
    s = tk.apply_pass(s, 3).status
    ended = tk.apply_pass(s, 0)
    assert ended.trick_ended is True
    assert ended.status.state is tk.TrickState.TRICK_OPEN
    assert ended.status.current_seat == 2, (
        "the lead moves on in rotation past the winner who went out")
    assert ended.status.current_seat in ended.status.seats_holding_cards

    # The discriminating control. Without it this test passes just as well
    # against an implementation that skips EVERY seat, not only the ones that
    # are out -- "the lead moves on" would read green while the trick rotated
    # past players still holding cards. The GD twin has carried this control
    # all along; PR-034 did not, and its property was covered only by that
    # twin.
    #
    # The setup is `led.status` itself, the state the scenario above already
    # built: seat 0 has made the standing play out of a two-card hand, so it
    # is the seat entitled to the next lead AND still holds a card. Reusing it
    # rather than rebuilding it is what makes this a control -- the two
    # branches share their prefix exactly, and the only thing that differs is
    # whether the last seat to play emptied its hand.
    still_holding = led.status
    assert still_holding.last_seat_to_play == 0
    assert 0 in still_holding.seats_holding_cards, (
        "the control's winner must still hold cards, or it controls nothing")

    t = tk.apply_pass(still_holding, 1).status
    t = tk.apply_pass(t, 2).status
    back_to_winner = tk.apply_pass(t, 3)
    assert back_to_winner.trick_ended is True
    assert back_to_winner.status.state is tk.TrickState.TRICK_OPEN
    assert back_to_winner.status.current_seat == 0, (
        "a seat that still holds cards must NOT be skipped; PR-034 moves the "
        "lead on only when the entitled player has no cards left")


def test_turn_rotation_skips_the_exhausted_seat() -> None:
    """PR-045: the turn passes over a player with no cards left at every
    point in the rotation, not only when the lead is being awarded.

    Seat 1 goes out mid-trick. Thereafter the pointer advancing off seat 3
    wraps to seat 0, and advancing off seat 0 lands on seat 2 - seat 1 is
    never offered a turn again.
    """
    led = tk.apply_play(start(), play(0, 4), {4: 1, 12: 2})
    after_out = tk.apply_play(led.status, play(1, 10), {10: 1}).status
    assert after_out.seats_holding_cards == (0, 2, 3)

    assert tk.next_seat_holding_cards(after_out, 0) == 2, (
        "the seat after 0 is the exhausted seat 1 and must be skipped")
    assert tk.next_seat_holding_cards(after_out, 1) == 2
    assert tk.next_seat_holding_cards(after_out, 3) == 0

    s = tk.apply_pass(after_out, 2)
    assert s.status.current_seat == 3
    s = tk.apply_pass(s.status, 3)
    assert s.trick_ended is False
    assert s.status.current_seat == 0, "the rotation wraps to the lowest holder"

    onward = tk.apply_play(s.status, play(0, 12), led.hand_after_play)
    assert onward.rejection is None
    assert onward.status.current_seat == 2, (
        "the turn passes over the exhausted seat 1")


def test_playing_the_last_card_goes_out_and_is_recorded() -> None:
    """PR-036: a player who plays their last card is out for the rest of the
    hand, and the finish order records it.

    Going out is the automatic consequence of emptying the hand - the seat is
    removed from the holders, appended to `finish_order`, and is never offered
    a turn again; an event it sends afterwards is refused as out of turn.
    """
    led = tk.apply_play(start(), play(0, 4), {4: 1, 7: 1})
    out = tk.apply_play(led.status, play(1, 11), {11: 1})
    assert out.rejection is None
    assert out.hand_after_play == {}, "the seat played its last card"
    assert out.seat_went_out == 1
    assert out.status.finish_order == (1,)
    assert out.status.seats_holding_cards == (0, 2, 3)
    assert out.status.current_seat == 2

    stale = tk.apply_play(out.status, play(1, 12), {12: 1})
    assert stale.rejection is not None
    assert stale.rejection.reason == "it is not your turn"
    assert stale.status == out.status, "a refused event moves nothing"

    seen = []
    s = out.status
    for seat in (2, 3, 0):
        s = tk.apply_pass(s, seat).status
        seen.append(s.current_seat)
    assert 1 not in seen, "a seat that went out is out for the rest of the hand"
    assert s.finish_order == (1,), "the finish order keeps what it recorded"


def test_no_restriction_on_going_out_via_a_lead_or_a_two() -> None:
    """PR-038a (derived, D-005): "A player may go out on any legal play,
    including a lead and including a 2. The sources impose no restriction
    and none is added." Resolves the `[SOURCE SILENT]` gap it derives from,
    which leaves last-card restrictions unruled. (The bare gap id is
    deliberately not named here: per D-005 it is exempted in
    test_gate_q_rules_fidelity.py precisely because the derived clause, not
    the gap, is what a test can assert.)

    Two scenarios neither of which is covered by the ordinary
    last-card test: going out on a LEAD rather than a following play, and
    going out by playing rank 15 - the 2, President's strongest card, the
    one a house rule might single out for a restriction.
    """
    on_a_lead = tk.apply_play(start(), play(0, 8), {8: 1})
    assert on_a_lead.rejection is None, "going out on a lead is legal"
    assert on_a_lead.seat_went_out == 0
    assert on_a_lead.status.finish_order == (0,)

    leading_out_on_a_two = tk.apply_play(start(), play(0, 15), {15: 1})
    assert leading_out_on_a_two.rejection is None, (
        "leading out on a 2 is legal")
    assert leading_out_on_a_two.seat_went_out == 0

    led = tk.apply_play(start(), play(0, 8), {8: 1, 3: 1})
    following_out_on_a_two = tk.apply_play(led.status, play(1, 15), {15: 1})
    assert following_out_on_a_two.rejection is None, (
        "following out on a 2 is legal")
    assert following_out_on_a_two.seat_went_out == 1


def test_play_continues_after_a_player_goes_out() -> None:
    """PR-037: the hand does not end when the first player goes out; the
    remaining players keep playing until all titles are determined.

    With four seats, the round stays live through the first and second seats
    going out and only reaches `ROUND_DONE` when the third does, leaving one
    holder.
    """
    led = tk.apply_play(start(), play(0, 4), {4: 1, 8: 1})
    first = tk.apply_play(led.status, play(1, 5), {5: 1})
    assert first.seat_went_out == 1
    assert first.status.state is tk.TrickState.TRICK_LIVE, (
        "the hand does not end at the first player going out")
    assert first.trick_ended is False
    assert first.status.current_seat == 2

    second = tk.apply_play(first.status, play(2, 6), {6: 1})
    assert second.rejection is None, "a remaining player may still play"
    assert second.seat_went_out == 2
    assert second.status.state is tk.TrickState.TRICK_LIVE
    assert second.status.finish_order == (1, 2)
    assert second.status.seats_holding_cards == (0, 3)
    assert second.status.current_seat == 3

    third = tk.apply_play(second.status, play(3, 9), {9: 1})
    assert third.status.state is tk.TrickState.ROUND_DONE
    assert third.status.finish_order == (1, 2, 3, 0)


def test_hand_ends_with_one_holder_whose_cards_are_never_played() -> None:
    """PR-039: the hand ends when all players but one have emptied their
    hands; that last player is the Scum and their remaining cards are not
    played.

    Seats 0, 1 and 2 go out in turn. The moment seat 2 empties, one holder is
    left, so the round is done in the same step: seat 3 is appended last to
    `finish_order`, the pointer clears, and any further play or pass by the
    Scum is refused - the cards it still holds never reach the pile.
    """
    first = tk.apply_play(start(), play(0, 4), {4: 1})
    assert first.seat_went_out == 0
    second = tk.apply_play(first.status, play(1, 6), {6: 1})
    ended = tk.apply_play(second.status, play(2, 8), {8: 1})

    assert ended.rejection is None
    assert ended.trick_ended is True
    assert ended.status.state is tk.TrickState.ROUND_DONE
    assert ended.status.current_seat is None
    assert ended.status.seats_holding_cards == ()
    assert ended.status.finish_order == (0, 1, 2, 3)
    assert ended.status.finish_order[-1] == 3, "the last holder is the Scum"

    scum_hand = {15: 2, 14: 1}
    refused = tk.apply_play(ended.status, play(3, 15), scum_hand)
    assert refused.rejection is not None
    assert refused.rejection.reason == "the round is over"
    assert refused.hand_after_play is None, "the Scum's cards are not played"
    assert refused.status.pile == ended.status.pile
    assert scum_hand == {15: 2, 14: 1}

    refused_pass = tk.apply_pass(ended.status, 3)
    assert refused_pass.rejection is not None
    assert refused_pass.status == ended.status


def test_finish_order_is_a_total_order_with_no_ties() -> None:
    """PR-046: exactly one player goes out per hand-emptying play, so the
    finish order is a total order and role reassignment never meets a tie.

    Each accepted play reports a single `seat_went_out` and lengthens
    `finish_order` by exactly one, or by none when the hand is not emptied;
    the round-ending play is the one exception, appending the seat that went
    out AND the one seat still holding cards. No seat appears twice.

    The deal below empties seats in the order 2, 0, 3 - deliberately NOT seat
    order - so the finish order it produces, (2, 0, 3, 1), differs from its
    own sort. That is what makes the assertions discriminating: an
    implementation that recorded finishes sorted, or in seat order, fails
    here. This test previously ran its seats out as 0, 1, 2 and asserted
    (0, 1, 2, 3), a sequence identical to its own sort, so it could not tell
    "records the order seats went out" from "records the seats sorted" - the
    same missing-control shape its GD twin
    (tests/test_conformance_trick_gd.py::test_finish_order_records_every_seat_in_the_order_they_went_out)
    has never had.

    Every event is a real call against the status the previous call returned
    and each hand is carried forward from `hand_after_play`, so the order
    below is the engine's, not the script's.
    """
    hands: dict[int, dict[int, int]] = {
        0: {5: 2, 12: 2},
        1: {6: 2, 8: 2, 4: 2},
        2: {7: 2},
        3: {9: 2, 13: 2},
    }
    status = start()
    growth: list[tuple[int, ...]] = []
    went_out: list[int] = []

    def do_play(seat: int, rank: int) -> None:
        nonlocal status
        before = status.finish_order
        outcome = tk.apply_play(status, play(seat, rank, 2), hands[seat])
        assert outcome.rejection is None, (
            f"seat {seat} playing 2x{rank} was refused: {outcome.rejection}")
        if outcome.hand_after_play is not None:
            hands[seat] = outcome.hand_after_play
        status = outcome.status
        growth.append(tuple(s for s in status.finish_order if s not in before))
        if outcome.seat_went_out is not None:
            went_out.append(outcome.seat_went_out)
            assert growth[-1][0] == outcome.seat_went_out, (
                "the seat this play emptied is placed before any seat the "
                "round end sweeps up behind it")

    def do_pass(seat: int) -> None:
        nonlocal status
        before = status.finish_order
        outcome = tk.apply_pass(status, seat)
        assert outcome.rejection is None, (
            f"seat {seat} passing was refused: {outcome.rejection}")
        assert outcome.seat_went_out is None
        status = outcome.status
        assert status.finish_order == before, "a pass places nobody"

    # Trick 1: seat 2 empties on its only set, then seat 0 empties later in
    # the same trick, so the first two finishers are 2 then 0.
    do_play(0, 5)
    do_play(1, 6)
    do_play(2, 7)
    do_play(3, 9)
    do_play(0, 12)
    do_pass(1)
    do_pass(3)
    # Trick 2: only seats 1 and 3 are left; seat 3 empties, which leaves one
    # holder and ends the round in the same step.
    do_play(1, 8)
    do_play(3, 13)

    assert went_out == [2, 0, 3], "one seat goes out per play, in play order"
    assert growth == [(), (), (2,), (), (0,), (), (3, 1)], (
        "each play places at most the one seat it emptied; only the "
        "round-ending play also places the single remaining holder")
    assert status.state is tk.TrickState.ROUND_DONE
    assert status.finish_order == (2, 0, 3, 1), (
        "the finish order is the order seats emptied, not seat order")
    assert status.finish_order != tuple(sorted(status.finish_order)), (
        "this deal's go-out order is not its sorted order, which is what "
        "lets the assertion above tell the two apart")
    assert len(set(status.finish_order)) == len(status.finish_order), (
        "no seat may be recorded twice - a tie is impossible")
    assert sorted(status.finish_order) == [0, 1, 2, 3], (
        "the finish order is total: every seat placed, exactly once")
