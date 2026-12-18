"""The trick cycle: the state machine that owns the turn pointer.

# oft: impl -> req~dom.dalmuti4.trick-cycle~1

Shape: state-machine. Transition table in decomposition/02_logic.md.

The rule this module exists to get right: passing does NOT remove a seat from
the trick. Both oracles say so explicitly (GD-037, PR-030); the widespread
house rule that a passed player is out for the trick is a regional variant, and
implementing it by reflex is the most likely way to ship a wrong game.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum

from ..contracts import PlayProposal
from .validation import Pile, Rejection


class TrickState(str, Enum):
    """States of the trick machine. `ROUND_DONE` is absorbing."""

    TRICK_OPEN = "trick_open"
    TRICK_LIVE = "trick_live"
    ROUND_DONE = "round_done"


@dataclass(frozen=True)
class TrickStatus:
    """The trick machine's full state.

    Invariants (02_logic.md):
      - `current_seat` never names a seat whose hand is empty.
      - a seat that passed stays eligible; `current_seat` returns to it on the
        next cycle. Only going out removes a seat.
      - `consecutive_passes` counts passes since the most recent accepted play;
        any accepted play resets it to 0.
      - `turn_order` is the clockwise circular order of seats for the round.
    """

    state: TrickState
    current_seat: int | None
    pile: Pile
    consecutive_passes: int
    seats_holding_cards: tuple[int, ...]
    last_seat_to_play: int | None
    finish_order: tuple[int, ...]
    turn_order: tuple[int, ...] = ()


@dataclass(frozen=True)
class TrickOutcome:
    """The result of applying one event to the trick machine.

    `rejection` is set when the event was refused; `status` is then unchanged,
    because a rejected event must never advance the pointer.

    `trick_ended` is True whenever this event closes out the trick - either an
    all-holders consecutive pass reopens it for the next lead (`status.state`
    becomes `TRICK_OPEN`), or the play that just went out leaves at most one
    seat holding cards, which ends the round in the same step (`status.state`
    becomes `ROUND_DONE` and `status.current_seat` is None). Both cases set
    `trick_ended=True` identically, so a caller must branch on `status.state`
    before announcing who leads next - `trick_ended` alone never says whether
    there is a next lead.

    `hand_after_play` is the played seat's hand with the played cards (and any
    wilds) removed - `apply_play` already computes this to decide whether the
    seat went out, and surfacing it here gives the command layer a single
    source of truth for the removal instead of re-deriving it from the
    proposal. It is populated only by an *accepted* `apply_play`; a rejection,
    a `pass`, or an `auto_pass` moves no cards, so on every other outcome this
    field is None - never a copy of an unchanged hand, so "nothing moved" and
    "moved zero cards" stay distinguishable and a caller never overwrites a
    stored hand with a stale duplicate of itself.

    `auto_passed` is True only on an *accepted* outcome of `apply_auto_pass` -
    the stall handler passing on a player's behalf rather than the player's
    own choice - so a caller knows which outcomes to announce publicly per
    req~dom.dalmuti4.stall-handling~1. It is False on every outcome of
    `apply_play` and `apply_pass`, and False on a *rejected* `apply_auto_pass`
    (the lead case), because nothing was actually auto-passed there.
    """

    status: TrickStatus
    rejection: Rejection | None
    trick_ended: bool
    seat_went_out: int | None
    hand_after_play: dict[int, int] | None
    auto_passed: bool


def apply_play(status: TrickStatus, proposal: PlayProposal,
               hand: dict[int, int]) -> TrickOutcome:
    """Apply a `play_set` event.

    Precondition: `hand` is the server-held hand of `proposal.seat_index`.
    Postcondition: on acceptance the pile becomes the played set,
    `consecutive_passes` resets to 0, and `current_seat` advances to the next
    seat holding cards, skipping any seat that has already gone out — play
    continues clockwise around the seats still in the game (GD-043, PR-037);
    on rejection `status` is returned unchanged with a
    Rejection naming the clause (delegated to req~dom.dalmuti4.play-validation~1).
    Postcondition: a play that empties the hand has *gone out* — this is
    never a declared action, only the automatic consequence of a play that
    happens to exhaust the hand, on a lead or a following play of any size
    (GD-041, GD-042, PR-036). It appends the seat to `finish_order` and
    removes it from `seats_holding_cards`; exactly one seat can go out per
    accepted play, so `finish_order` never records a tie (GD-044, PR-046).
    """
    from .hand import is_empty, remove_cards
    from .validation import validate_play

    if status.state is TrickState.ROUND_DONE:
        return TrickOutcome(
            status,
            Rejection("the round is over", "req~dom.dalmuti4.trick-cycle~1"),
            False, None, None, False)

    rejection = validate_play(proposal, hand, status.pile, status.current_seat)
    if rejection is not None:
        return TrickOutcome(status, rejection, False, None, None, False)

    seat = proposal.seat_index
    total = proposal.count + proposal.wilds
    remaining = remove_cards(hand, proposal.rank, proposal.count)
    if proposal.wilds:
        from .variants import resolve
        wild_rank = resolve(proposal.variant.value).wild_rank
        if wild_rank is not None:
            remaining = remove_cards(remaining, wild_rank, proposal.wilds)

    seats = status.seats_holding_cards
    finish = status.finish_order
    went_out: int | None = None
    if is_empty(remaining):
        went_out = seat
        seats = tuple(s for s in seats if s != seat)
        finish = finish + (seat,)

    pile = Pile(is_open=False, rank=proposal.rank, count=total,
               played_by_seat=seat)
    advanced = replace(status, state=TrickState.TRICK_LIVE, pile=pile,
                       consecutive_passes=0, seats_holding_cards=seats,
                       last_seat_to_play=seat, finish_order=finish)

    if went_out is not None and len(seats) <= 1:
        # GD-039/PR-033: the last set standing wins the trick, but with at
        # most one seat still holding cards the round itself is over too
        # (GD-045, PR-039) — the remaining seat is appended to finish_order
        # alongside the seat that just went out, per 02_logic.md's
        # round_done row.
        finish = finish + tuple(s for s in seats if s not in finish)
        final = replace(advanced, state=TrickState.ROUND_DONE,
                        current_seat=None, finish_order=finish,
                        seats_holding_cards=())
        return TrickOutcome(final, None, True, went_out, remaining, False)

    nxt = next_seat_holding_cards(advanced, seat)
    return TrickOutcome(replace(advanced, current_seat=nxt), None, False,
                        went_out, remaining, False)


def apply_pass(status: TrickStatus, seat_index: int) -> TrickOutcome:
    """Apply a `pass` event.

    Precondition: `seat_index` is `current_seat`.
    Postcondition: the passing seat REMAINS in `seats_holding_cards` and will
    be offered the turn again (GD-037, PR-030).
    Postcondition: a pass is available on any following turn regardless of
    whether the seat holds a legal beating play — nothing compels beating the
    pile (GD-036, PR-029). Only a lead cannot be passed, which is this
    function's own turn-order rule, not the always-available passing clause.
    Postcondition: when this pass completes a consecutive pass by every seat
    holding cards other than the last to play, the trick ends, the pile is set
    aside out of play (GD-038), and `current_seat` becomes the last seat to
    play, or the next seat holding cards if that seat has gone out (GD-040,
    GD-053, PR-034, PR-045).
    """
    if status.state is TrickState.ROUND_DONE:
        return TrickOutcome(
            status,
            Rejection("the round is over", "req~dom.dalmuti4.trick-cycle~1"),
            False, None, None, False)
    if status.current_seat != seat_index:
        return TrickOutcome(
            status,
            Rejection("it is not your turn", "req~dom.dalmuti4.trick-cycle~1"),
            False, None, None, False)
    if status.state is TrickState.TRICK_OPEN:
        return TrickOutcome(
            status,
            Rejection("a lead cannot be passed; you must play",
                      "req~dom.dalmuti4.trick-cycle~1"),
            False, None, None, False)

    # GD-037/PR-030: a pass never removes `seat_index` from
    # `seats_holding_cards`. The trick ends only once every OTHER seat still
    # holding cards has passed consecutively since the last accepted play —
    # the last seat to play is excluded from that count even when it has
    # since gone out, because GD-038/PR-032 count holders who must still be
    # given the chance to beat the pile, not seats owed a courtesy re-pass.
    passes = status.consecutive_passes + 1
    others = [s for s in status.seats_holding_cards
             if s != status.last_seat_to_play]
    if passes >= len(others):
        lead = status.last_seat_to_play
        if lead is None or lead not in status.seats_holding_cards:
            # GD-040/PR-034: the trick winner went out, so the lead passes
            # clockwise to the next seat still holding cards.
            lead = next_seat_holding_cards(
                status, lead if lead is not None else seat_index)
        ended = replace(status, state=TrickState.TRICK_OPEN,
                        pile=Pile(True, 0, 0, -1), consecutive_passes=0,
                        current_seat=lead)
        return TrickOutcome(ended, None, True, None, None, False)

    nxt = next_seat_holding_cards(status, seat_index)
    return TrickOutcome(
        replace(status, consecutive_passes=passes, current_seat=nxt),
        None, False, None, None, False)


def apply_auto_pass(status: TrickStatus, seat_index: int) -> TrickOutcome:
    """Apply an `auto_pass` event raised by the stall handler.

    Postcondition: identical to `apply_pass` except that the outcome is marked
    for public announcement; when the seat holds the lead the event is refused
    instead, because leading requires a discretionary card choice the system
    will not make for a player (delegated to req~dom.dalmuti4.stall-handling~1).
    """
    if status.state is TrickState.ROUND_DONE:
        # 02_logic.md's round_done row for auto_pass reads "ignore the stale
        # timer" (not "reject" as its pass row does) - a stall timer firing
        # after the round already ended naturally is not a player-facing
        # error, so it is absorbed silently rather than surfaced as a
        # Rejection.
        return TrickOutcome(status, None, False, None, None, False)
    if status.state is TrickState.TRICK_OPEN:
        return TrickOutcome(
            status,
            Rejection("a lead requires a card choice and is never auto-played",
                      "req~dom.dalmuti4.stall-handling~1"),
            False, None, None, False)
    outcome = apply_pass(status, seat_index)
    if outcome.rejection is not None:
        return outcome
    return replace(outcome, auto_passed=True)


def next_seat_holding_cards(status: TrickStatus, from_seat: int) -> int | None:
    """The next seat clockwise from `from_seat` that still holds cards.

    Postcondition: returns None when no seat qualifies, which is the condition
    that ends the round.
    Postcondition: never returns a seat in `finish_order`.
    Postcondition: rotates clockwise through `status.turn_order` when set,
    falling back to ascending seat index order for legacy states or unit tests.
    """
    seats = status.seats_holding_cards
    if not seats:
        return None
    order = status.turn_order
    if not order:
        ordered = sorted(seats)
        for seat in ordered:
            if seat > from_seat:
                return seat
        return ordered[0]
    seats_set = set(seats)
    if from_seat in order:
        idx = order.index(from_seat)
        for i in range(1, len(order)):
            candidate = order[(idx + i) % len(order)]
            if candidate in seats_set:
                return candidate
    for seat in order:
        if seat in seats_set:
            return seat
    return None
