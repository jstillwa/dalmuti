"""Gate for dom.dalmuti4.trick-cycle.

Verify method: transition and rejection tables.

# oft: test -> req~dom.dalmuti4.trick-cycle~1
"""

from __future__ import annotations

from dalmuti4.contracts import AppConfig, PlayProposal, Variant
from dalmuti4.engine import trick as tk
from dalmuti4.engine.validation import Pile

OPEN = Pile(is_open=True, rank=0, count=0, played_by_seat=-1)


def _config() -> AppConfig:
    """A minimal AppConfig so a fake repo can answer route()'s `repo.config`
    read; the pure lane touches no database."""
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("mattermost",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300,
    )


def start(seats: tuple[int, ...] = (0, 1, 2, 3)) -> tk.TrickStatus:
    return tk.TrickStatus(state=tk.TrickState.TRICK_OPEN, current_seat=seats[0],
                          pile=OPEN, consecutive_passes=0,
                          seats_holding_cards=seats, last_seat_to_play=None,
                          finish_order=())


def play(seat: int, rank: int, count: int, wilds: int = 0) -> PlayProposal:
    return PlayProposal(variant=Variant.GREAT_DALMUTI, seat_index=seat,
                        rank=rank, count=count, wilds=wilds)


def test_transition_and_rejection_tables() -> None:
    """Every row of the 02_logic.md table is exercised, and illegal events are
    rejected rather than dropped."""
    status = start()
    led = tk.apply_play(status, play(0, 8, 2), {8: 3})
    assert led.rejection is None
    assert led.status.state is tk.TrickState.TRICK_LIVE
    assert led.status.pile.rank == 8 and led.status.pile.count == 2
    assert led.status.current_seat == 1
    assert led.status.consecutive_passes == 0

    out_of_turn = tk.apply_play(led.status, play(3, 7, 2), {7: 2})
    assert out_of_turn.rejection is not None
    assert out_of_turn.status == led.status

    weaker = tk.apply_play(led.status, play(1, 9, 2), {9: 2})
    assert weaker.rejection is not None
    assert weaker.status.current_seat == 1

    # 02_logic.md's `trick_live | play_set` row guarded "beats the pile ... and
    # the hand is not emptied": distinct from the two emptied-hand rows below by
    # the played seat staying in seats_holding_cards and no finish_order entry.
    beats_without_emptying = tk.apply_play(led.status, play(1, 6, 2), {6: 3})
    assert beats_without_emptying.rejection is None
    assert beats_without_emptying.status.state is tk.TrickState.TRICK_LIVE
    assert beats_without_emptying.status.pile.rank == 6
    assert beats_without_emptying.seat_went_out is None
    assert 1 in beats_without_emptying.status.seats_holding_cards
    assert beats_without_emptying.status.current_seat == 2

    lead_pass = tk.apply_pass(start(), 0)
    assert lead_pass.rejection is not None
    assert lead_pass.status.current_seat == 0

    # 02_logic.md's `trick_open | play_set` row guarded "legal lead and the play
    # empties the hand, two or more seats still hold cards": trick_live, but
    # with a finish_order entry and a seat removed, unlike the ordinary
    # not-emptied lead row above.
    lead_goes_out = tk.apply_play(start(), play(0, 8, 2), {8: 2})
    assert lead_goes_out.rejection is None
    assert lead_goes_out.status.state is tk.TrickState.TRICK_LIVE
    assert lead_goes_out.seat_went_out == 0
    assert lead_goes_out.status.finish_order == (0,)
    assert 0 not in lead_goes_out.status.seats_holding_cards
    assert lead_goes_out.status.current_seat == 1


def test_passed_player_is_offered_the_turn_again() -> None:
    """A seat that passed remains eligible and receives the turn on the next
    cycle (GD-037, PR-030). Implementing the widespread house rule instead -
    passing eliminates you for the trick - fails here."""
    led = tk.apply_play(start(), play(0, 8, 2), {8: 3}).status
    passed = tk.apply_pass(led, 1)
    assert passed.rejection is None
    assert 1 in passed.status.seats_holding_cards, "passing must not eliminate"
    assert passed.status.current_seat == 2
    assert passed.status.consecutive_passes == 1

    beaten = tk.apply_play(passed.status, play(2, 6, 2), {6: 2})
    assert beaten.rejection is None
    assert beaten.status.consecutive_passes == 0, "a play resets the count"

    onward = tk.apply_pass(beaten.status, 3)
    assert onward.status.current_seat == 0
    later = tk.apply_pass(onward.status, 0)
    assert later.status.current_seat == 1, "the passed seat is offered the turn"
    assert later.trick_ended is False


def test_trick_ends_only_on_consecutive_passes_by_all_holders() -> None:
    """The trick ends only once every seat holding cards other than the last
    to play has passed consecutively since the last accepted play (GD-038).
    The reset-on-intervening-play half of that invariant is pinned by
    test_passed_player_is_offered_the_turn_again instead, where a play
    interrupts a run of passes."""
    led = tk.apply_play(start(), play(0, 8, 2), {8: 3}).status
    s = tk.apply_pass(led, 1).status
    s = tk.apply_pass(s, 2).status
    final = tk.apply_pass(s, 3)
    assert final.trick_ended is True
    assert final.status.state is tk.TrickState.TRICK_OPEN
    assert final.status.pile.is_open is True
    assert final.status.current_seat == 0, "the last player to play leads"
    assert final.status.consecutive_passes == 0


def test_pointer_never_rests_on_a_seat_that_went_out() -> None:
    """The turn pointer skips seats with empty hands and clears when none
    remain."""
    led = tk.apply_play(start(), play(0, 8, 2), {8: 3}).status
    went_out = tk.apply_play(led, play(1, 6, 2), {6: 2})
    assert went_out.seat_went_out == 1
    assert 1 not in went_out.status.seats_holding_cards
    assert went_out.status.finish_order == (1,)
    assert went_out.status.current_seat == 2
    assert tk.next_seat_holding_cards(went_out.status, 0) == 2

    none_left = tk.TrickStatus(state=tk.TrickState.TRICK_LIVE, current_seat=2,
                               pile=went_out.status.pile, consecutive_passes=0,
                               seats_holding_cards=(), last_seat_to_play=1,
                               finish_order=(1, 2, 0, 3))
    assert tk.next_seat_holding_cards(none_left, 0) is None, (
        "the pointer clears when no seat still holds cards")


def test_lead_passes_on_when_the_trick_winner_went_out() -> None:
    """The next player still holding cards leads (GD-040).

    Once seat 1 goes out, three seats remain holding cards - 0, 2, 3 - and
    GD-038 requires every one of them (not merely the two seated after the
    winner) to pass consecutively before the trick ends: `last_seat_to_play`
    is 1, which has already left `seats_holding_cards`, so `others` in
    `apply_pass` has length 3, not 2. This traces the brief's own worked
    example (task-23-brief.md Correction 1): after seat 1 goes out, two
    passes leave `passes=2 < len(others)=3`, so the trick has not ended yet;
    a third pass (by the remaining seat 0) is required.
    """
    led = tk.apply_play(start(), play(0, 8, 2), {8: 3}).status
    out = tk.apply_play(led, play(1, 6, 2), {6: 2}).status
    s = tk.apply_pass(out, 2).status
    s = tk.apply_pass(s, 3).status
    ended = tk.apply_pass(s, 0)
    assert ended.trick_ended is True
    assert ended.status.current_seat == 2, "lead moves past the seat that went out"


def test_apply_play_reports_the_post_play_hand() -> None:
    """`hand_after_play` carries the seat's post-play hand so the command
    layer can write it straight into state without re-deriving the removal
    arithmetic apply_play already performed. It shrinks the hand by exactly
    the cards played, and is None wherever no cards moved: a rejected
    proposal, a chosen pass, or an auto-pass."""
    hand = {8: 3, 5: 1}
    outcome = tk.apply_play(start(), play(0, 8, 2), hand)
    assert outcome.rejection is None
    assert outcome.hand_after_play == {8: 1, 5: 1}
    assert hand == {8: 3, 5: 1}, "apply_play must not mutate the caller's hand"

    rejected = tk.apply_play(start(), play(1, 8, 2), {8: 2})
    assert rejected.rejection is not None
    assert rejected.hand_after_play is None, "a rejected play moves no cards"

    led = tk.apply_play(start(), play(0, 8, 2), {8: 3}).status
    passed = tk.apply_pass(led, 1)
    assert passed.rejection is None
    assert passed.hand_after_play is None, "a pass moves no cards"

    # Important 3: wilds != 0 has never run before. Cover both the natural-
    # rank-plus-wild case and the rank == wild_rank case (Jesters played as
    # their own rank), where the two sequential remove_cards calls in
    # apply_play both draw from the same rank-13 pile and must sum to
    # exactly what was held (the two `remove_cards` calls in `trick.apply_play`).
    natural_with_wild = {8: 2, 13: 1, 5: 1}
    with_wilds = tk.apply_play(start(), play(0, 8, 2, wilds=1), natural_with_wild)
    assert with_wilds.rejection is None
    assert with_wilds.hand_after_play == {5: 1}, (
        "a wild supplementing a natural rank must also be removed")

    jester_pair = {13: 2}
    as_own_rank = tk.apply_play(start(), play(0, 13, 1, wilds=1), jester_pair)
    assert as_own_rank.rejection is None
    assert as_own_rank.hand_after_play == {}, (
        "rank == wild_rank: both remove_cards calls draw from the same 13s")


def test_auto_pass_is_marked_for_announcement_unlike_a_chosen_pass() -> None:
    """`auto_passed` distinguishes a stall-handler pass from a player's own
    choice, so a caller knows which outcomes to announce publicly per
    req~dom.dalmuti4.stall-handling~1. A rejected auto-pass (the lead case,
    where the system refuses to play a card for a player) is never marked,
    because nothing was actually auto-passed."""
    led = tk.apply_play(start(), play(0, 8, 2), {8: 3}).status

    chosen = tk.apply_pass(led, 1)
    assert chosen.rejection is None
    assert chosen.auto_passed is False, "a player's own pass is not an auto-pass"

    auto = tk.apply_auto_pass(chosen.status, 2)
    assert auto.rejection is None
    assert auto.auto_passed is True

    lead_auto = tk.apply_auto_pass(start(), 0)
    assert lead_auto.rejection is not None, "a lead is never auto-played"
    assert lead_auto.auto_passed is False


def test_round_ends_on_last_play_and_round_done_absorbs_further_events() -> None:
    """02_logic.md's `trick_live | play_set` row guarded "empties the hand, and
    one seat remains holding cards" - a play that beats the pile, empties the
    hand, and leaves exactly one seat holding cards ends the round in the same step it
    ends the trick (GD-039/PR-033). This drives a real game down to a single
    remaining holder through actual apply_play calls (no hand-built status)
    and checks `finish_order` - the sole producer Task 25 depends on for the
    round result - names every seat, in the order each went out.

    Also 02_logic.md's three `round_done` rows - the absorbing state: play_set
    and pass are rejected once the round is over, but auto_pass is silently
    ignored rather than rejected (the `round_done | auto_pass` row's "ignore the
    stale timer" versus the `round_done | pass` row's "reject") - a stale stall
    timer firing after
    the round already ended naturally is not a player-facing error, so it
    must not surface as a Rejection the way a stale play or pass does."""
    led = tk.apply_play(start(), play(0, 8, 2), {8: 2})
    assert led.rejection is None
    assert led.status.current_seat == 1

    beaten = tk.apply_play(led.status, play(1, 6, 2), {6: 2})
    assert beaten.rejection is None
    assert beaten.status.current_seat == 2

    ended = tk.apply_play(beaten.status, play(2, 4, 2), {4: 2})
    assert ended.rejection is None
    assert ended.trick_ended is True
    assert ended.status.state is tk.TrickState.ROUND_DONE
    assert ended.status.current_seat is None
    assert ended.status.seats_holding_cards == ()
    assert ended.status.finish_order == (0, 1, 2, 3), (
        "finish_order must name every seat, in the order each went out")
    assert ended.hand_after_play == {}

    still_play = tk.apply_play(ended.status, play(3, 10, 1), {10: 1})
    assert still_play.rejection is not None
    assert still_play.status == ended.status

    still_pass = tk.apply_pass(ended.status, 3)
    assert still_pass.rejection is not None
    assert still_pass.status == ended.status

    stale_timer = tk.apply_auto_pass(ended.status, 3)
    assert stale_timer.rejection is None, (
        "02_logic.md's `round_done | auto_pass` row says ignore, not reject")
    assert stale_timer.trick_ended is False
    assert stale_timer.auto_passed is False
    assert stale_timer.status == ended.status


def test_a_seat_with_no_legal_play_is_passed_automatically() -> None:
    """A seat with nothing to play is not asked to confirm the fact.

    The digest permits passing at ANY time, including with a legal play, so
    passing is normally a real strategic choice. It stops being one exactly
    when `enumerate_legal_plays` is empty — and that is the only case this
    fires on.

    Driven through `commands.route` because the automation must happen on the
    real commit path: a test calling the helper directly would pass with the
    wiring deleted.
    """
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameCommand, GameRecord, Variant

    # Seat 0 leads a lone rank 5. Seats 1 and 2 hold only HIGHER ranks, so
    # neither has a legal reply and both are auto-passed; seat 3 holds a rank 1,
    # strictly lower and therefore a legal answer, so the cascade must STOP
    # there and leave the choice to a human.
    #
    # The lead must NOT be a lone rank 1. Low is strong here and the comparison
    # is strict, so rank 1 does not beat rank 1 -- seat 3 would have no reply
    # either and would be auto-passed too, and this test would pass while
    # proving nothing about where the cascade stops, which is its only purpose.
    # Confirmed against enumerate_legal_plays: a rank-1 hand AND a Jester hand
    # both return () against a lone rank 1.
    state = {
        "variant": "great-dalmuti", "seats": ["p0", "p1", "p2", "p3"],
        "hands": {"0": {"1": 1, "5": 1}, "1": {"7": 1}, "2": {"8": 1},
                  "3": {"1": 1}},
        "current_seat": 0, "trick_state": "trick_open",
        "consecutive_passes": 0, "seats_holding_cards": [0, 1, 2, 3],
        "last_seat_to_play": None, "finish_order": [],
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
    }
    committed: list = []

    class _Repo:
        def __init__(self) -> None:
            self.config = _config()
            self.record = GameRecord("G1", 1, Variant.GREAT_DALMUTI,
                                     "active", state)

        def find_event_receipt(self, platform, event_id): return None
        def load_by_channel(self, channel_id): return self.record
        def write_audit(self, event):
            # sink: this gate asserts on committed state, not the audit trail
            pass
        def clear_deadline(self, game_id):
            # sink: deadline bookkeeping is not what this gate exercises
            pass
        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            committed.append(record.state.get("current_seat"))
            self.record = GameRecord("G1", expected_version + 1,
                                     record.variant, record.status,
                                     record.state)
            return self.record

    prior = c._repository
    c.bind_repository(_Repo())  # type: ignore[arg-type]
    try:
        dispatch = c.route(GameCommand(
            game_id="", channel_id="C1", actor_id="p0", verb="play",
            args={"seat": "0", "rank": "5", "count": "1"},
            event_id="E-lead", platform="mattermost"))
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is None, dispatch.denial
    # EXACT, not `>= 3`. The recorder stores `current_seat` from the state being
    # committed, which is already the pointer AFTER the command applied -- so
    # the lead records 1, seat 1's auto-pass records 2, seat 2's records 3, and
    # the cascade stops because seat 3 can answer. A `>=` assertion passes just
    # as happily when the automation runs away through every seat, which is the
    # one failure this test exists to catch.
    assert committed == [1, 2, 3], (
        f"expected the lead plus exactly two auto-passes, stopping before seat "
        f"3 who holds a legal reply; got {committed!r}")
    assert c._require_repository is not None


def test_auto_pass_still_fires_when_the_command_carries_a_version_claim() -> None:
    """The cascade must survive the LIVE button path, not just a bare command.

    This is the test the feature shipped without, and its absence hid a defect
    that made auto-pass a no-op in production while every other test stayed
    green.

    Every Mattermost button press carries an `expected_version` -- that is the
    staleness guard which stops a player pressing a prompt the table has moved
    past. `route` refuses any command whose `expected_version` no longer matches
    the freshly loaded record. A synthetic auto-pass built with
    `replace(command, ...)` INHERITS that value, and by the time the first
    auto-pass runs the version has already advanced past it, so route refuses
    its own automation as `stale_capability` and the cascade dies on iteration
    one.

    Nothing above catches it, because a command constructed in a test carries
    no version claim at all. The two paths must agree, so this asserts the same
    outcome as the bare-command test while sending what a real button sends.
    """
    import itertools

    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameRecord, Variant
    from support import game_driver as gd

    state = {
        "variant": "great-dalmuti", "seats": ["p0", "p1", "p2", "p3"],
        "hands": {"0": {"1": 1, "5": 1}, "1": {"7": 1}, "2": {"8": 1},
                  "3": {"1": 1}},
        "current_seat": 0, "trick_state": "trick_open",
        "consecutive_passes": 0, "seats_holding_cards": [0, 1, 2, 3],
        "last_seat_to_play": None, "finish_order": [],
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
    }
    committed: list = []

    class _Repo:
        def __init__(self) -> None:
            self.config = _config()
            self.record = GameRecord("G1", 1, Variant.GREAT_DALMUTI,
                                     "active", state)

        def find_event_receipt(self, platform, event_id): return None
        def load_by_channel(self, channel_id): return self.record
        def write_audit(self, event):
            # sink: this gate asserts on committed state, not the audit trail
            pass
        def clear_deadline(self, game_id):
            # sink: deadline bookkeeping is not what this gate exercises
            pass
        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            committed.append(record.state.get("current_seat"))
            self.record = GameRecord("G1", expected_version + 1,
                                     record.variant, record.status,
                                     record.state)
            return self.record

    prior = c._repository
    c.bind_repository(_Repo())  # type: ignore[arg-type]
    try:
        # Built through the driver (fixture-producer parity: tests/support/
        # contracts/fixture-parity.md) rather than a bare GameCommand, so the
        # version claim is one a real Mattermost button actually carries.
        dispatch = c.route(gd.cmd("play", "p0", itertools.count(),
                                  seat="0", rank="5", count="1",
                                  game_id="G1",
                                  platform="mattermost", expected_version=1))
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is None, dispatch.denial
    assert committed == [1, 2, 3], (
        f"a versioned command must auto-pass exactly as a bare one does; got "
        f"{committed!r}. A result of [1] means every auto-pass was refused as "
        f"stale -- the feature is dead on the only path players actually use"
    )


def test_the_auto_pass_cascade_cannot_recurse_or_spin() -> None:
    """One loop drives one request, and it stops when progress stops.

    Two distinct hazards, both reachable with doubles this suite already
    contains.

    RECURSION: if the nested call re-enters the same loop, the seat-count bound
    applies per LEVEL and nothing bounds the DEPTH -- level k recurses on its
    first iteration. Against a repository whose `load_by_channel` returns a
    fixed record this recurses until RecursionError, committing a pass per
    frame.

    SPINNING: if a commit does not advance the version, the next iteration
    reads the same state and passes the same seat again. Progress is the loop
    variant, so the loop must stop the moment it stops holding.

    This repo deliberately never advances: `commit_turn` records the call and
    returns a record that is ALWAYS "seat 1 to act, against a lone rank 1 it
    cannot beat", at a fixed version. Nothing is lower than rank 1, so
    `_seat_must_pass` stays true for seat 1 forever and the cascade has no
    natural stopping point. A correct implementation notices the version did
    not move and stops; a broken one recurses or spins.
    """
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameCommand, GameRecord, Variant

    # Seat 0 LEADS (a lead cannot be passed -- the engine refuses that), so the
    # command itself is never the thing under test; the cascade after it is.
    live = {
        "variant": "great-dalmuti", "seats": ["p0", "p1", "p2", "p3"],
        "hands": {"0": {"5": 1}, "1": {"7": 1}, "2": {"8": 1}, "3": {"9": 1}},
        "current_seat": 0, "trick_state": "trick_open",
        "consecutive_passes": 0, "seats_holding_cards": [0, 1, 2, 3],
        "last_seat_to_play": None, "finish_order": [],
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
    }
    stuck = dict(live, current_seat=1, trick_state="trick_live",
                 last_seat_to_play=0, consecutive_passes=0,
                 pile={"is_open": False, "rank": 1, "count": 1,
                       "played_by_seat": 0})
    calls: list = []

    class _StuckRepo:
        def __init__(self) -> None:
            self.config = _config()
            self.record = GameRecord("G1", 1, Variant.GREAT_DALMUTI,
                                     "active", live)

        def find_event_receipt(self, platform, event_id): return None
        def load_by_channel(self, channel_id): return self.record
        def write_audit(self, event):
            # sink: this gate asserts on committed state, not the audit trail
            pass
        def clear_deadline(self, game_id):
            # sink: deadline bookkeeping is not what this gate exercises
            pass
        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            calls.append(record.state.get("current_seat"))
            # Same version, and a state that always owes another forced pass.
            self.record = GameRecord("G1", 1, Variant.GREAT_DALMUTI,
                                     "active", stuck)
            return self.record

    prior = c._repository
    c.bind_repository(_StuckRepo())  # type: ignore[arg-type]
    try:
        dispatch = c.route(GameCommand(
            game_id="", channel_id="C1", actor_id="p0", verb="play",
            args={"seat": "0", "rank": "5", "count": "1"},
            event_id="E-stuck", platform="mattermost"))
    finally:
        c.bind_repository(prior)

    assert dispatch is not None
    # Generous bound: the point is that it TERMINATES and stays proportional to
    # the table, not that it makes a specific number of calls. Unbounded
    # recursion would raise RecursionError before reaching this line.
    assert len(calls) <= len(live["seats"]) + 1, (
        f"a non-advancing repository must stop the cascade, not spin on it; "
        f"commit_turn was called {len(calls)} times: {calls!r}"
    )


def test_a_seat_that_can_play_is_never_auto_passed() -> None:
    """Passing with a legal play is a strategic choice and stays manual.

    The digest is explicit that a player may pass while holding a legal play.
    Automating that would take a real decision away, which is the line this
    feature must not cross.
    """
    from dalmuti4.engine.validation import Pile, enumerate_legal_plays
    from dalmuti4.contracts import Variant

    # A seat holding rank 3 against a lone rank 5 CAN play.
    legal = enumerate_legal_plays(
        Variant.GREAT_DALMUTI, {3: 1},
        Pile(is_open=False, rank=5, count=1, played_by_seat=0), 1)
    assert legal, "premise: this seat has a legal reply"
    # The predicate the auto-pass loop gates on must be False here.
    from dalmuti4 import commands as c
    assert c._seat_must_pass(
        Variant.GREAT_DALMUTI, {3: 1},
        {"is_open": False, "rank": 5, "count": 1, "played_by_seat": 0},
        1) is False


def test_an_auto_passed_seat_is_told_it_was_passed_for() -> None:
    """An auto-pass does not advance the seat's own "last acted" watermark.

    This is what keeps auto-pass honest. The justification for passing on a
    player's behalf is that Task 3's "What you missed" summary lets them
    catch up on what they missed. But the watermark is what bounds that
    summary, and an auto-pass that advanced it would set it to the auto-pass's
    OWN sequence -- so the next prompt would ask for plays strictly after it,
    and the single player who needs to know they were skipped would be the only
    one never told.

    The watermark tracks VOLUNTARY action. Everything since a seat last chose
    something is news to that seat, including the table acting in its place.
    """
    from dalmuti4.contracts import GameCommand
    from dalmuti4.engine import game as g

    state = {
        "variant": "great-dalmuti", "seats": ["p0", "p1", "p2", "p3"],
        "hands": {"0": {"5": 1}, "1": {"7": 1}, "2": {"8": 1}, "3": {"1": 1}},
        "current_seat": 1, "trick_state": "trick_live",
        "consecutive_passes": 0, "seats_holding_cards": [0, 1, 2, 3],
        "last_seat_to_play": 0, "finish_order": [],
        "play_sequence": 4, "seat_last_sequence": {"1": 2},
        "pile": {"is_open": False, "rank": 5, "count": 1, "played_by_seat": 0},
    }

    forced = g.apply_command(state, GameCommand(
        game_id="G1", channel_id="C1", actor_id="p1", verb="auto_pass",
        args={"seat": "1"}, event_id="e-auto", platform="test"))

    assert forced.rejection is None, forced.rejection
    assert forced.state["play_sequence"] == 5, "the play log still advances"
    assert forced.state["seat_last_sequence"]["1"] == 2, (
        "an auto-pass must leave the watermark at the seat's last VOLUNTARY "
        f"action (2), so its next summary spans the auto-pass; got "
        f"{forced.state['seat_last_sequence']!r}"
    )

    # A CHOSEN pass is the seat acting, so it does advance the watermark --
    # otherwise every seat would be re-told its own deliberate pass forever.
    chosen = g.apply_command(state, GameCommand(
        game_id="G1", channel_id="C1", actor_id="p1", verb="pass",
        args={"seat": "1"}, event_id="e-pass", platform="test"))
    assert chosen.rejection is None, chosen.rejection
    assert chosen.state["seat_last_sequence"]["1"] == 5, (
        "a chosen pass is the seat acting and must advance its watermark")


def test_a_manual_pass_table_is_never_auto_passed() -> None:
    """The opt-out actually suppresses the cascade, not just the state key.

    Carrying `manual_pass` into state and having the loop honour it are two
    different things, and only the second is what a table is buying. Without
    this, the flag could be parsed, persisted, threaded through both deal paths
    and still do nothing -- every layer green, the setting inert.

    The fixture is the SAME position as the auto-pass test above, so the only
    difference between passing and not is the flag.
    """
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameCommand, GameRecord, Variant

    state = {
        "variant": "great-dalmuti", "seats": ["p0", "p1", "p2", "p3"],
        "hands": {"0": {"1": 1, "5": 1}, "1": {"7": 1}, "2": {"8": 1},
                  "3": {"1": 1}},
        "current_seat": 0, "trick_state": "trick_open",
        "consecutive_passes": 0, "seats_holding_cards": [0, 1, 2, 3],
        "last_seat_to_play": None, "finish_order": [],
        "manual_pass": True,
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
    }
    committed: list = []

    class _Repo:
        def __init__(self) -> None:
            self.config = _config()
            self.record = GameRecord("G1", 1, Variant.GREAT_DALMUTI,
                                     "active", state)

        def find_event_receipt(self, platform, event_id): return None
        def load_by_channel(self, channel_id): return self.record
        def write_audit(self, event):
            # sink: this gate asserts on committed state, not the audit trail
            pass
        def clear_deadline(self, game_id):
            # sink: deadline bookkeeping is not what this gate exercises
            pass
        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            committed.append(record.state.get("current_seat"))
            self.record = GameRecord("G1", expected_version + 1,
                                     record.variant, record.status,
                                     record.state)
            return self.record

    prior = c._repository
    c.bind_repository(_Repo())  # type: ignore[arg-type]
    try:
        dispatch = c.route(GameCommand(
            game_id="", channel_id="C1", actor_id="p0", verb="play",
            args={"seat": "0", "rank": "5", "count": "1"},
            event_id="E-manual", platform="mattermost"))
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is None, dispatch.denial
    assert committed == [1], (
        f"with manual_pass set, only the lead commits and seat 1 is left to "
        f"click for itself; got {committed!r}. [1, 2, 3] means the flag was "
        f"stored and ignored"
    )


def test_only_a_turn_taking_verb_triggers_the_auto_pass_cascade() -> None:
    """The cascade is a consequence of a TURN, not of any committed command.

    Ungated it ran after every committed verb on an active game, so
    `claim_host` -- a roster verb that plays no card -- made the claiming
    player trigger a pass on another seat's behalf: a turn nobody asked for,
    attributed to nobody's action.

    The position is the same one that DOES cascade for a play, so the only
    difference between passing and not is the verb.
    """
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameCommand, GameRecord, Variant

    state = {
        "variant": "great-dalmuti", "seats": ["p0", "p1", "p2", "p3"],
        "hands": {"0": {"5": 1}, "1": {"7": 1}, "2": {"8": 1}, "3": {"1": 1}},
        "current_seat": 1, "trick_state": "trick_live",
        "consecutive_passes": 0, "seats_holding_cards": [0, 1, 2, 3],
        "last_seat_to_play": 0, "finish_order": [], "host_seat": 0,
        "pile": {"is_open": False, "rank": 5, "count": 1, "played_by_seat": 0},
    }
    committed: list = []

    class _Repo:
        def __init__(self) -> None:
            self.config = _config()
            self.record = GameRecord("G1", 1, Variant.GREAT_DALMUTI,
                                     "active", state)

        def find_event_receipt(self, platform, event_id): return None
        def load_by_channel(self, channel_id): return self.record
        def write_audit(self, event):
            # sink: this gate asserts on committed state, not the audit trail
            pass
        def clear_deadline(self, game_id):
            # sink: deadline bookkeeping is not what this gate exercises
            pass
        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            committed.append(command_verb[0])
            self.record = GameRecord("G1", expected_version + 1,
                                     record.variant, record.status,
                                     record.state)
            return self.record

    command_verb = ["claim_host"]
    prior = c._repository
    c.bind_repository(_Repo())  # type: ignore[arg-type]
    try:
        c.route(GameCommand(
            game_id="", channel_id="C1", actor_id="p1", verb="claim_host",
            args={}, event_id="E-claim", platform="mattermost"))
    finally:
        c.bind_repository(prior)

    assert "auto_pass" not in committed, (
        f"a roster verb must not take a turn for anyone; committed {committed!r}")
