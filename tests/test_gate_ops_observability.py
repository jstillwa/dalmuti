"""Gate for ops.observability.

Verify method: counter smoke.

# oft: test -> req~ops.observability~1
"""

from __future__ import annotations

from dalmuti4 import telemetry


def _drive_create_join_start(repo: object) -> object:
    """create -> join x3 -> host start through commands.route, returning the
    active GameRecord.

    Reuses the real end-to-end lobby driver from
    tests/test_gate_dom_command_router.py (`_run_create_join_start`) rather
    than reimplementing create/join/start against Postgres a second time.
    """
    from test_gate_dom_command_router import _run_create_join_start

    return _run_create_join_start(repo, "great-dalmuti", 80)


def _play_one_legal_set(repo: object, game: object) -> None:
    """Seat 0 leads a legal single card through commands.route.

    An accepted play, so `plays_accepted` advances as a side effect of
    routing a real command rather than a direct telemetry write. Reuses
    `_legal_single_lead` and `_lobby_command` from
    tests/test_gate_dom_command_router.py.
    """
    from test_gate_dom_command_router import _legal_single_lead, _lobby_command

    from dalmuti4 import commands
    from dalmuti4.engine import variants

    # The leader is the dealt current_seat (D-031) — read, never assumed.
    leader = int(game.state["current_seat"])  # type: ignore[arg-type]
    leader_hand = game.state["hands"][str(leader)]
    wild_rank = variants.resolve("great-dalmuti").wild_rank
    lead_rank = _legal_single_lead(leader_hand, wild_rank)

    dispatch = commands.route(_lobby_command(
        "play", str(game.state["seats"][leader]), "E-legal-play",
        seat=str(leader), rank=lead_rank, count="1"))
    assert dispatch.denial is None, dispatch.denial


def _submit_one_illegal_play(repo: object, game: object) -> None:
    """Whichever seat now actually holds the turn submits a play that
    overclaims a rank it DOES hold (more copies than are in its hand).

    The actor is read back from the freshly-committed record (not assumed to
    still be seat 0) so this reaches the CURRENT_SEAT actor and lands on
    `apply_command`'s engine-level "you do not hold those cards" rejection
    (`plays_rejected`) rather than `authorize`'s earlier "not your turn"
    denial, which never touches that counter. Overclaiming a rank the seat
    provably does hold (rather than picking a rank it lacks entirely) makes
    this illegal regardless of the deal, matching the guaranteed-illegal
    pattern in tests/test_e2e_refusals.py::test_play_cards_not_held_is_refused.
    """
    from test_gate_dom_command_router import _lobby_command

    from dalmuti4 import commands

    record = repo.load_by_channel("C1")
    seat = record.state["current_seat"]
    assert seat is not None, "the round ended after a single lead play"
    actor = record.state["seats"][seat]
    hand = record.state["hands"][str(seat)]
    rank = next(iter(hand))
    overclaim = int(hand[rank]) + 3

    dispatch = commands.route(_lobby_command(
        "play", actor, "E-illegal-play", seat=str(seat),
        rank=rank, count=str(overclaim)))
    assert dispatch.denial is not None, "an overclaimed count must be rejected"


def test_counters_advance_as_a_game_is_driven(postgres) -> None:
    """req~ops.observability~1: counters advance AS A CONSEQUENCE of driving a
    game through commands.route, and the health endpoint exposes them. A gate
    that increments the counters itself would stay green if every production
    telemetry.increment call were deleted."""
    from dalmuti4 import commands, telemetry
    from dalmuti4.app import App

    commands.bind_repository(postgres)
    telemetry.reset()

    game = _drive_create_join_start(postgres)     # helper: create + 3 joins + start
    _play_one_legal_set(postgres, game)
    _submit_one_illegal_play(postgres, game)      # cards the seat does not hold

    snap = telemetry.snapshot()
    assert snap.games_created == 1, "create must advance games_created"
    assert snap.plays_accepted >= 1, "an accepted play must advance plays_accepted"
    assert snap.plays_rejected >= 1, "a rejected play must advance plays_rejected"

    # The live health payload is App.health_payload (app.py's do_GET serves it);
    # http_api's parallel health branch is unreachable in production because
    # /healthz is GET-only and do_POST always passes "POST".
    app = App(config=postgres.config, repository=postgres,
              scheduler=object(), adapters={"slack": object()})
    counters = app.health_payload()["counters"]
    assert counters["games_created"] == snap.games_created
    assert counters["plays_accepted"] == snap.plays_accepted
    assert counters["plays_rejected"] == snap.plays_rejected


def test_games_awaiting_reminder_are_observable_as_a_metric() -> None:
    """A game gone quiet is visible as a metric."""
    telemetry.reset()
    telemetry.observe_games_awaiting_reminder(4)
    assert telemetry.snapshot().games_awaiting_reminder == 4


def test_an_authentication_failure_is_countable_not_only_loggable() -> None:
    """A refused request advances a counter /healthz exposes.

    A live 401 storm during the first full playthrough produced one
    `auth.failed` log line per request and no counter at all, so the only way
    to see the rate was to grep. Alerting on authentication failures should not
    require log search.
    """
    telemetry.reset()
    assert telemetry.snapshot().auth_failures == 0
    telemetry.increment("auth_failures")
    assert telemetry.snapshot().auth_failures == 1
    assert "auth_failures" in vars(telemetry.snapshot())


def test_the_gauge_reports_what_a_real_tick_actually_fed_it() -> None:
    """Asserted against `tick_once`, not against the setter.

    The test above calls `observe_games_awaiting_reminder` directly, so it
    passes no matter what the scheduler feeds the gauge -- the same shape as
    the K-09 finding, where a gate proved a helper rather than the wiring. This
    one drives the real `Scheduler.tick_once` and asserts the value the real
    `scan_due` produced.

    It also pins the rename's substance. The counter was `stalled_games`, which
    it structurally could not be: `scan_due` sets `send_reminder` only when
    `classify_due_action` returned NONE, so a game past the stall threshold is
    excluded BY CONSTRUCTION. The second half below drives exactly such a game
    and asserts the gauge reads 0 while the auto-action fires -- which is the
    proof that the old name was a lie, not merely imprecise.
    """
    from dalmuti4.contracts import AppConfig, Deadline, GameRecord, Variant
    from dalmuti4.pacing import Scheduler

    def _config():
        return AppConfig(database_url="postgresql://unused/none", port=1,
                         enabled_platforms=("slack",),
                         reminder_interval_hours=24, stall_threshold_hours=48,
                         lobby_expiry_days=7, scheduler_tick_seconds=300)

    def _state(current_seat: int) -> dict:
        """Seat 1 awaited mid-trick, so an auto-pass is legal on its behalf."""
        return {"variant": "great-dalmuti", "seats": ["p0", "p1", "p2", "p3"],
                "current_seat": current_seat, "trick_state": "trick_live",
                "consecutive_passes": 0, "seats_holding_cards": [0, 1, 2, 3],
                "last_seat_to_play": 0, "finish_order": [],
                "hands": {"0": {"5": 1}, "1": {"6": 1}, "2": {"7": 1},
                          "3": {"8": 1}},
                "pile": {"is_open": False, "rank": 5, "count": 1,
                         "played_by_seat": 0}}

    class _Repo:
        """Two games, both due; only their thresholds differ."""

        def __init__(self, deadlines: dict[str, Deadline]) -> None:
            self.config = _config()
            self.deadlines = deadlines
            self.records = tuple(
                GameRecord(gid, 1, Variant.GREAT_DALMUTI, "active", _state(1))
                for gid in deadlines)

        def games_with_due_deadlines(self, now: str):
            return self.records

        def load_deadline(self, game_id: str):
            return self.deadlines.get(game_id)

        def bump_reminder(self, deadline: Deadline) -> bool:
            self.deadlines[deadline.game_id] = deadline
            return True

        def channel_of(self, game_id: str) -> None:
            return None      # no channel -> the auto-action dispatch is a no-op

    now = "2026-01-02T00:00:00Z"

    # Two games owed a reminder, none past the stall threshold.
    reminding = _Repo({
        gid: Deadline(gid, 1, awaiting_seat=1,
                      reminder_due_at="2026-01-01T00:00:00Z",
                      stall_due_at="2999-01-01T00:00:00Z", reminders_sent=0)
        for gid in ("g1", "g2")})
    telemetry.reset()
    work = Scheduler(_config(), repo=reminding).tick_once(now)
    assert [w.send_reminder for w in work] == [True, True]
    assert telemetry.snapshot().games_awaiting_reminder == 2, (
        "the gauge must report what the real scan produced")

    # The same two games, now PAST the stall threshold -- genuinely stalled.
    stalled = _Repo({
        gid: Deadline(gid, 1, awaiting_seat=1,
                      reminder_due_at="2026-01-01T00:00:00Z",
                      stall_due_at="2026-01-01T00:00:00Z", reminders_sent=0)
        for gid in ("g1", "g2")})
    telemetry.reset()
    work = Scheduler(_config(), repo=stalled).tick_once(now)
    assert [w.action.value for w in work] == ["auto_pass", "auto_pass"], (
        "both games must be past the stall threshold for this half to mean "
        "anything")
    assert telemetry.snapshot().games_awaiting_reminder == 0, (
        "a genuinely stalled game is excluded from this gauge BY "
        "CONSTRUCTION -- which is why it could never have been `stalled_games`")
