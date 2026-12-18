"""Gate for dom.dalmuti4.scheduler.

Verify method: scheduler: fires on time, catches up.

The pure start/stop test runs on any machine; the scan/dispatch invariants drive
the real Scheduler against PostgreSQL (D-002), so they skip when DATABASE_URL is
unset. Due-ness is computed from stored absolute deadlines, never a tick counter,
which is what makes the catch-up and overlap invariants below testable with a
fixed clock and no real timers.

# oft: test -> req~dom.dalmuti4.scheduler~1
"""

from __future__ import annotations

import json
import os

import pytest

from dalmuti4 import commands as c
from dalmuti4 import pacing
from dalmuti4.contracts import AppConfig, Deadline, GameRecord, Variant

DB = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives the real Scheduler against PostgreSQL (D-002)",
)


def _config() -> AppConfig:
    return AppConfig(
        database_url=os.environ.get("DATABASE_URL", "postgresql://unused/none"),
        port=8123, enabled_platforms=("slack",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300,
    )


def _trick_live_state(current_seat: int = 1) -> dict[str, object]:
    """Seat `current_seat` holds the turn mid-trick while seat 0's play stands as
    the pile — the awaited seat is not leading, so a pass on its behalf is safe.

    Seats 2 and 3 hold ranks LOWER than the standing pile (a genuine legal
    reply), so once the scheduler's own stall-triggered auto-pass for seat 1
    commits, the post-commit auto-pass loop (Task 5) has nothing further to
    force — these tests are about the scheduler's OWN catch-up/idempotency
    behaviour landing cleanly on seat 2, not about Task 5's cascade.
    """
    return {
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
        "host_seat": 0,
        "lobby_state": "started",
    }


def _seed_stalled_game(repo: object, game_id: str = "G1", channel_id: str = "C1",
                       *, state: dict[str, object] | None = None,
                       version: int = 1, awaiting_seat: int = 1,
                       stall_due_at: str = "2026-07-01T00:00:00Z",
                       reminder_due_at: str = "2026-07-01T00:00:00Z",
                       reminders_sent: int = 1,
                       install: bool = True) -> None:
    """Insert one active game whose stored deadline is already overdue."""
    st = state if state is not None else _trick_live_state()
    with repo.connection() as conn:  # type: ignore[attr-defined]
        if install:
            conn.execute(
                "INSERT INTO installations (installation_id, platform, "
                "workspace_id, bot_token_ref) VALUES ('I1', 'slack', 'W1', 'ref')"
            )
        conn.execute(
            "INSERT INTO games (game_id, installation_id, channel_id, variant, "
            "status, version, state) VALUES "
            "(%s, 'I1', %s, 'great-dalmuti', 'active', %s, %s)",
            (game_id, channel_id, version, json.dumps(st)),
        )
        conn.execute(
            "INSERT INTO deadlines (game_id, game_version, awaiting_seat, "
            "reminder_due_at, stall_due_at, reminders_sent) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (game_id, version, awaiting_seat, reminder_due_at, stall_due_at,
             reminders_sent),
        )


# --- pure: start/stop is clean, no real timers, no hang ---------------------


def test_start_stop_joins_cleanly_without_a_real_sleep() -> None:
    """The scheduler thread starts, ticks against a repo with nothing due, and
    stops within the timeout — the thread joins, so shutdown never hangs."""

    class _IdleRepo:
        def __init__(self) -> None:
            self.scans = 0

        def games_with_due_deadlines(self, now: str) -> tuple:
            self.scans += 1
            return ()

    repo = _IdleRepo()
    sched = pacing.Scheduler(_config(), repo)  # type: ignore[arg-type]
    assert sched.running is False
    sched.start()
    assert sched.running is True
    stopped = sched.stop(timeout_seconds=5.0)
    assert stopped is True, "stop() must join the tick thread within the timeout"
    assert sched.running is False
    assert not (sched._thread and sched._thread.is_alive())
    # A second stop is idempotent and still reports stopped.
    assert sched.stop(timeout_seconds=1.0) is True


def test_tick_once_needs_no_thread_and_returns_due_work() -> None:
    """tick_once runs one scan synchronously (the test seam), returning the
    classified work — no timers involved."""

    class _IdleRepo:
        def games_with_due_deadlines(self, now: str) -> tuple:
            return ()

    sched = pacing.Scheduler(_config(), _IdleRepo())  # type: ignore[arg-type]
    assert sched.tick_once("2026-07-21T00:00:00Z") == ()


# --- DB-gated: scan + dispatch invariants -----------------------------------


@DB
def test_missed_ticks_do_not_skip_due_actions(postgres: object) -> None:
    """Skipping ticks still takes every due action, because due-ness comes from
    stored absolute deadlines: a deadline overdue by weeks is auto-passed on the
    first tick that sees it, and the awaited seat advances."""
    c.bind_repository(postgres)  # type: ignore[arg-type]
    _seed_stalled_game(postgres, awaiting_seat=1)
    sched = pacing.Scheduler(postgres.config, postgres)  # type: ignore[attr-defined]

    work = sched.tick_once("2026-07-21T00:00:00Z")

    assert len(work) == 1 and work[0].action is pacing.AutoAction.AUTO_PASS
    advanced = postgres.load_game("G1")  # type: ignore[attr-defined]
    assert advanced.version == 2, "the stalled seat was auto-passed once"
    assert advanced.state["current_seat"] == 2, "the turn advanced to seat 2"
    # route() wrote the next seat's deadline in the same commit.
    nxt = postgres.load_deadline("G1")  # type: ignore[attr-defined]
    assert nxt is not None and nxt.game_version == 2 and nxt.awaiting_seat == 2
    assert nxt.stall_due_at == "2026-07-23T00:00:00Z"  # now + 48h


@DB
def test_manual_pass_parks_a_stalled_mid_trick_turn_after_its_last_reminder(
        postgres: object) -> None:
    """A manual-pass table never routes a timeout pass on the player's behalf.

    The stall-threshold tick consumes the final reminder slot, then later ticks
    classify no work while the same human-owned turn remains pending.
    """
    c.bind_repository(postgres)  # type: ignore[arg-type]
    state = _trick_live_state()
    state["manual_pass"] = True
    _seed_stalled_game(postgres, state=state, awaiting_seat=1)
    delivered: list[tuple[int, int]] = []
    sched = pacing.Scheduler(
        postgres.config, postgres,  # type: ignore[attr-defined]
        reminder_sink=lambda record, seat: delivered.append(
            (record.version, seat)))

    first = sched.tick_once("2026-07-21T00:00:00Z")

    assert len(first) == 1
    assert first[0].action is pacing.AutoAction.NONE
    assert first[0].send_reminder is True
    unchanged = postgres.load_game("G1")  # type: ignore[attr-defined]
    assert unchanged.version == 1
    assert unchanged.state["current_seat"] == 1
    deadline = postgres.load_deadline("G1")  # type: ignore[attr-defined]
    assert deadline is not None and deadline.reminders_sent == 2
    assert delivered == [(1, 1)]
    assert sched.tick_once("2026-07-22T00:00:00Z") == (), (
        "exhausted reminder slots must not create a repeated dispatch loop")
    assert postgres.load_game("G1").version == 1  # type: ignore[attr-defined]


@DB
def test_overlapping_ticks_produce_one_action(postgres: object) -> None:
    """Two ticks over the same game version act once: the stall event_id's
    receipt short-circuits the second, so nothing is double-applied."""
    c.bind_repository(postgres)  # type: ignore[arg-type]
    _seed_stalled_game(postgres, awaiting_seat=1)
    sched = pacing.Scheduler(postgres.config, postgres)  # type: ignore[attr-defined]

    sched.tick_once("2026-07-21T00:00:00Z")
    after_first = postgres.load_game("G1")  # type: ignore[attr-defined]
    assert after_first.version == 2

    # Simulate a concurrent tick that had loaded the PRE-advance deadline
    # (version 1, seat 1) by putting that stale, still-overdue deadline back.
    with postgres.connection() as conn:  # type: ignore[attr-defined]
        conn.execute(
            "UPDATE deadlines SET game_version = 1, awaiting_seat = 1, "
            "stall_due_at = '2026-07-01T00:00:00Z' WHERE game_id = 'G1'"
        )
    sched.tick_once("2026-07-21T00:00:00Z")

    after_second = postgres.load_game("G1")  # type: ignore[attr-defined]
    assert after_second.version == 2, (
        "the second tick's auto-pass carried the same (game, version) stall "
        "event id, so route() replayed the receipt and applied nothing"
    )
    assert after_second.state["current_seat"] == 2


@DB
def test_first_tick_after_startup_processes_all_overdue(postgres: object) -> None:
    """An outage of any length is caught up in one pass: several overdue games
    are all auto-passed by a single tick."""
    c.bind_repository(postgres)  # type: ignore[arg-type]
    _seed_stalled_game(postgres, game_id="G1", channel_id="C1", awaiting_seat=1)
    _seed_stalled_game(postgres, game_id="G2", channel_id="C2", awaiting_seat=1,
                       install=False)
    sched = pacing.Scheduler(postgres.config, postgres)  # type: ignore[attr-defined]

    work = sched.tick_once("2026-07-21T00:00:00Z")

    assert len(work) == 2, "both overdue games are processed in one tick"
    for gid in ("G1", "G2"):
        g = postgres.load_game(gid)  # type: ignore[attr-defined]
        assert g.version == 2 and g.state["current_seat"] == 2


# --- DB-gated: route() writes/clears the turn deadline ----------------------


@DB
def test_route_writes_a_deadline_for_the_new_current_seat(postgres: object) -> None:
    """After a play, a deadlines row exists for the new current seat, with
    absolute reminder/stall times computed from the injected clock."""
    c.bind_repository(postgres)  # type: ignore[arg-type]
    from dalmuti4.contracts import GameCommand

    state = {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1", "p2", "p3"],
        # Seat 1 holds a rank-3 single — a genuine legal reply to seat 0's
        # rank-5 lead below — so the post-commit auto-pass loop (Task 5) has
        # nothing to force and seat 1 stays the awaited seat this test pins.
        "hands": {"0": {"5": 1, "9": 2}, "1": {"3": 1}, "2": {"7": 1}, "3": {"8": 1}},
        "trick_state": "trick_open", "current_seat": 0, "consecutive_passes": 0,
        "seats_holding_cards": [0, 1, 2, 3], "last_seat_to_play": None,
        "finish_order": [], "host_seat": 0, "lobby_state": "started",
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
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
    assert postgres.load_deadline("G1") is None  # type: ignore[attr-defined]

    dispatch = c.route(
        GameCommand(game_id="G1", channel_id="C1", actor_id="p0", verb="play",
                    args={"seat": "0", "rank": "5", "count": "1"},
                    event_id="E-play", platform="slack"),
        now="2026-07-22T00:00:00Z")
    assert dispatch.denial is None, dispatch.denial

    committed = postgres.load_game("G1")  # type: ignore[attr-defined]
    deadline = postgres.load_deadline("G1")  # type: ignore[attr-defined]
    assert deadline is not None, "a turn writes a deadline"
    assert deadline.game_version == committed.version == 2
    assert deadline.awaiting_seat == committed.state["current_seat"] == 1
    assert deadline.reminder_due_at == "2026-07-23T00:00:00Z"  # now + 24h
    assert deadline.stall_due_at == "2026-07-24T00:00:00Z"     # now + 48h
    assert deadline.reminders_sent == 0


@DB
def test_route_clears_the_deadline_when_the_round_ends(postgres: object) -> None:
    """When a play ends the game (current_seat becomes None), route() clears the
    deadline so a later scan never treats the finished game as stalled.

    `round_limit=1` makes this final round GAME OVER rather than a round that
    advances into the next one: only a completed (or cancelled) game leaves no
    turn awaited, which is exactly the deadline-clearing case under test."""
    c.bind_repository(postgres)  # type: ignore[arg-type]
    from dalmuti4.contracts import GameCommand

    # Two seats, one card each: seat 0's only card empties its hand and, with
    # only seat 1 left holding cards, ends the round in the same step. With
    # round_limit=1 that round end is also the game's end, so no next round is
    # dealt and current_seat stays None.
    state = {
        "variant": "great-dalmuti", "seats": ["p0", "p1"],
        "hands": {"0": {"5": 1}, "1": {"9": 1}}, "trick_state": "trick_open",
        "current_seat": 0, "consecutive_passes": 0, "seats_holding_cards": [0, 1],
        "last_seat_to_play": None, "finish_order": [], "host_seat": 0,
        "lobby_state": "started", "round_limit": 1,
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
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
        # A stale deadline from the prior turn is present and must be removed.
        conn.execute(
            "INSERT INTO deadlines (game_id, game_version, awaiting_seat, "
            "reminder_due_at, stall_due_at, reminders_sent) VALUES "
            "('G1', 1, 0, '2026-07-01T00:00:00Z', '2026-07-01T00:00:00Z', 0)"
        )

    dispatch = c.route(
        GameCommand(game_id="G1", channel_id="C1", actor_id="p0", verb="play",
                    args={"seat": "0", "rank": "5", "count": "1"},
                    event_id="E-end", platform="slack"),
        now="2026-07-22T00:00:00Z")
    assert dispatch.denial is None, dispatch.denial

    committed = postgres.load_game("G1")  # type: ignore[attr-defined]
    assert committed.state["current_seat"] is None, "the round ended"
    assert postgres.load_deadline("G1") is None, (  # type: ignore[attr-defined]
        "the deadline is cleared when no turn is awaited"
    )


# --- pure: open-lobby expiry classification ---------------------------------


def test_an_open_lobby_past_the_expiry_threshold_is_classified_for_expiry() -> None:
    """req~dom.dalmuti4.lobby~1 (must), the "absent host" auto-cancel
    obstacle: "If the host takes no action for the configured inactivity
    threshold, then an open lobby shall auto-cancel." `lobby.host_inactive`'s
    OPEN branch had one production caller, `_escalate_to_host`, which could
    not reach it — it required `trick_state == "trick_open"` and an open
    lobby has no `trick_state`."""
    from dalmuti4.contracts import GameRecord

    record = GameRecord("G1", 1, Variant.GREAT_DALMUTI, "lobby",
                        {"seats": ["u0", "u1"], "lobby_state": "open",
                         "host_seat": 0, "variant": "great_dalmuti"})
    deadline = Deadline(
        game_id="G1", game_version=1, awaiting_seat=0,
        reminder_due_at="2026-07-01T00:00:00Z",
        stall_due_at="2026-07-08T00:00:00Z", reminders_sent=0)
    action = pacing.classify_due_action(
        record, deadline, now="2026-07-09T00:00:00Z")
    assert action is pacing.AutoAction.EXPIRE_LOBBY


class _FakeLobbyRepo:
    """A minimal fixture repository: exactly the methods `Scheduler.tick_once`
    and `_expire_open_lobby` call, with no real storage behind it — proves the
    DISPATCH half of expiry without needing PostgreSQL, the way the two pure
    `classify_due_action` tests above prove the CLASSIFICATION half.
    `commit_turn`/`clear_deadline` are the two effects `_expire_open_lobby`
    performs; `channel_of` is never called because this test passes no
    `view_sink` (the delivered announcement's TEXT is covered separately by
    tests/test_gate_dom_notifications.py's notify_lobby_expired coverage —
    this test is about whether the tick reaches the handler that persists the
    cancellation at all)."""

    def __init__(self, record: GameRecord, deadline: Deadline) -> None:
        self.record = record
        self.deadline = deadline
        self.cleared: list[str] = []

    def games_with_due_deadlines(self, now: str) -> tuple[GameRecord, ...]:
        return (self.record,)

    def load_deadline(self, game_id: str) -> Deadline | None:
        return self.deadline if game_id == self.record.game_id else None

    def commit_turn(self, record: GameRecord, expected_version: int,
                    receipt: object, audits: tuple,
                    deadline: object = None, play: object = None) -> GameRecord:
        assert expected_version == self.record.version, (
            "the tick must commit against the version it read")
        self.record = record
        return record

    def clear_deadline(self, game_id: str) -> None:
        self.cleared.append(game_id)
        self.deadline = None


def test_expire_lobby_is_dispatched_by_a_tick() -> None:
    """`classify_due_action` returning EXPIRE_LOBBY is only half the path; the
    tick must route it to the handler that persists the cancellation."""
    record = GameRecord("G1", 1, Variant.GREAT_DALMUTI, "lobby",
                        {"seats": ["u0", "u1"], "lobby_state": "open",
                         "host_seat": 0, "variant": "great-dalmuti"})
    deadline = Deadline(
        game_id="G1", game_version=1, awaiting_seat=0,
        reminder_due_at="2026-07-01T00:00:00Z",
        stall_due_at="2026-07-08T00:00:00Z", reminders_sent=0)
    repo = _FakeLobbyRepo(record, deadline)
    sched = pacing.Scheduler(_config(), repo)  # type: ignore[arg-type]

    work = sched.tick_once("2026-07-09T00:00:00Z")

    assert len(work) == 1 and work[0].action is pacing.AutoAction.EXPIRE_LOBBY, (
        f"the overdue open lobby must classify for expiry, got {work}")
    assert repo.record.state["lobby_state"] == "cancelled", (
        "the tick must persist the lobby's own cancellation, not just "
        "classify it as due")
    assert repo.record.status == "cancelled"
    assert repo.deadline is None, "the tick clears the deadline"
    assert repo.cleared == ["G1"]


class _FakeRearmRepo:
    """Tracks a single deadline row keyed by (game_id, game_version), the way
    the real `deadlines` table's PK-on-`game_id` plus `clear_deadline_if_version`'s
    predicate behave: a clear only takes while the row is STILL the one it names.
    Exists to pin `_expire_open_lobby`'s early "not cancelled" branch to the
    same predicated-clear contract `_clear_scanned_deadline` already gives
    `_escalate_to_host`'s sibling branch, for a hand-built STARTED-lobby state
    no current classifier produces for this branch (see the test's docstring).
    """

    def __init__(self, record: GameRecord, deadline: "pacing.Deadline") -> None:
        self.record = record
        self.deadline: "pacing.Deadline | None" = deadline

    def clear_deadline(self, game_id: str) -> None:
        self.deadline = None

    def clear_deadline_if_version(self, game_id: str, game_version: int) -> bool:
        if (self.deadline is not None and self.deadline.game_id == game_id
                and self.deadline.game_version == game_version):
            self.deadline = None
            return True
        return False

    def rearm(self, deadline: "pacing.Deadline") -> None:
        self.deadline = deadline


def test_expire_open_lobby_does_not_clear_a_rearmed_deadline() -> None:
    """Pins a defensive-hardening contract, not a live race: no PRODUCTION
    path can drive `_expire_open_lobby` into this branch with a re-arm
    racing it. `classify_due_action` only ever emits `EXPIRE_LOBBY` for a
    scanned `lobby_state == "open"` record, and `lobby.host_inactive`'s OPEN
    branch unconditionally returns CANCELLED — so the "not cancelled" branch
    below is unreachable through today's `classify_due_action` ->
    `_dispatch` -> `_expire_open_lobby` pipeline. This test drives that
    branch directly with a hand-built `lobby_state == "started"` record paired
    with `AutoAction.EXPIRE_LOBBY`, a combination no current classifier
    produces, purely to exercise the code that path WOULD run through if a
    future classifier ever widened to reach it.

    That branch has no `commit_turn` of its own between the scan and its
    clear, so it carries none of `commit_turn`'s version-guard protection —
    unlike `_expire_open_lobby`'s other (CANCELLED) branch, and unlike
    `_escalate_to_host`'s structurally identical no-op branch, both of which
    already route through `_clear_scanned_deadline`. This test locks the same
    predicated-clear contract onto this branch as hardening against a future
    classifier change, using a state no current producer emits — not as
    reproduction of an exploitable defect in the shipped classify/dispatch
    pipeline."""
    record = GameRecord("G1", 1, Variant.GREAT_DALMUTI, "active",
                        {"seats": ["u0", "u1"], "lobby_state": "started",
                         "host_seat": 0, "variant": "great-dalmuti"})
    scanned_deadline = pacing.Deadline(
        game_id="G1", game_version=1, awaiting_seat=0,
        reminder_due_at="2026-07-01T00:00:00Z",
        stall_due_at="2026-07-08T00:00:00Z", reminders_sent=0)
    repo = _FakeRearmRepo(record, scanned_deadline)
    sched = pacing.Scheduler(_config(), repo)  # type: ignore[arg-type]
    work = pacing.DueWork(record=record, deadline=scanned_deadline,
                          action=pacing.AutoAction.EXPIRE_LOBBY,
                          send_reminder=False)

    # Hand-built re-arm at a NEW game_version, standing in for a future
    # classifier's racing commit -- not a sequence any current producer emits.
    rearmed = pacing.Deadline(
        game_id="G1", game_version=2, awaiting_seat=0,
        reminder_due_at="2026-07-02T00:00:00Z",
        stall_due_at="2026-07-09T00:00:00Z", reminders_sent=0)
    repo.rearm(rearmed)

    sched._expire_open_lobby(work, repo)  # type: ignore[arg-type]

    assert repo.deadline == rearmed, (
        "an unpredicated clear keyed only on game_id would take the "
        "re-armed row too -- the predicated-clear contract this branch "
        "must keep if a future classifier ever reaches it"
    )


class _EscalationRepo:
    """The repository surface `_escalate_to_host` touches, recording what the
    commit carried: the stats fold is this test's subject, so the double
    captures the deltas and answers the claimed map the store's own claim
    transaction (pinned by its PostgreSQL tests) produces for them."""

    def __init__(self, record: GameRecord) -> None:
        self.record = record
        self.committed: GameRecord | None = None
        self.deltas: tuple = ()

    def commit_turn_with_stats(self, record: GameRecord,
                               expected_version: int, receipt: object,
                               audits: tuple, deadline: object = None,
                               play: object = None, deltas: tuple = (),
                               ) -> tuple[GameRecord, dict]:
        assert expected_version == self.record.version, (
            "the escalate must commit against the version it read")
        self.committed = record
        self.deltas = deltas
        claimed = ({str(delta.player_id): ("absentee_landlord",)
                    for delta in deltas
                    if "host_losses" in delta.adds})
        return record, claimed

    def clear_deadline_if_version(self, game_id: str, version: int) -> None:
        # Deliberately a no-op: the deadline clear is the expiry tests'
        # subject, and this double exists to record the stats commit alone.
        pass

    def channel_of(self, game_id: str) -> str:
        return "C1"


def test_an_escalation_folds_the_host_loss_into_its_own_commit() -> None:
    """The Absentee Landlord earns on the ESCALATION, not the claim: the
    engine refuses `claim_host` while a host is seated, so the scheduler's
    host-unset commit is the one path `host_losses` can fire on, and the
    fold rides the same `commit_turn_with_stats` transaction a routed
    commit's badges do (2026-08-22 audit). The earner is told: the unlock
    notice rides the escalation announcement."""
    from dalmuti4.contracts import Surface

    record = GameRecord("G1", 1, Variant.GREAT_DALMUTI, "active",
                        {"seats": ["u0", "u1"], "lobby_state": "started",
                         "host_seat": 0, "variant": "great-dalmuti",
                         "current_seat": 1})
    deadline = Deadline(
        game_id="G1", game_version=1, awaiting_seat=1,
        reminder_due_at="2026-07-01T00:00:00Z",
        stall_due_at="2026-07-08T00:00:00Z", reminders_sent=2)
    repo = _EscalationRepo(record)
    delivered: list = []
    sched = pacing.Scheduler(_config(), repo,  # type: ignore[arg-type]
                             view_sink=lambda views, channel: (
                                 delivered.extend(views)))
    work = pacing.DueWork(
        record=record, deadline=deadline,
        action=pacing.AutoAction.ESCALATE_TO_HOST, send_reminder=False)

    sched._escalate_to_host(work, repo, "2026-07-09T00:00:00Z")

    assert repo.committed is not None and (
        repo.committed.state["host_seat"] is None), (
        "the escalate still unsets the host seat")
    host_loss = next(d for d in repo.deltas if d.player_id == "u0")
    assert host_loss.adds["host_losses"] == 1
    assert [d.player_id for d in repo.deltas] == ["u0"], (
        "the non-host seat is credited nothing")
    assert any(v.surface is Surface.RULES and v.audience_id == "u0"
               for v in delivered), (
        f"the earner's unlock notice rides the announcement: {delivered!r}")


def test_an_open_lobby_before_the_threshold_is_left_alone() -> None:
    from dalmuti4.contracts import GameRecord

    record = GameRecord("G1", 1, Variant.GREAT_DALMUTI, "lobby",
                        {"seats": ["u0", "u1"], "lobby_state": "open",
                         "host_seat": 0, "variant": "great_dalmuti"})
    deadline = Deadline(
        game_id="G1", game_version=1, awaiting_seat=0,
        reminder_due_at="2026-07-01T00:00:00Z",
        stall_due_at="2026-07-08T00:00:00Z", reminders_sent=0)
    assert pacing.classify_due_action(
        record, deadline,
        now="2026-07-02T00:00:00Z") is pacing.AutoAction.NONE


def test_an_open_lobby_is_owed_no_reminder_before_it_expires() -> None:
    """An open lobby awaits no turn, so it must never be nudged as if it did.

    `classify_due_action` returning NONE (asserted directly above) is only half
    the story: `scan_due` ALSO owes work when `reminder_due` fires, and
    `next_deadline` used to compute `reminder_due_at` unconditionally as
    `now + reminder_interval_hours` while overriding only `stall_at` and
    `awaiting_seat` for a lobby. So 24h into a 7-day lobby, scan_due set
    `send_reminder=True`, and `_send_reminder` guards only on
    `awaiting_seat is not None` -- which for a lobby is `host_seat`. The host
    privately received a rendered "Your turn:" turn prompt, with no buttons, for
    a game that had not started.

    Asserted end to end from `next_deadline`, because the defect was that the
    two functions disagreed about what a lobby's deadline means.
    """
    from dalmuti4.contracts import GameRecord

    config = _config()
    record = GameRecord("G1", 1, Variant.GREAT_DALMUTI, "lobby",
                        {"seats": ["u0", "u1"], "lobby_state": "open",
                         "host_seat": 0, "variant": "great_dalmuti"})
    opened_at = "2026-07-01T00:00:00Z"
    deadline = pacing.next_deadline(record, opened_at, config)

    assert deadline.reminder_due_at == deadline.stall_due_at, (
        "an open lobby's reminder clock must not run ahead of its expiry -- "
        "there is no awaited turn to remind anyone about"
    )
    # A day in: past the 24h reminder interval, nowhere near the 7-day expiry.
    for hours_in in (24, 48, 24 * 6):
        now = _plus_hours(opened_at, hours_in)
        work = pacing.scan_due((record,), (deadline,), now)
        assert work == (), (
            f"{hours_in}h into an open lobby the scheduler owes nothing, got "
            f"{work!r}"
        )
    # At expiry the lobby is still auto-cancelled: this must not mute that.
    expired = _plus_hours(opened_at, 24 * 7)
    work = pacing.scan_due((record,), (deadline,), expired)
    assert [w.action for w in work] == [pacing.AutoAction.EXPIRE_LOBBY]
    assert work[0].send_reminder is False


def test_deadline_awaited_states_share_one_reconciliation_predicate() -> None:
    """Turns, declaration, taxation, and lobby expiry all require pacing."""
    awaited = (
        GameRecord("turn", 1, Variant.GREAT_DALMUTI, "active",
                   {"current_seat": 0}),
        GameRecord("declaration", 1, Variant.GREAT_DALMUTI, "active",
                   {"current_seat": None,
                    "revolution": {"window": "open", "seat": "1"}}),
        GameRecord("taxation", 1, Variant.GREAT_DALMUTI, "active",
                   {"current_seat": None, "taxation_window": {"1": 1}}),
        GameRecord("lobby", 1, Variant.GREAT_DALMUTI, "lobby",
                   {"current_seat": None, "lobby_state": "open",
                    "host_seat": 0}),
    )
    for record in awaited:
        assert pacing.awaits_deadline(record), record.game_id
    assert not pacing.awaits_deadline(GameRecord(
        "inert", 1, Variant.GREAT_DALMUTI, "active", {"current_seat": None}))


def test_future_version_mismatch_is_immediate_repair_work() -> None:
    """Clock due-ness cannot hide a row measured against another version."""
    record = GameRecord(
        "G1", 2, Variant.GREAT_DALMUTI, "active",
        {"seats": ["p0", "p1"], "current_seat": 1,
         "trick_state": "trick_live"})
    deadline = Deadline(
        "G1", 1, awaiting_seat=0,
        reminder_due_at="2026-09-01T00:00:00Z",
        stall_due_at="2026-09-02T00:00:00Z", reminders_sent=3)

    work = pacing.scan_due(
        (record,), (deadline,), "2026-08-10T00:00:00Z")

    assert len(work) == 1
    assert work[0].action is pacing.AutoAction.NONE
    assert work[0].send_reminder is False


def _plus_hours(instant: str, hours: int) -> str:
    from datetime import timedelta

    return pacing.format_absolute(
        pacing.parse_absolute(instant) + timedelta(hours=hours))


# --- DB-gated: a created-and-abandoned lobby expires on its own -------------


@DB
def test_a_created_and_never_touched_lobby_expires_on_its_own(
        postgres: object) -> None:
    """req~dom.dalmuti4.lobby~1's auto-cancel obstacle in its most literal
    form: a host opens a lobby and abandons it before anyone else ever joins
    or leaves. Before this fix, `create` wrote no deadline at all — route()'s
    general commit path (which writes a deadline for any open lobby) is never
    reached by `create`, which returns early via `repo.create_game` — so a
    solo, untouched lobby got no deadline, nothing ever came due, and the
    auto-cancel obstacle was unreachable for exactly the case it names."""
    import itertools

    from support import game_driver as gd

    # Called for its side effects — it pins the deal seed, seeds the
    # installation, and binds the repository route() commits through. The
    # returned repo is unused here because this test reads through `postgres`
    # directly.
    gd.setup_repo(postgres)
    events = itertools.count()
    created = c.route(
        gd.cmd("create", "p0", events, variant="great-dalmuti",
              workspace_id="W1"),
        now="2026-07-01T00:00:00Z")
    assert created.denial is None, created.denial
    game_id = postgres.load_by_channel("C1").game_id  # type: ignore[attr-defined]

    deadline = postgres.load_deadline(game_id)  # type: ignore[attr-defined]
    assert deadline is not None, (
        "a freshly created, untouched lobby now gets a deadline immediately")
    assert deadline.awaiting_seat == 0, "the deadline names the host (creator)"
    assert deadline.stall_due_at == "2026-07-08T00:00:00Z"  # now + 7 days (D-003)

    sched = pacing.Scheduler(postgres.config, postgres)  # type: ignore[attr-defined]
    work = sched.tick_once("2026-07-09T00:00:00Z")

    assert len(work) == 1 and work[0].action is pacing.AutoAction.EXPIRE_LOBBY
    expired = postgres.load_game(game_id)  # type: ignore[attr-defined]
    assert expired.status == "cancelled"
    assert expired.state["lobby_state"] == "cancelled"
    assert expired.state["host_seat"] is None
    assert postgres.load_deadline(game_id) is None  # type: ignore[attr-defined]


def test_boot_reconciles_live_games_the_scan_cannot_see() -> None:
    """A live game without a `deadlines` row is invisible to every tick.

    `games_with_due_deadlines` inner-JOINs `deadlines`, and every current
    write path folds a deadline into its commit — so a rowless live game is
    an upgraded database whose rows predate a deadline-writing fix (this
    file's own lobby-expiry test records the created-untouched-lobby instance
    of the class). The boot reconciler derives each one a fresh deadline;
    a game whose state awaits nothing is left rowless on purpose, and one
    malformed row skips with a log line rather than refusing the boot.
    """
    from dalmuti4 import app as app_module
    from dalmuti4.contracts import GameRecord, Variant

    awaiting = GameRecord("G-await", 3, Variant.GREAT_DALMUTI, "active", {
        "seats": ["p0", "p1"], "current_seat": 1, "trick_state": "trick_live"})
    inert = GameRecord("G-inert", 3, Variant.GREAT_DALMUTI, "active", {
        "seats": ["p0", "p1"], "current_seat": None,
        "trick_state": "round_done"})
    corrupt = GameRecord("G-corrupt", 3, Variant.GREAT_DALMUTI, "active",
                         {"seats": None, "current_seat": 0})

    class _RowlessRepo:
        def __init__(self) -> None:
            self.config = _config()
            self.upserts: list[Deadline] = []

        def live_games_missing_deadlines(self):
            # The corrupt row FIRST, so the loop's per-game fault handling is
            # what the awaiting game's success proves.
            return (corrupt, awaiting, inert)

        def insert_deadline_if_missing(self,
                                       deadline: Deadline) -> bool:
            # Mirrors the real store's ON CONFLICT DO NOTHING: a racing
            # commit's own fused row wins and the reconciler counts nothing.
            if deadline.game_id == "G-corrupt":
                raise RuntimeError("legacy state the seeder cannot price")
            self.upserts.append(deadline)
            return True

    repo = _RowlessRepo()
    reconciled = app_module._reconcile_missing_deadlines(
        repo, "2026-08-10T00:00:00Z")

    assert reconciled == 1
    assert [d.game_id for d in repo.upserts] == ["G-await"], (
        "exactly the awaiting game is reconciled; the inert one stays "
        "rowless and the corrupt one is skipped, not fatal")
    written = repo.upserts[0]
    assert written.awaiting_seat == 1
    assert written.game_version == 3
    assert written.reminder_due_at == "2026-08-11T00:00:00Z", (
        "the fresh clocks run from the reconcile instant")
