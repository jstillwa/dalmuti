"""Gate for dom.dalmuti4.stall-handling.

Verify method: saga with auto-action limits.

# oft: test -> req~dom.dalmuti4.stall-handling~1
"""

from __future__ import annotations

import json
import os

import pytest

from dalmuti4.contracts import (
    AppConfig, Deadline, GameCommand, GameRecord, Surface, Variant,
)
from dalmuti4 import commands as c
from dalmuti4 import pacing
from dalmuti4.engine import game as engine_game


def _config(**overrides: object) -> AppConfig:
    base: dict[str, object] = dict(
        database_url="postgresql://localhost/dalmuti4_test",
        port=8123,
        enabled_platforms=("slack",),
        reminder_interval_hours=24,
        stall_threshold_hours=48,
        lobby_expiry_days=7,
        scheduler_tick_seconds=300,
    )
    base.update(overrides)
    return AppConfig(**base)  # type: ignore[arg-type]


def _deadline(stall_due_at: str, awaiting_seat: int | None = 1,
             game_version: int = 4) -> Deadline:
    return Deadline(
        game_id="G1", game_version=game_version, awaiting_seat=awaiting_seat,
        reminder_due_at="2026-07-22T00:00:00Z", stall_due_at=stall_due_at,
        reminders_sent=1,
    )


def _trick_live_record(current_seat: int = 1) -> GameRecord:
    """Seat 1 holds the turn mid-trick while seat 0's play stands as the pile
    - seat 1 is not leading, so passing on its behalf is safe.

    Seats 2 and 3 hold ranks LOWER than the standing pile (a genuine legal
    reply), so a route() call that commits seat 1's stall-triggered auto-pass
    does not have the post-commit auto-pass loop (Task 5) cascade through
    them too — these tests are about the STALL handler's own behaviour on
    seat 1, not Task 5's no-legal-play automation.
    """
    return GameRecord(
        game_id="G1", version=4, variant=Variant.GREAT_DALMUTI, status="active",
        state={
            "variant": "great-dalmuti",
            "seats": ["p0", "p1", "p2", "p3"],
            "current_seat": current_seat,
            "trick_state": "trick_live",
            "consecutive_passes": 0,
            "seats_holding_cards": [0, 1, 2, 3],
            "last_seat_to_play": 0,
            "finish_order": [],
            "pile": {"is_open": False, "rank": 5, "count": 1, "played_by_seat": 0},
            "hands": {"0": {"5": 3}, "1": {"6": 1}, "2": {"2": 1}, "3": {"3": 1}},
        },
    )


def _trick_open_record(current_seat: int = 1) -> GameRecord:
    """Seat 1 holds the lead - it cannot be auto-played for."""
    return GameRecord(
        game_id="G1", version=4, variant=Variant.GREAT_DALMUTI, status="active",
        state={
            "variant": "great-dalmuti",
            "seats": ["p0", "p1", "p2", "p3"],
            "current_seat": current_seat,
            "trick_state": "trick_open",
            "consecutive_passes": 0,
            "seats_holding_cards": [0, 1, 2, 3],
            "last_seat_to_play": None,
            "finish_order": [],
            "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
            "hands": {"0": {"5": 1}, "1": {"6": 1}, "2": {"7": 1}, "3": {"8": 1}},
        },
    )


def test_auto_pass_only_fires_past_the_threshold() -> None:
    """No auto-action is taken before the stall threshold elapses.
    """
    record = _trick_live_record(current_seat=1)
    deadline = _deadline(stall_due_at="2026-07-24T00:00:00Z")

    before = pacing.classify_due_action(
        record, deadline, "2026-07-23T23:59:59Z")
    assert before is pacing.AutoAction.NONE

    at_threshold = pacing.classify_due_action(
        record, deadline, "2026-07-24T00:00:00Z")
    assert at_threshold is pacing.AutoAction.AUTO_PASS

    manual_state = dict(record.state)
    manual_state["manual_pass"] = True
    manual_record = GameRecord(
        record.game_id, record.version, record.variant, record.status,
        manual_state)
    manual_at_threshold = pacing.classify_due_action(
        manual_record, deadline, "2026-07-24T00:00:00Z")
    assert manual_at_threshold is pacing.AutoAction.NONE, (
        "manual-pass keeps even a stalled mid-trick pass human-owned")


def test_no_auto_action_ever_plays_a_card() -> None:
    """The classifier never returns a discretionary card play; a stalled
    lead escalates to the host instead.
    """
    record = _trick_open_record(current_seat=1)
    deadline = _deadline(stall_due_at="2026-07-24T00:00:00Z")

    action = pacing.classify_due_action(
        record, deadline, "2026-07-25T00:00:00Z")
    assert action is pacing.AutoAction.ESCALATE_TO_HOST

    # No member of AutoAction names a discretionary card play at all - the
    # type itself makes "auto-played card" unrepresentable. EXPIRE_LOBBY is
    # the lobby's own documented lifecycle transition, not an act taken on a
    # player's behalf, so it belongs in this set without bending the claim
    # (Task 6, req~dom.dalmuti4.lobby~1).
    assert {a.value for a in pacing.AutoAction} == {
        "auto_pass", "decline_revolution", "taxation_default",
        "escalate_to_host", "expire_lobby", "none"}

    # The same property one step further out: DECLINE_REVOLUTION exists but no
    # DECLARE_REVOLUTION does. GD-023's revolution is optional, so the stall
    # handler may resolve an unanswered window by declining (the rule's own
    # default) and can no more auto-declare than it can auto-play - and the type
    # is what makes the second one unrepresentable rather than merely unwritten.
    # The dispatch-level pin that the tick actually declines rather than
    # declares is tests/test_dispatch_revolution.py.
    assert not [a for a in pacing.AutoAction if "declare" in a.value]

    # ESCALATE_TO_HOST has no command-path realization: building a command
    # for it would have nothing legitimate to apply.
    with pytest.raises(ValueError):
        pacing.auto_action_command(record, deadline, action)

    # Nor does TAXATION_DEFAULT: `classify_due_action` DOES return it — a
    # `taxation-choice` game commits an open window a deadline can fire
    # against (D-023, amending D-016(c)) — but the scheduler applies it by
    # direct commit (`_apply_taxation_default`), never through this builder,
    # because no human-clickable verb means "settle for everyone".
    with pytest.raises(ValueError):
        pacing.auto_action_command(record, deadline,
                                   pacing.AutoAction.TAXATION_DEFAULT)


def test_every_auto_action_is_announced() -> None:
    """Each applied auto-action posts publicly that the system acted and
    why.
    """
    record = _trick_live_record(current_seat=1)
    deadline = _deadline(stall_due_at="2026-07-24T00:00:00Z")
    now = "2026-07-24T00:00:01Z"

    action = pacing.classify_due_action(record, deadline, now)
    assert action is pacing.AutoAction.AUTO_PASS

    command = pacing.auto_action_command(record, deadline, action)
    assert isinstance(command, GameCommand)
    assert command.verb == "auto_pass"
    assert command.args["seat"] == "1"
    assert command.expected_version == deadline.game_version, (
        "the auto-action must claim the version its stall was measured "
        "against, so one racing a human commit is refused as stale instead "
        "of consuming the seat's fresh turn")

    # A re-scan at the same (game_id, game_version) produces the same
    # synthetic event id (D-010's idempotency-key pattern), so a re-delivered
    # auto-action is a no-op rather than double-applied.
    again = pacing.auto_action_command(record, deadline, action)
    assert again.event_id == command.event_id

    # The command takes exactly the path a human "pass" would - the same
    # engine entry point, the same validation - and the engine announces it
    # publicly.
    result = engine_game.apply_command(record.state, command)
    assert result.rejection is None
    assert any("auto-passed" in a for a in result.announcements), result.announcements

    # The FAMILY-completeness half of this test's name: every non-NONE member
    # has a public announcement path. AUTO_PASS is proven above (the engine's
    # own marker); each emitter below is pinned by its own test —
    # `test_taxation_default_paces_and_tells_the_table` (this file), the
    # escalation and expiry announcement tests, and
    # test_dispatch_revolution's decline announcement. A NEW AutoAction
    # member fails here until it names its announcement.
    announcers = {
        pacing.AutoAction.DECLINE_REVOLUTION:
            pacing.notify_revolution_declined_by_default,
        pacing.AutoAction.ESCALATE_TO_HOST: pacing.notify_host_escalated,
        pacing.AutoAction.EXPIRE_LOBBY: pacing.notify_lobby_expired,
        pacing.AutoAction.TAXATION_DEFAULT: pacing.notify_taxation_defaulted,
    }
    unannounced = [member.name for member in pacing.AutoAction
                   if member not in (pacing.AutoAction.NONE,
                                     pacing.AutoAction.AUTO_PASS)
                   and member not in announcers]
    assert not unannounced, (
        f"{unannounced} name auto-actions with no public announcement "
        f"emitter; req~dom.dalmuti4.stall-handling~1 requires each one "
        f"announced")
    for emitter in announcers.values():
        assert callable(emitter)


def test_the_stall_handler_never_plays_a_card_for_a_player() -> None:
    """`04_acceptance.md`'s "a stalled player is passed for, never played for
    (failure)" scenario. The linked test asserted the announcement but not
    the negative half, which is the half `AutoAction`'s docstring calls the
    reason there is no AUTO_PLAY member."""
    assert not hasattr(pacing.AutoAction, "AUTO_PLAY")
    assert not hasattr(pacing.AutoAction, "DECLARE_REVOLUTION")

    for member in pacing.AutoAction:
        assert "play" not in member.value or member.value == "auto_pass", (
            f"AutoAction.{member.name} names a card-playing action; the stall "
            f"handler must never choose cards for a player")


# --- scheduler-loop case: a stalled lead escalates to the host --------------


def _due_auto_pass_work(postgres: object) -> pacing.DueWork:
    """Insert a live-trick game whose non-lead seat has stalled and bind the
    module-wide repository, so `commands.route` (invoked inside
    `Scheduler._apply_auto_action`)
    resolves it exactly as a live tick would. Mirrors the setup
    `test_scheduler_escalates_a_stalled_lead_to_the_host` uses for its own
    direct-commit path, but for the AUTO_PASS branch instead of escalation."""
    c.bind_repository(postgres)  # type: ignore[arg-type]
    record = _trick_live_record(current_seat=1)
    with postgres.connection() as conn:  # type: ignore[attr-defined]
        conn.execute(
            "INSERT INTO installations (installation_id, platform, workspace_id, "
            "bot_token_ref) VALUES ('I1', 'slack', 'W1', 'ref')"
        )
        conn.execute(
            "INSERT INTO games (game_id, installation_id, channel_id, variant, "
            "status, version, state) VALUES "
            "('G1', 'I1', 'C1', 'great-dalmuti', 'active', 4, %s)",
            (json.dumps(record.state),),
        )
    deadline = _deadline(stall_due_at="2026-01-01T00:00:00Z")
    return pacing.DueWork(record=record, deadline=deadline,
                          action=pacing.AutoAction.AUTO_PASS, send_reminder=False)


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives the real Scheduler dispatch against PostgreSQL (D-002)",
)
def test_auto_pass_announces_to_the_table(postgres) -> None:
    """The feat.pacing failure scenario — 04_acceptance.md's "a stalled player
    is passed for, never played for (failure)" — requires the table be TOLD when
    a stalled seat is passed for.

    Asserts the ANNOUNCEMENT's own text names the seat and the auto-pass. A
    Surface.BOARD assertion cannot prove this: commands.route appends a board
    view to EVERY committed turn, so it renders character-for-character
    identically whether or not anything was announced — the same reasoning
    `pacing.notify_host_escalated` documents in its own docstring."""
    delivered: list[tuple[tuple, str]] = []

    sched = pacing.Scheduler(_config(), repo=postgres,
                             view_sink=lambda views, channel: delivered.append(
                                 (views, channel)))
    work = _due_auto_pass_work(postgres)      # helper in this file
    stalled_seat = work.deadline.awaiting_seat
    before = postgres.load_game("G1").state  # type: ignore[attr-defined]
    sched._dispatch(work, postgres, "2026-01-01T12:00:00Z")
    after = postgres.load_game("G1").state  # type: ignore[attr-defined]

    assert delivered, "an auto-pass must produce views for the channel"
    views, channel = delivered[0]
    assert channel == "C1", "the views must be sunk to the game's own channel"

    announcements = [v for v in views if v.surface is Surface.ANNOUNCEMENT]
    assert announcements, (
        "an auto-pass must emit a Surface.ANNOUNCEMENT; a bare board refresh "
        "tells the channel nothing happened")
    text = (announcements[0].text or "").lower()
    assert "auto" in text or "passed" in text, (
        f"the announcement must say a pass was made on the seat's behalf: {text!r}")
    assert "p1" in text, (
        f"the announcement must name the stalled seat: {text!r}")

    # The negative half of "passed for, never played for" — the more
    # important half, since AutoAction's whole rationale is that the system
    # will not choose cards for a player. An announcement alone cannot prove
    # this: it would say the same thing whether or not a card was actually
    # played.
    assert after["hands"][str(stalled_seat)] == before["hands"][str(stalled_seat)], (
        "the stall handler played a card from the stalled seat's hand")
    assert after["pile"] == before["pile"], (
        "the stall handler changed the pile, so a card was played")


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives the real Scheduler dispatch against PostgreSQL (D-002)",
)
def test_scheduler_escalates_a_stalled_lead_to_the_host(postgres: object) -> None:
    """A stalled seat that holds the LEAD cannot be auto-played, so the tick
    unsets host_seat (host controls become claimable) and clears the deadline so
    the game is not re-escalated every tick — a human resolves the lead."""
    c.bind_repository(postgres)  # type: ignore[arg-type]
    state = {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1", "p2", "p3"],
        "current_seat": 1, "trick_state": "trick_open", "consecutive_passes": 0,
        "seats_holding_cards": [0, 1, 2, 3], "last_seat_to_play": None,
        "finish_order": [], "host_seat": 0, "lobby_state": "started",
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
        "hands": {"0": {"5": 1}, "1": {"6": 1}, "2": {"7": 1}, "3": {"8": 1}},
    }
    with postgres.connection() as conn:  # type: ignore[attr-defined]
        conn.execute(
            "INSERT INTO installations (installation_id, platform, workspace_id, "
            "bot_token_ref) VALUES ('I1', 'slack', 'W1', 'ref')"
        )
        conn.execute(
            "INSERT INTO games (game_id, installation_id, channel_id, variant, "
            "status, version, state) VALUES "
            "('G1', 'I1', 'C1', 'great-dalmuti', 'active', 1, %s)",
            (json.dumps(state),),
        )
        conn.execute(
            "INSERT INTO deadlines (game_id, game_version, awaiting_seat, "
            "reminder_due_at, stall_due_at, reminders_sent) VALUES "
            "('G1', 1, 1, '2026-07-01T00:00:00Z', '2026-07-01T00:00:00Z', 1)"
        )
    delivered: list[tuple[tuple, str]] = []
    sched = pacing.Scheduler(postgres.config, postgres,  # type: ignore[attr-defined]
                             view_sink=lambda views, channel: delivered.append(
                                 (views, channel)))

    work = sched.tick_once("2026-07-21T00:00:00Z")

    assert len(work) == 1
    assert work[0].action is pacing.AutoAction.ESCALATE_TO_HOST
    escalated = postgres.load_game("G1")  # type: ignore[attr-defined]
    assert escalated.state["host_seat"] is None, "host controls are now claimable"
    assert escalated.state["current_seat"] == 1, "the lead seat is unchanged"
    assert escalated.version == 2, "the host-unset committed once"
    assert postgres.load_deadline("G1") is None, (  # type: ignore[attr-defined]
        "the deadline is cleared so the game is not re-escalated each tick"
    )
    # The escalation must actually be SUNK, and stamped with the COMMITTED
    # version (N+1) -- not the pre-commit version the scheduler read the game
    # at, which is the only place the Finding-1 committed-record fix (passing
    # `committed`, not `record`, to `_announce_escalation`) is observable.
    assert len(delivered) == 1, "exactly one escalation delivery must be sunk"
    views, channel = delivered[0]
    assert channel == "C1", "the announcement must be sunk to the game's own channel"
    # The escalate's fold rides the same commit (commit_turn_with_stats), so
    # a first host_losses crossing the absentee_landlord bar (1) claims the
    # badge in-transaction and the earner is told in this same delivery —
    # the escalate is the one path that badge can fire on, by design.
    assert len(views) == 3
    assert views[0].surface is Surface.ANNOUNCEMENT
    assert views[0].game_version == work[0].record.version + 1, (
        "the announced game_version must match the COMMITTED version, not "
        "the stale pre-commit version this tick read the game at"
    )
    # The stalled lead still holds the turn after the escalation commit, so
    # the same delivery re-issues their prompt at the committed version: it
    # re-records their prompt row against the table the commit just moved
    # (otherwise a later typed answer finds the row one version stale and
    # skips retiring the spent prompt) and hands the stranded player fresh
    # controls — the help escalation exists to give.
    prompt = views[1]
    assert prompt.surface is Surface.TURN_PROMPT
    assert prompt.audience_id == "p1", "the re-prompt goes to the stalled lead"
    unlock = views[2]
    assert unlock.audience_id == "p0", (
        "the unlock notice goes to the host who just lost the controls")
    assert "Absentee Landlord" in (unlock.text or ""), (
        f"the claimed badge's notice names it; got {unlock.text!r}")
    assert prompt.game_version == work[0].record.version + 1, (
        "the re-prompt must carry the COMMITTED version so delivery records "
        "the row at it"
    )


def test_an_unanswered_taxation_window_defaults_rather_than_stalling() -> None:
    """A paused exchange cannot block the table indefinitely.

    The window is a new way for one absent player to stop everyone, and the
    revolution window already has this protection. `AutoAction.TAXATION_DEFAULT`
    existed from the day the enum was written and its own docstring recorded it
    as unreachable, precisely because taxation ran headless. Opening a window is
    what makes it reachable, so it is wired in the same change.

    Classified ABOVE the null-seat guard on purpose: several seats owe a return
    and no single one is "the" awaited seat, so `awaiting_seat` may legitimately
    be None while the round is paused. Below that guard this branch would be
    unreachable for exactly the state it exists to rescue.
    """
    from random import Random

    from dalmuti4 import pacing
    from dalmuti4.contracts import GameRecord, Variant
    from dalmuti4.engine import game as eg

    started = {"variant": "great-dalmuti", "seats": ["u0", "u1", "u2", "u3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": None,
               "taxation_choice": True}
    one = eg.deal_new_game(started, Random(7))
    completed = dict(one, finish_order=[2, 0, 3, 1], current_seat=None)
    paused = eg.advance_to_next_round(completed, Random(11))
    assert eg.taxation_window_is_open(paused), "premise: the round is paused"

    record = GameRecord("G1", 3, Variant.GREAT_DALMUTI, "active", paused)

    # awaiting_seat is None on purpose -- that is the real shape of a paused
    # exchange, and the branch must fire anyway.
    deadline = Deadline(
        game_id="G1", game_version=3, awaiting_seat=None,
        reminder_due_at="2026-08-01T00:00:00Z",
        stall_due_at="2026-08-01T00:00:00Z", reminders_sent=1)

    action = pacing.classify_due_action(record, deadline,
                                        now="2026-08-05T00:00:00Z")
    assert action is pacing.AutoAction.TAXATION_DEFAULT, (
        f"an unanswered taxation window past the threshold must default; "
        f"got {action}")

    # Before the threshold nothing fires -- the players still have their turn.
    early = pacing.classify_due_action(
        record,
        Deadline(game_id="G1", game_version=3, awaiting_seat=None,
                        reminder_due_at="2026-09-01T00:00:00Z",
                        stall_due_at="2026-09-01T00:00:00Z", reminders_sent=0),
        now="2026-08-05T00:00:00Z")
    assert early is pacing.AutoAction.NONE, (
        "the window must not be defaulted before its threshold")


def test_the_taxation_default_settles_the_round_and_opens_play() -> None:
    """Applying the default must actually unpause the round.

    Classifying without applying would leave the table exactly as stuck while
    reporting that it had been rescued -- the failure mode of the enum member
    this replaces, which named a real default nothing ever invoked.
    """
    from random import Random

    from dalmuti4.engine import game as eg

    started = {"variant": "great-dalmuti", "seats": ["u0", "u1", "u2", "u3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": None,
               "taxation_choice": True}
    one = eg.deal_new_game(started, Random(7))
    completed = dict(one, finish_order=[2, 0, 3, 1], current_seat=None)
    paused = eg.advance_to_next_round(completed, Random(11))

    # Nobody answered, so `chosen` is empty and every owing seat takes the
    # digest default -- exactly what the scheduler passes.
    settled = eg.settle_taxation(dict(paused), chosen={})

    assert eg.taxation_window_is_open(settled) is False, "the window closes"
    assert settled.get("current_seat") is not None, "play opens"
    assert settled["taxation_result"], "the exchange is recorded and announced"


class _TaxationTickRepo:
    """The minimal repository surface a TAXATION_DEFAULT tick touches.

    In-memory for the pure lane, modelled on test_dispatch_revolution.FakeRepo:
    these tests are about the SCHEDULER's dispatch behaviour, and the
    persistence round-trip of the same fields is the repository gate's job.
    """

    def __init__(self, record: GameRecord, deadline: Deadline) -> None:
        self.record = record
        self.deadline: Deadline | None = deadline
        self.committed: GameRecord | None = None
        self.deadlines_cleared = 0
        self.audits: list[object] = []

    def games_with_due_deadlines(self, now: str) -> tuple[GameRecord, ...]:
        return (self.record,) if self.deadline is not None else ()

    def load_deadline(self, game_id: str) -> Deadline | None:
        return self.deadline

    def commit_turn(self, record, expected_version, receipt, audit_events,
                    deadline=None, play=None, retire_board=False):
        self.audits.extend(audit_events)
        self.committed = GameRecord(record.game_id, expected_version + 1,
                                    record.variant, record.status, record.state)
        self.record = self.committed
        if deadline is not None:
            self.deadline = deadline
        return self.committed

    def clear_deadline(self, game_id: str) -> None:
        self.deadlines_cleared += 1
        self.deadline = None

    def channel_of(self, game_id: str) -> str | None:
        return "C1"


def _paused_taxation_record() -> GameRecord:
    """A round paused at an open taxation window, exactly as dealt."""
    from random import Random

    started = {"variant": "great-dalmuti", "seats": ["u0", "u1", "u2", "u3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": None,
               "taxation_choice": True}
    one = engine_game.deal_new_game(started, Random(7))
    completed = dict(one, finish_order=[2, 0, 3, 1], current_seat=None)
    paused = engine_game.advance_to_next_round(completed, Random(11))
    assert engine_game.taxation_window_is_open(paused), "premise: paused"
    return GameRecord("G1", 3, Variant.GREAT_DALMUTI, "active", paused)


def test_taxation_default_paces_and_tells_the_table() -> None:
    """The default settles a playable state, so it must leave the game paced
    and the table told -- the same finalization the routed `tax` path does.

    Before this, the commit carried no deadline and the handler then CLEARED
    the old row, so `games_with_due_deadlines`' JOIN never returned the game
    again: the resumed leader had no prompt, no reminder, and no stall
    protection -- the game went dark at the exact moment the absent-player
    safety net fired. And no view was sunk at all, so nobody was told play
    had resumed.
    """
    from dalmuti4 import telemetry

    telemetry.reset()
    record = _paused_taxation_record()
    repo = _TaxationTickRepo(record, Deadline(
        game_id="G1", game_version=3, awaiting_seat=None,
        reminder_due_at="2026-08-01T00:00:00Z",
        stall_due_at="2026-08-01T00:00:00Z", reminders_sent=1))
    delivered: list[tuple[tuple, str]] = []
    sched = pacing.Scheduler(_config(), repo=repo,
                             view_sink=lambda views, channel: delivered.append(
                                 (views, channel)))

    work = sched.tick_once("2026-08-05T00:00:00Z")

    assert len(work) == 1
    assert work[0].action is pacing.AutoAction.TAXATION_DEFAULT
    assert repo.committed is not None, "the default must commit"
    assert repo.committed.version == 4
    assert telemetry.snapshot().auto_actions_taken == 1, (
        "settling the exchange for seats that never chose is a move made for "
        "someone who did not make it — the counter's own inclusion rule")

    # Paced: the commit itself carries the resumed round's deadline. A cleared
    # or absent row is an exit from pacing entirely.
    assert repo.deadlines_cleared == 0, (
        "the default must not clear the deadline; the replacement rides the "
        "commit")
    assert repo.deadline is not None, "the resumed round must have a deadline"
    assert repo.deadline.game_version == 4, (
        "the deadline must describe the COMMITTED version, not the read one")
    assert repo.deadline.awaiting_seat == repo.committed.state["current_seat"]

    # Told: leader's prompt, per-seat settle notices, the PUBLIC announcement
    # that the SYSTEM acted, and the board.
    assert len(delivered) == 1, "the views must be sunk exactly once"
    views, channel = delivered[0]
    assert channel == "C1"
    surfaces = [v.surface for v in views]
    assert Surface.TURN_PROMPT in surfaces, "the resumed leader gets a prompt"
    assert Surface.HAND in surfaces, "each trader is told what moved"
    announcements = [v for v in views if v.surface is Surface.ANNOUNCEMENT]
    assert len(announcements) == 1, (
        "every auto-action is announced publicly "
        "(req~dom.dalmuti4.stall-handling~1) — a bare board refresh renders "
        "identically to an ordinary turn's board and announces nothing")
    text = (announcements[0].text or "").lower()
    assert "taxation" in text and ("settl" in text or "default" in text), (
        f"the announcement must say the system settled the exchange: {text!r}")
    boards = [v for v in views if v.surface is Surface.BOARD]
    assert len(boards) == 1, "the public board follows the committed turn"
    assert boards[0].game_version == 4, (
        "the board must be stamped with the committed version")


def test_the_default_settle_commits_through_the_stats_fold() -> None:
    """The scheduler settle is a committed card exchange, so it rides
    commit_turn_with_stats with the fold's deltas when the repository offers
    it — exchange counters count the moved cards, and the chooser badge is
    absent because nobody chose (codex F47-03). A repository without the
    stats variant (the plain _TaxationTickRepo every other pin here drives)
    still settles through the plain commit — the probe keeps that shape
    working."""

    class _StatsTickRepo(_TaxationTickRepo):
        def __init__(self, record, deadline):
            super().__init__(record, deadline)
            self.folded_deltas: tuple = ()

        def commit_turn_with_stats(self, record, expected_version, receipt,
                                   audit_events, deadline=None, play=None,
                                   deltas=()):
            self.folded_deltas = deltas
            committed = self.commit_turn(record, expected_version, receipt,
                                         audit_events, deadline=deadline,
                                         play=play)
            return committed, {}

    repo = _StatsTickRepo(_paused_taxation_record(), Deadline(
        game_id="G1", game_version=3, awaiting_seat=None,
        reminder_due_at="2026-08-01T00:00:00Z",
        stall_due_at="2026-08-01T00:00:00Z", reminders_sent=1))
    sched = pacing.Scheduler(_config(), repo=repo,
                             view_sink=lambda views, channel: None)

    work = sched.tick_once("2026-08-05T00:00:00Z")

    assert work[0].action is pacing.AutoAction.TAXATION_DEFAULT
    assert repo.folded_deltas, "the settle must fold its exchange counters"
    adds = {d.player_id: d.adds for d in repo.folded_deltas}
    assert any(a.get("tax_paid") for a in adds.values()), (
        f"the owing seat's tribute counts: {adds}")
    assert any(a.get("tax_received") for a in adds.values()), (
        f"the receiving seat's tribute counts: {adds}")
    assert all("tax_choices" not in a for a in adds.values()), (
        "nobody chose on a defaulted settle — the chooser badge stays out")

def test_a_window_defaults_at_its_own_threshold_not_the_turn_one() -> None:
    """The settle fires on the WINDOW clock, and everything below it is
    unchanged.

    `classify_due_action` reads the row's absolute `stall_due_at`, and the
    settle below it reads no clock at all, so neither knows which pair stamped
    the row. That is the property under test as much as the hour is: moving a
    threshold moves WHEN the safety net fires and nothing else about what it
    does. The row is stamped by `next_deadline` rather than written out here,
    so the instant tested is the one production would reach.
    """
    config = _config(taxation_reminder_interval_hours=4,
                     taxation_stall_threshold_hours=24)
    record = _paused_taxation_record()
    deadline = pacing.next_deadline(record, "2026-08-01T00:00:00Z", config)
    assert deadline.stall_due_at == "2026-08-02T00:00:00Z", (
        "premise: the window's own threshold is a day out, not two")

    early = pacing.classify_due_action(record, deadline,
                                       now="2026-08-01T23:59:59Z")
    assert early is pacing.AutoAction.NONE, (
        "the choosers keep their window right up to its threshold")

    repo = _TaxationTickRepo(record, deadline)
    delivered: list[tuple[tuple, str]] = []
    sched = pacing.Scheduler(config, repo=repo,
                             view_sink=lambda views, channel: delivered.append(
                                 (views, channel)))

    work = sched.tick_once("2026-08-02T00:00:00Z")

    assert len(work) == 1
    assert work[0].action is pacing.AutoAction.TAXATION_DEFAULT
    assert repo.committed is not None, "the default must commit at the mark"
    assert not engine_game.taxation_window_is_open(repo.committed.state), (
        "the exchange is settled on the digest's default and play opens")
    assert repo.committed.state.get("current_seat") is not None, (
        "a settled round seats its leader")
    assert delivered, "the table is still told the system acted"


def test_taxation_default_settle_error_keeps_the_deadline() -> None:
    """A raising settle must leave the deadline row in place.

    That row is the only pointer any future scan has to the still-open window:
    `games_with_due_deadlines` JOINs `deadlines`, so clearing it on the error
    branch made the safety net delete itself on the exact input it exists
    for -- a corrupt window became invisible to every later tick, recoverable
    only by a human `tax`.
    """
    record = _paused_taxation_record()
    corrupt = dict(record.state)
    del corrupt["hands"]  # settle_taxation cannot move cards that are not there
    broken = GameRecord("G1", 3, Variant.GREAT_DALMUTI, "active", corrupt)
    due = Deadline(
        game_id="G1", game_version=3, awaiting_seat=None,
        reminder_due_at="2026-08-01T00:00:00Z",
        stall_due_at="2026-08-01T00:00:00Z", reminders_sent=1)
    repo = _TaxationTickRepo(broken, due)
    delivered: list[tuple[tuple, str]] = []
    sched = pacing.Scheduler(_config(), repo=repo,
                             view_sink=lambda views, channel: delivered.append(
                                 (views, channel)))

    sched.tick_once("2026-08-05T00:00:00Z")

    assert repo.committed is None, "a raising settle must not commit"
    assert repo.deadlines_cleared == 0, (
        "the error branch must not clear the deadline; the row is the only "
        "pointer a future scan has to the still-open window")
    assert repo.deadline is due, "the due row survives for the next tick"
    assert not delivered, "nothing happened, so nothing is announced"


def test_taxation_default_completes_a_partial_pick_rather_than_wedging() -> None:
    """A half-made pick must not defeat the stall default.

    A seat that chose SOME of its owed cards and went silent used to wedge
    the scheduler forever: `await_returns` validates a seat present in
    `chosen` for its FULL count, so the settle raised, the error branch kept
    the deadline (correctly), and every later tick re-read the same partial
    `taxation_chosen` and raised again — the safety net failing
    deterministically on the exact absent-player case it exists for, silent
    to the table because a window wait has no awaited seat to remind. The
    default now keeps the made picks and fills only the REMAINDER with the
    digest selection, so the window closes and play resumes.
    """
    from dalmuti4.contracts import GameCommand
    from dalmuti4.engine import game as engine_game_module

    record = _paused_taxation_record()
    state = dict(record.state)
    top = int(next(iter(state["taxation_window"])))
    owed = int(state["taxation_window"][str(top)])
    assert owed >= 2, "premise: the top seat owes at least two picks"
    first_rank = sorted(int(r) for r in state["hands"][str(top)])[0]
    partial = engine_game_module.apply_command(state, GameCommand(
        game_id="G1", channel_id="C1", actor_id=state["seats"][top],
        verb="tax", args={"seat": str(top), "rank": str(first_rank)},
        event_id="e-partial", platform="test"))
    assert partial.rejection is None, partial.rejection
    assert engine_game_module.taxation_window_is_open(partial.state), (
        "premise: one pick leaves the window open — a durable partial choice")

    stalled = GameRecord("G1", 4, Variant.GREAT_DALMUTI, "active",
                         partial.state)
    repo = _TaxationTickRepo(stalled, Deadline(
        game_id="G1", game_version=4, awaiting_seat=None,
        reminder_due_at="2026-08-01T00:00:00Z",
        stall_due_at="2026-08-01T00:00:00Z", reminders_sent=1))
    sched = pacing.Scheduler(_config(), repo=repo,
                             view_sink=lambda views, channel: None)

    sched.tick_once("2026-08-05T00:00:00Z")

    assert repo.committed is not None, (
        "the default must settle a partially-chosen window, not raise on it")
    settled = repo.committed.state
    assert engine_game_module.taxation_window_is_open(settled) is False, (
        "the window closes")
    assert settled.get("current_seat") is not None, "play resumes"
    # The made pick is KEPT: the chosen rank appears in what the seat gave.
    gave = (settled.get("taxation_result") or {}).get(str(top), {}).get("gave", {})
    assert str(first_rank) in {str(r) for r in gave}, (
        f"the seat's own pick must survive the completion; gave {gave!r}")


def test_a_stale_due_row_never_drives_a_direct_commit() -> None:
    """The direct scheduler commits must prove they act on the current row.

    The routed actions carry `expected_version` and are refused downstream;
    escalation, taxation default, and lobby expiry commit DIRECTLY, so a due
    row whose version trails the live game — a persisted legacy shape no
    current write path produces — would classify the CURRENT state from
    clocks measured against a turn that no longer exists and, here, unset
    host controls prematurely. The tick instead repairs the same-game row
    from the live record (behind a version predicate) and acts on nothing;
    the next tick classifies from truth.
    """
    record = _trick_open_record(current_seat=1)  # a live LEAD at version 4
    stale = Deadline(
        game_id="G1", game_version=2,            # trails the live version 4
        awaiting_seat=1, reminder_due_at="2026-07-20T00:00:00Z",
        stall_due_at="2026-07-20T00:00:00Z", reminders_sent=2)

    class _StaleRowRepo:
        def __init__(self) -> None:
            self.config = _config()
            self.deadline = stale
            self.commits = 0
            self.repairs: list[tuple[int, Deadline]] = []

        def games_with_due_deadlines(self, now):
            return (record,)

        def load_deadline(self, game_id):
            return self.deadline

        def load_game(self, game_id):
            # The FRESH read that proves which side of the pair is stale:
            # it confirms the scanned record, so the row is the legacy half.
            return record

        def replace_stale_deadline(self, stale_version, deadline):
            self.repairs.append((stale_version, deadline))
            self.deadline = deadline
            return True

        def commit_turn(self, *a, **k):
            self.commits += 1
            raise AssertionError(
                "a stale due row must never reach a direct commit")

        def clear_deadline(self, game_id):
            raise AssertionError("nor may it clear the live game's pacing")

    repo = _StaleRowRepo()
    delivered: list = []
    sched = pacing.Scheduler(_config(), repo=repo,
                             view_sink=lambda views, channel: delivered.append(views))

    work = sched.tick_once("2026-07-21T00:00:00Z")

    assert len(work) == 1
    assert work[0].action is pacing.AutoAction.NONE, (
        "a version mismatch is repair-only regardless of its stale clocks")
    assert repo.commits == 0 and not delivered
    assert [v for v, _d in repo.repairs] == [2], (
        "the stale row is repaired exactly once, keyed on its own version")
    repaired = repo.repairs[0][1]
    assert repaired.game_version == 4, (
        "the repair derives the LIVE record's own deadline")
    assert repaired.reminders_sent == 0


def test_a_stale_due_row_is_repaired_for_routed_and_reminder_work_too() -> None:
    """The repair covers every dispatch shape, not only the direct commits.

    A trailing row that classifies a ROUTED action used to route a command
    whose version claim was refused every tick forever — the stalled game's
    protection dead until a human commit — and one inside its reminder window
    nudged the stale seat. Both now repair-and-skip when the fresh read
    confirms the record; and when the fresh read DISAGREES (the scan snapshot
    is the stale side, the row possibly newer), nothing is repaired — a
    repair there would rewrite the fresher row backward.
    """
    record = _trick_live_record(current_seat=1)  # live at version 4, mid-trick
    trailing = Deadline(
        game_id="G1", game_version=2, awaiting_seat=1,
        reminder_due_at="2026-07-20T00:00:00Z",
        stall_due_at="2026-07-20T00:00:00Z", reminders_sent=0)

    class _Repo:
        def __init__(self, live: GameRecord) -> None:
            self.config = _config()
            self.live = live
            self.deadline = trailing
            self.repairs: list[int] = []
            self.routed = 0
            self.reminded = 0

        def games_with_due_deadlines(self, now):
            return (record,)

        def load_deadline(self, game_id):
            return self.deadline

        def load_game(self, game_id):
            return self.live

        def replace_stale_deadline(self, stale_version, deadline):
            self.repairs.append(stale_version)
            self.deadline = deadline
            return True

        def channel_of(self, game_id):
            self.routed += 1  # first repo touch on the routed path
            return None

        def bump_reminder(self, deadline):
            self.reminded += 1
            return False

    # Cell 1: the fresh read CONFIRMS the record — repair, and neither route
    # nor remind from the stale clocks. (`trick_live` at the threshold
    # classifies the ROUTED auto-pass.)
    repo = _Repo(live=record)
    sched = pacing.Scheduler(_config(), repo=repo,
                             reminder_sink=lambda rec, seat: None)
    work = sched.tick_once("2026-07-21T00:00:00Z")
    assert work[0].action is pacing.AutoAction.NONE, (
        "a version mismatch is repair-only regardless of its stale clocks")
    assert repo.repairs == [2]
    assert repo.routed == 0, (
        "a repaired row must not also route a claim-doomed command")
    assert repo.reminded == 0, (
        "nor consume a reminder slot measured against a dead turn")

    # Cell 2: the fresh read DISAGREES with the scanned record — the record
    # is the stale side, so nothing is repaired or dispatched. The next tick
    # scans truth; rewriting would roll the fresher row backward.
    newer_live = GameRecord("G1", 9, Variant.GREAT_DALMUTI, "active",
                            dict(record.state))
    skewed = _Repo(live=newer_live)
    skewed.deadline = Deadline(
        game_id="G1", game_version=9, awaiting_seat=1,
        reminder_due_at="2026-07-20T00:00:00Z",
        stall_due_at="2026-07-20T00:00:00Z", reminders_sent=0)
    sched2 = pacing.Scheduler(_config(), repo=skewed,
                              reminder_sink=lambda rec, seat: None)
    sched2.tick_once("2026-07-21T00:00:00Z")
    assert skewed.repairs == [], (
        "a pair whose ROW is the fresher half must never be rewritten "
        "backward from the stale scan snapshot")
    assert skewed.routed == 0, (
        "repair-only work never routes an action from a skewed pair")


def test_a_mismatched_row_on_an_inert_live_state_is_cleared() -> None:
    """A repair-only scan does not re-arm pacing when the game awaits nothing."""
    record = GameRecord(
        "G1", 4, Variant.GREAT_DALMUTI, "active",
        {"seats": ["p0", "p1"], "current_seat": None,
         "trick_state": "round_done"})
    stale = Deadline(
        "G1", 2, awaiting_seat=1,
        reminder_due_at="2026-09-01T00:00:00Z",
        stall_due_at="2026-09-02T00:00:00Z", reminders_sent=0)

    class _InertRepo:
        config = _config()

        def __init__(self) -> None:
            self.deadline: Deadline | None = stale

        def games_with_due_deadlines(self, now):
            return (record,)

        def load_deadline(self, game_id):
            return self.deadline

        def load_game(self, game_id):
            return record

        def clear_deadline_if_version(self, game_id, game_version):
            assert game_version == 2
            self.deadline = None
            return True

    repo = _InertRepo()
    work = pacing.Scheduler(_config(), repo=repo).tick_once(
        "2026-08-10T00:00:00Z")

    assert work[0].action is pacing.AutoAction.NONE
    assert repo.deadline is None


def test_the_escalation_clear_yields_to_a_racing_commits_fresh_row() -> None:
    """An escalation's deadline clear removes the ROW THE SCAN READ, never a
    fresher row a racing commit owns.

    The interleaving: a previously escalated game (host controls already
    claimable) stalls again and the scan reads its due row at version N;
    before the dispatch's clear runs, the stalled lead finally plays —
    committing N→N+1 and folding the NEXT turn's deadline inside its own
    transaction. An unpredicated `DELETE ... WHERE game_id` took that fresh
    row with it: the live game still awaited a turn, and the scan's INNER
    JOIN never found it again — every pacing behavior silently gone until a
    human commit or a restart. The predicated clear misses the fresh row,
    which is exactly right: the newer row now owns the game's pacing.
    """
    already_unset = _trick_open_record(current_seat=1)
    already_unset.state["host_seat"] = None  # a prior escalation's shape
    scanned = Deadline(
        game_id="G1", game_version=4, awaiting_seat=1,
        reminder_due_at="2026-07-20T00:00:00Z",
        stall_due_at="2026-07-20T00:00:00Z", reminders_sent=2)
    fresh = Deadline(
        game_id="G1", game_version=5, awaiting_seat=2,
        reminder_due_at="2026-07-22T00:00:00Z",
        stall_due_at="2026-07-24T00:00:00Z", reminders_sent=0)

    class _RacedRepo:
        """The racing play already committed: the stored row is the FRESH one
        by the time the clear runs; the scan's snapshot is `scanned`."""

        def __init__(self) -> None:
            self.config = _config()
            self.deadline: Deadline | None = fresh

        def games_with_due_deadlines(self, now):
            return (already_unset,)

        def load_deadline(self, game_id):
            return scanned  # what the tick read, before the race

        def load_game(self, game_id):
            return already_unset  # the freshness guard sees agreement

        def clear_deadline_if_version(self, game_id, game_version):
            if self.deadline is not None and \
                    self.deadline.game_version == game_version:
                self.deadline = None
                return True
            return False

        def clear_deadline(self, game_id):
            raise AssertionError(
                "the escalation must use the predicated clear, never the "
                "unpredicated one that deletes whatever row exists")

    repo = _RacedRepo()
    sched = pacing.Scheduler(_config(), repo=repo)

    work = sched.tick_once("2026-07-21T00:00:00Z")

    assert work[0].action is pacing.AutoAction.ESCALATE_TO_HOST, (
        "premise: the already-unset shape classifies the escalation branch")
    assert repo.deadline is fresh, (
        "the racing commit's fresh row must survive the escalation's clear — "
        "deleting it leaves a live awaited game invisible to every tick")
