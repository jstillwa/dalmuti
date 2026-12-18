"""Gate for dom.dalmuti4.reminders.

Verify method: policy laws.

# oft: test -> req~dom.dalmuti4.reminders~1
"""

from __future__ import annotations

import json
import os

import pytest

from dalmuti4.contracts import (
    AppConfig, Deadline, GameRecord, Surface, Variant,
)
from dalmuti4 import commands as c
from dalmuti4 import pacing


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


def _deadline(reminders_sent: int, reminder_due_at: str,
             game_version: int = 4) -> Deadline:
    return Deadline(
        game_id="G1", game_version=game_version, awaiting_seat=1,
        reminder_due_at=reminder_due_at, stall_due_at="2026-08-01T00:00:00Z",
        reminders_sent=reminders_sent,
    )


def _record(current_seat: int | None = 1, version: int = 4) -> GameRecord:
    return GameRecord(
        game_id="G1", version=version, variant=Variant.GREAT_DALMUTI,
        status="active",
        state={"seats": ["p0", "p1"], "current_seat": current_seat,
               "trick_state": "trick_live"},
    )


def _window_record(version: int = 4) -> GameRecord:
    """A round PAUSED on GD-018's taxation returns.

    Cards dealt, nobody holding the turn, two of the four seats still owing a
    freely-chosen card. This is the shape whose pacing differs from a turn's.
    """
    return GameRecord(
        game_id="G1", version=version, variant=Variant.GREAT_DALMUTI,
        status="active",
        state={"seats": ["p0", "p1", "p2", "p3"], "current_seat": None,
               "trick_state": "trick_open",
               "taxation_window": {"0": 2, "3": 1}},
    )


def test_at_most_one_reminder_per_player_per_interval() -> None:
    """Evaluating the policy repeatedly within one interval yields one
    reminder.
    """
    now = "2026-07-22T00:00:00Z"
    owed = _deadline(reminders_sent=0, reminder_due_at=now)
    # A reminder is owed once the stored due time is reached, and re-checking
    # the same stored state at the same instant agrees (pure, no side effect).
    assert pacing.reminder_due(owed, now) is True
    assert pacing.reminder_due(owed, now) is True
    # Once the caller records that reminder as sent and advances the stored
    # due time to the next interval, evaluating again at the same instant no
    # longer finds one owed — two evaluations "within one interval" therefore
    # yield exactly one reminder, not two.
    advanced = _deadline(reminders_sent=1, reminder_due_at="2026-07-23T00:00:00Z")
    assert pacing.reminder_due(advanced, now) is False


def test_taking_the_action_stops_reminders() -> None:
    """Once the awaited action is taken no further reminder is owed.
    """
    config = _config()
    now = "2026-07-22T12:00:00Z"
    # A stale deadline for the seat that just acted would still read as due...
    stale = _deadline(reminders_sent=1, reminder_due_at="2026-07-20T00:00:00Z")
    assert pacing.reminder_due(stale, now) is True
    # ...but the awaited action being taken produces a fresh deadline for the
    # new awaiting condition, with its own future-dated reminder clock and no
    # reminders sent against it yet, so nothing is owed right away.
    fresh = pacing.next_deadline(_record(current_seat=0), now, config)
    assert fresh.reminders_sent == 0
    assert pacing.reminder_due(fresh, now) is False


def test_escalation_happens_only_at_the_second_interval() -> None:
    """The public mention comes at the second interval, and there is no
    third.
    """
    first_due = "2026-07-22T00:00:00Z"
    second_due = "2026-07-23T00:00:00Z"  # first_due + reminder_interval_hours

    before_first = _deadline(reminders_sent=0, reminder_due_at=first_due)
    assert pacing.reminder_due(before_first, "2026-07-21T23:00:00Z") is False
    # First interval elapses: the private nudge (reminder #1) is owed.
    assert pacing.reminder_due(before_first, first_due) is True

    # The private nudge was sent; the caller advanced the clock to the second
    # interval boundary. Nothing is owed again until that boundary passes.
    after_first = _deadline(reminders_sent=1, reminder_due_at=second_due)
    assert pacing.reminder_due(after_first, first_due) is False
    assert pacing.reminder_due(after_first, second_due) is True

    # The public mention was sent: there is no third reminder, regardless of
    # how much later `now` is.
    after_second = _deadline(reminders_sent=2, reminder_due_at=second_due)
    assert pacing.reminder_due(after_second, "2099-01-01T00:00:00Z") is False


def test_next_deadline_degrades_on_a_malformed_revolution_window() -> None:
    """A persisted window that names no usable seat leaves `awaiting_seat`
    None instead of raising.

    `next_deadline` reaches for `int(window["seat"])` whenever it finds no
    `current_seat` and the window reads open. It runs inside `commands.route`
    BEFORE `commit_turn`, so a raise here 500s the command and commits
    nothing — the turn the player just took would be lost, not merely
    undelivered. `engine.game.revolution_window` is what makes that
    impossible: it rejects a seat-less window whole, so the `== "open"` branch
    is never entered with a seat that cannot be parsed.
    """
    config = _config()
    now = "2026-07-22T00:00:00Z"
    for window, why in [({"window": "open"}, "open, but naming no seat"),
                        ({"seat": "x", "window": "open"}, "non-numeric seat"),
                        ({"seat": "²", "window": "open"}, "isdigit-not-decimal"),
                        ("open", "value is not a dict")]:
        record = _record(current_seat=None)
        record.state["revolution"] = window

        deadline = pacing.next_deadline(record, now, config)

        assert deadline.awaiting_seat is None, (
            f"{why}: with no seat to await, the deadline must name none; "
            f"got {deadline.awaiting_seat!r}")
        # The rest of the deadline is still computed, so the game keeps its
        # stall clock rather than dropping out of the scheduler entirely.
        assert deadline.reminder_due_at == "2026-07-23T00:00:00Z", why
        assert deadline.stall_due_at == "2026-07-24T00:00:00Z", why

    # A WELL-FORMED open window still names its holder, so the guard above
    # cannot be passing by rejecting every window.
    record = _record(current_seat=None)
    record.state["revolution"] = {"seat": "1", "window": "open"}
    assert pacing.next_deadline(record, now, config).awaiting_seat == 1, (
        "a usable window must still hand the holder to the scheduler, or the "
        "paused round would never be reminded or auto-declined")


def test_next_deadline_computes_absolute_times_from_config() -> None:
    """The persisted deadline's reminder and stall times are computed from
    `now` plus the configured hours, as absolute ISO-8601 UTC times — never
    from elapsed ticks.
    """
    config = _config(reminder_interval_hours=24, stall_threshold_hours=48)
    record = _record(current_seat=1, version=7)
    now = "2026-07-22T00:00:00Z"
    deadline = pacing.next_deadline(record, now, config)
    assert deadline.game_id == "G1"
    assert deadline.game_version == 7
    assert deadline.awaiting_seat == 1
    assert deadline.reminder_due_at == "2026-07-23T00:00:00Z"
    assert deadline.stall_due_at == "2026-07-24T00:00:00Z"
    assert deadline.reminders_sent == 0
    # D-003 used to be checked here as "the stall threshold is strictly less
    # than the host-takeover threshold". That relationship is gone with the
    # knob: `host_takeover_hours` was parsed, validated against this very
    # inequality, and then read by nothing — external review (codex P1 /
    # kimi K-02) found it had no consumer anywhere in `src/`. Host escalation
    # fires at the stall threshold itself, which `classify_due_action` decides
    # and `test_gate_dom_stall_handling` pins; there was never a second clock.
    # Asserting an inequality between one live value and one dead one told us
    # nothing, so what remains is the live fact: the reminder lands before the
    # stall threshold it precedes.
    assert config.reminder_interval_hours < config.stall_threshold_hours


def test_a_taxation_window_paces_on_its_own_faster_pair() -> None:
    """A round paused on the returns runs on the WINDOW clocks, not the turn's.

    The two waits are not the same wait. A turn waits on ONE player who owes a
    considered play — which cards to spend is the whole game, and hurrying it
    is hurrying the decision the player came to make. A window waits on
    SEVERAL, each owing a card they already hold, and until the last of them
    answers nobody at the table can act at all. Borrowing the turn pair priced
    the cheaper answer at the longer wait and let one absent chooser hold four
    players for two days.
    """
    config = _config(taxation_reminder_interval_hours=4,
                     taxation_stall_threshold_hours=24)
    deadline = pacing.next_deadline(_window_record(), "2026-07-22T00:00:00Z",
                                    config)

    assert deadline.reminder_due_at == "2026-07-22T04:00:00Z"
    assert deadline.stall_due_at == "2026-07-23T00:00:00Z"
    assert deadline.awaiting_seat is None, (
        "a window awaits several seats, so no single one is 'the' awaited one")
    assert deadline.reminders_sent == 0


def test_the_window_pacing_leaves_the_turn_and_lobby_clocks_alone() -> None:
    """A turn deadline and a lobby's are computed exactly as before.

    The window pair is set here to hours nothing else in this config uses, so
    a discriminator that fired too widely would show up as a wrong number
    rather than as a coincidence.
    """
    config = _config(reminder_interval_hours=24, stall_threshold_hours=48,
                     taxation_reminder_interval_hours=1,
                     taxation_stall_threshold_hours=2)
    now = "2026-07-22T00:00:00Z"

    turn = pacing.next_deadline(_record(current_seat=1), now, config)
    assert turn.reminder_due_at == "2026-07-23T00:00:00Z"
    assert turn.stall_due_at == "2026-07-24T00:00:00Z"

    lobby = _record(current_seat=None)
    lobby.state["lobby_state"] = "open"
    lobby.state["host_seat"] = 0
    open_lobby = pacing.next_deadline(lobby, now, config)
    assert open_lobby.stall_due_at == "2026-07-29T00:00:00Z", (
        "an open lobby still expires on lobby_expiry_days")
    assert open_lobby.reminder_due_at == open_lobby.stall_due_at, (
        "and still gets no reminder before that expiry")


# --- scheduler-loop case: a reminder is emitted before the stall threshold ---


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives the real Scheduler dispatch against PostgreSQL (D-002)",
)
def test_scheduler_bumps_the_reminder_before_the_stall_threshold(
        postgres: object) -> None:
    """A game past its reminder time but before its stall time gets a reminder,
    not an auto-action: the tick bumps reminders_sent and pushes reminder_due_at
    one interval on, and leaves the game state (and version) untouched."""
    c.bind_repository(postgres)  # type: ignore[arg-type]
    state = {
        "variant": "great-dalmuti", "seats": ["p0", "p1"], "current_seat": 1,
        "trick_state": "trick_live", "host_seat": 0, "lobby_state": "started",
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
        # reminder_due_at has passed; stall_due_at is still in the future.
        conn.execute(
            "INSERT INTO deadlines (game_id, game_version, awaiting_seat, "
            "reminder_due_at, stall_due_at, reminders_sent) VALUES "
            "('G1', 1, 1, '2026-07-20T00:00:00Z', '2026-08-01T00:00:00Z', 0)"
        )
    sched = pacing.Scheduler(postgres.config, postgres)  # type: ignore[attr-defined]

    work = sched.tick_once("2026-07-21T00:00:00Z")

    assert len(work) == 1
    assert work[0].action is pacing.AutoAction.NONE, "no auto-action before stall"
    assert work[0].send_reminder is True
    bumped = postgres.load_deadline("G1")  # type: ignore[attr-defined]
    assert bumped is not None
    assert bumped.reminders_sent == 1, "the reminder was recorded as sent"
    assert bumped.reminder_due_at == "2026-07-21T00:00:00Z", (
        "reminder_due_at advances one interval (+24h) from the prior due time"
    )
    assert postgres.load_game("G1").version == 1, (  # type: ignore[attr-defined]
        "a reminder touches only the deadline, never the game"
    )



@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives the real Scheduler settle against PostgreSQL (D-002)",
)
def test_a_defaulted_settle_folds_the_exchange_counters(postgres: object) -> None:
    """The scheduler's taxation default is a committed card exchange, so its
    badge facts fold in the same transaction (codex F47-03): the exchange
    counters land in player_stats for the seats whose cards moved, and the
    chooser badge stays out — nobody chose (the counting rule
    test_a_settled_exchange_credits_tribute_up_and_charges_it_down and
    test_a_chosen_exchange_credits_the_choice_only_to_the_chooser name)."""
    c.bind_repository(postgres)  # type: ignore[arg-type]
    from test_gate_dom_stall_handling import _paused_taxation_record
    paused = _paused_taxation_record()
    state = dict(paused.state)
    state["channel_id"] = "C1"
    seats = list(state["seats"])
    with postgres.connection() as conn:  # type: ignore[attr-defined]
        conn.execute(
            "INSERT INTO installations (installation_id, platform, workspace_id, "
            "bot_token_ref) VALUES ('I1', 'slack', 'W1', 'ref')")
        conn.execute(
            "INSERT INTO games (game_id, installation_id, channel_id, variant, "
            "status, version, state) VALUES "
            "('G1', 'I1', 'C1', 'great-dalmuti', 'active', 1, %s)",
            (json.dumps(state),))
        # stall_due_at passed: the window defaults on this tick.
        conn.execute(
            "INSERT INTO deadlines (game_id, game_version, awaiting_seat, "
            "reminder_due_at, stall_due_at, reminders_sent) VALUES "
            "('G1', 1, NULL, '2026-07-20T00:00:00Z', '2026-07-21T00:00:00Z', 0)")
    sched = pacing.Scheduler(postgres.config, postgres)  # type: ignore[attr-defined]

    work = sched.tick_once("2026-07-21T00:00:01Z")

    assert work and work[0].action is pacing.AutoAction.TAXATION_DEFAULT, (
        f"the paused window defaults on the tick: {work!r}")
    loader = postgres.load_achievement_state  # type: ignore[attr-defined]
    moved = 0
    for player in seats:
        stats, _claims = loader("I1", player)
        moved += int(stats.get("tax_received", 0)) + int(stats.get("tax_paid", 0))
    assert moved > 0, (
        "the defaulted exchange's cards moved — the counters must count them")
    for player in seats:
        stats, _claims = loader("I1", player)
        assert not stats.get("tax_choices"), (
            "nobody chose on a defaulted settle — the chooser badge stays out")


class _ReminderTickRepo:
    """The minimal repository surface a reminder tick touches, in memory."""

    def __init__(self, record: GameRecord, deadline: Deadline) -> None:
        self.record = record
        self.deadline: Deadline | None = deadline

    def games_with_due_deadlines(self, now: str) -> tuple[GameRecord, ...]:
        return (self.record,) if self.deadline is not None else ()

    def load_deadline(self, game_id: str) -> Deadline | None:
        return self.deadline

    def bump_reminder(self, deadline: Deadline) -> bool:
        # Mirrors the real store's exclusive slot claim: version-matched AND
        # the stored count still one behind the bump, so a second claimer of
        # the same slot loses.
        if self.deadline is None or \
                self.deadline.game_version != deadline.game_version or \
                self.deadline.reminders_sent != deadline.reminders_sent - 1:
            return False
        self.deadline = deadline
        return True

    def channel_of(self, game_id: str) -> str | None:
        return "C1"


def test_the_second_reminder_is_publicly_mentioned_for_an_ordinary_wait() -> None:
    """req~dom.dalmuti4.reminders~1's escalation clause, at the delivery layer.

    The predicate test above proves WHEN the second reminder is owed; this
    proves WHAT it delivers: the private re-prompt still goes to the awaited
    player, and the channel now gets the public mention naming the seat — a
    seat already public as the board's own "Turn:" line, so nothing hidden
    moves. Configured with the stall threshold past the second slot, which is
    the shape the mention exists for; the default tie is pinned separately.
    """
    config = _config(stall_threshold_hours=72)
    record = _record(current_seat=1)
    repo = _ReminderTickRepo(record, Deadline(
        game_id="G1", game_version=4, awaiting_seat=1,
        reminder_due_at="2026-07-23T00:00:00Z",
        stall_due_at="2026-07-24T00:00:00Z", reminders_sent=1))
    delivered: list[tuple[tuple, str]] = []
    reminded: list[tuple[GameRecord, int]] = []
    sched = pacing.Scheduler(
        config, repo=repo,
        reminder_sink=lambda rec, seat: reminded.append((rec, seat)),
        view_sink=lambda views, channel: delivered.append((views, channel)))

    work = sched.tick_once("2026-07-23T00:00:01Z")

    assert len(work) == 1 and work[0].send_reminder is True
    assert [seat for _r, seat in reminded] == [1], (
        "the private re-prompt still goes to the awaited player")
    public = [v for views, _c in delivered for v in views
              if v.surface is Surface.ANNOUNCEMENT]
    assert len(public) == 1, (
        "the SECOND reminder escalates to a public mention "
        "(req~dom.dalmuti4.reminders~1); the private nudge alone is the "
        "FIRST interval's shape")
    assert "p1" in (public[0].text or ""), (
        "the mention names the awaited seat — already public on the board")


def test_a_paused_round_never_gets_a_public_mention() -> None:
    """One rule for every window: no public mention on a paused round.

    A revolution window's awaited seat IS the hidden Jester holder, so a
    mention naming it would publish exactly what req~q.security~1 protects.
    The private re-prompt still flows (TURN_PROMPT is unconditionally
    private, and for a window seat it renders the declaration).
    """
    from dalmuti4.engine import game as engine_game

    config = _config(stall_threshold_hours=72)
    state = {"seats": ["p0", "p1"], "current_seat": None,
             "trick_state": "trick_open",
             engine_game.REVOLUTION_STATE_KEY: {"window": "open", "seat": "1"}}
    record = GameRecord(game_id="G1", version=4,
                        variant=Variant.GREAT_DALMUTI, status="active",
                        state=state)
    assert engine_game.revolution_window_is_open(state), "premise: paused"
    repo = _ReminderTickRepo(record, Deadline(
        game_id="G1", game_version=4, awaiting_seat=1,
        reminder_due_at="2026-07-23T00:00:00Z",
        stall_due_at="2026-07-24T00:00:00Z", reminders_sent=1))
    delivered: list[tuple[tuple, str]] = []
    reminded: list[tuple[GameRecord, int]] = []
    sched = pacing.Scheduler(
        config, repo=repo,
        reminder_sink=lambda rec, seat: reminded.append((rec, seat)),
        view_sink=lambda views, channel: delivered.append((views, channel)))

    sched.tick_once("2026-07-23T00:00:01Z")

    assert [seat for _r, seat in reminded] == [1], (
        "the holder still gets the private re-prompt")
    public = [v for views, _c in delivered for v in views]
    assert public == [], (
        f"a paused round must get no public mention — the awaited seat is "
        f"the hidden holder; got {[(v.surface, v.text) for v in public]}")


def test_the_default_tie_supersedes_the_mention_with_the_auto_action() -> None:
    """At D-003's default cadence the second slot IS the stall threshold, and
    the auto-action supersedes the reminder (D-027): the mention never fires
    there, and the auto-action's own public announcement is the escalation
    delivered at that instant — the same public fact, once.
    """
    record = _record(current_seat=1)
    # At the default cadence (24h reminder, 48h stall) the second reminder slot
    # lands exactly on the stall threshold, so the row carries one instant for
    # both — the tie under test, and all the scan reads.
    second_slot = "2026-07-24T00:00:00Z"
    deadline = Deadline(
        game_id="G1", game_version=4, awaiting_seat=1,
        reminder_due_at=second_slot, stall_due_at=second_slot,
        reminders_sent=1)

    work = pacing.scan_due((record,), (deadline,), "2026-07-24T00:00:01Z")

    assert len(work) == 1
    assert work[0].action is not pacing.AutoAction.NONE, (
        "at the tie the stall classification wins")
    assert work[0].send_reminder is False, (
        "the superseded second reminder must not also fire (D-027)")


def test_a_taxation_window_reminder_reissues_the_pickers_privately() -> None:
    """A window wait's reminder must deliver, not just consume the slot.

    A taxation window awaits several seats and no single one, so its deadline
    carries `awaiting_seat=None` — and the single-seat reminder sink used to
    be the only delivery path, so the tick bumped `reminders_sent` while
    sending nothing: an absent chooser got the initial prompt and then
    silence until the default settled, with the configured reminder interval
    consumed invisibly. Each still-owing seat now gets its private picker
    re-issued (D-027: window waits keep their private re-prompts), and
    nothing public is posted — which seats owe is visible on the board, but
    the mention rule stays uniform for every paused round.
    """
    config = _config(stall_threshold_hours=72)
    record = _window_record()
    repo = _ReminderTickRepo(record, Deadline(
        game_id="G1", game_version=4, awaiting_seat=None,
        reminder_due_at="2026-07-23T00:00:00Z",
        stall_due_at="2026-07-24T00:00:00Z", reminders_sent=0))
    delivered: list[tuple[tuple, str]] = []
    reminded: list[tuple[GameRecord, int]] = []
    sched = pacing.Scheduler(
        config, repo=repo,
        reminder_sink=lambda rec, seat: reminded.append((rec, seat)),
        view_sink=lambda views, channel: delivered.append((views, channel)))

    sched.tick_once("2026-07-23T00:00:01Z")

    assert repo.deadline is not None and repo.deadline.reminders_sent == 1, (
        "the reminder slot is consumed exactly once")
    assert reminded == [], (
        "no single seat is 'the' awaited one; the per-seat sink stays idle")
    prompts = [v for views, _c in delivered for v in views]
    assert {v.surface for v in prompts} == {Surface.TURN_PROMPT}, (
        f"each owing seat gets its private picker and nothing public; got "
        f"{[(v.surface, v.audience_id) for v in prompts]}")
    assert sorted(v.audience_id for v in prompts) == ["p0", "p3"], (
        "exactly the still-owing seats are re-prompted")


def test_a_window_reminder_reaches_the_owing_seats_at_the_window_mark() -> None:
    """The branch above, on the clock that now fires it.

    Same delivery a window reminder always owed; what moved is WHEN. The
    deadline here is computed by `next_deadline` rather than written out, so
    the mark under test is the one production would actually stamp on the row.
    """
    config = _config(taxation_reminder_interval_hours=4,
                     taxation_stall_threshold_hours=24)
    record = _window_record()
    repo = _ReminderTickRepo(
        record, pacing.next_deadline(record, "2026-07-22T00:00:00Z", config))
    delivered: list[tuple[tuple, str]] = []
    reminded: list[tuple[GameRecord, int]] = []
    sched = pacing.Scheduler(
        config, repo=repo,
        reminder_sink=lambda rec, seat: reminded.append((rec, seat)),
        view_sink=lambda views, channel: delivered.append((views, channel)))

    sched.tick_once("2026-07-22T04:00:01Z")

    assert reminded == [], (
        "no single seat is 'the' awaited one; the per-seat sink stays idle")
    prompts = [v for views, _c in delivered for v in views]
    assert {v.surface for v in prompts} == {Surface.TURN_PROMPT}, (
        f"each owing seat gets its private picker and nothing public; got "
        f"{[(v.surface, v.audience_id) for v in prompts]}")
    assert sorted(v.audience_id for v in prompts) == ["p0", "p3"], (
        "exactly the still-owing seats are re-prompted")


def test_a_window_reminder_bumps_by_the_window_interval() -> None:
    """The reminder clock advances one WINDOW interval, not one turn interval.

    The bump is what makes `reminder_due` monotone, and it decides when the
    next nudge lands. Advancing a window row by the turn interval puts that
    nudge at 24h — the window's own stall threshold — where
    `classify_due_action`'s settlement supersedes it, so a window would get
    exactly one reminder however long it sat.
    """
    config = _config(taxation_reminder_interval_hours=4,
                     taxation_stall_threshold_hours=24)
    record = _window_record()
    repo = _ReminderTickRepo(
        record, pacing.next_deadline(record, "2026-07-22T00:00:00Z", config))
    sched = pacing.Scheduler(config, repo=repo,
                             view_sink=lambda views, channel: None)

    sched.tick_once("2026-07-22T04:00:01Z")

    assert repo.deadline is not None and repo.deadline.reminders_sent == 1, (
        "the reminder slot is consumed exactly once")
    assert repo.deadline.reminder_due_at == "2026-07-22T08:00:00Z", (
        "the second window nudge is one window interval on")
    assert repo.deadline.stall_due_at == "2026-07-23T00:00:00Z", (
        "a bump carries the stall threshold verbatim — it derives nothing")


def test_a_turn_reminder_still_bumps_by_the_turn_interval() -> None:
    """The other side of the bump: an ordinary turn's clock is untouched."""
    config = _config(reminder_interval_hours=24, stall_threshold_hours=72,
                     taxation_reminder_interval_hours=4,
                     taxation_stall_threshold_hours=24)
    repo = _ReminderTickRepo(_record(current_seat=1), Deadline(
        game_id="G1", game_version=4, awaiting_seat=1,
        reminder_due_at="2026-07-23T00:00:00Z",
        stall_due_at="2026-07-25T00:00:00Z", reminders_sent=0))
    sched = pacing.Scheduler(config, repo=repo,
                             reminder_sink=lambda rec, seat: None,
                             view_sink=lambda views, channel: None)

    sched.tick_once("2026-07-23T00:00:01Z")

    assert repo.deadline is not None
    assert repo.deadline.reminder_due_at == "2026-07-24T00:00:00Z"


def test_a_commit_landing_after_the_bump_suppresses_the_reminder() -> None:
    """The post-bump window must not deliver a stale-signed prompt.

    The bump's version guard closes the race BEFORE it; this pins the window
    AFTER it: a commit by exactly the awaited seat can land between the bump
    and the platform call — reminders fire on the seat most likely to act —
    and a prompt rendered from the scan snapshot would sign the old version
    into every Mattermost button: dead controls, refused `stale_capability`
    on the first press. Delivery now reloads the game after a winning bump
    and goes silent when the version moved or the game ended; the advancing
    commit prompts the seat it awaits itself, so the player loses nothing.
    """
    config = _config(stall_threshold_hours=72)

    class _RacingRepo(_ReminderTickRepo):
        def __init__(self, scanned: GameRecord, live: GameRecord,
                     deadline: Deadline) -> None:
            super().__init__(scanned, deadline)
            self.live = live

        def load_game(self, game_id: str) -> GameRecord | None:
            return self.live

    scanned = _record(current_seat=1, version=4)
    deadline = Deadline(
        game_id="G1", game_version=4, awaiting_seat=1,
        reminder_due_at="2026-07-23T00:00:00Z",
        stall_due_at="2026-07-24T00:00:00Z", reminders_sent=0)

    # Cell 1: the game ADVANCED after the bump — nothing is delivered.
    advanced = _record(current_seat=0, version=5)
    repo = _RacingRepo(scanned, advanced, deadline)
    delivered: list = []
    reminded: list = []
    sched = pacing.Scheduler(
        config, repo=repo,
        reminder_sink=lambda rec, seat: reminded.append((rec, seat)),
        view_sink=lambda views, channel: delivered.append((views, channel)))
    sched.tick_once("2026-07-23T00:00:01Z")
    assert repo.deadline is not None and repo.deadline.reminders_sent == 1, (
        "the slot stays consumed — the winning bump is durable either way")
    assert reminded == [] and delivered == [], (
        "a reminder for a version the game has left must be suppressed")

    # Cell 2: the game ENDED after the bump — same suppression.
    cancelled = GameRecord("G1", 4, Variant.GREAT_DALMUTI, "cancelled",
                           dict(scanned.state))
    repo2 = _RacingRepo(scanned, cancelled, Deadline(
        game_id="G1", game_version=4, awaiting_seat=1,
        reminder_due_at="2026-07-23T00:00:00Z",
        stall_due_at="2026-07-24T00:00:00Z", reminders_sent=0))
    reminded2: list = []
    sched2 = pacing.Scheduler(
        config, repo=repo2,
        reminder_sink=lambda rec, seat: reminded2.append((rec, seat)))
    sched2.tick_once("2026-07-23T00:00:01Z")
    assert reminded2 == [], "no nudge for a game that has ended"


def test_two_scans_of_one_due_slot_deliver_one_reminder() -> None:
    """The bump is an exclusive claim, not a same-turn check.

    Two overlapping ticks (or two replicas) can scan the same due row and
    build identical +1 bumps; a version-only guard let BOTH claim the slot
    and both deliver — duplicate private DMs for one reminder interval. The
    stored count must still be one behind the bump for a claim to win, so
    the second dispatch's bump writes nothing and it stays silent.
    """
    config = _config(stall_threshold_hours=72)
    record = _record(current_seat=1, version=4)
    scanned = Deadline(
        game_id="G1", game_version=4, awaiting_seat=1,
        reminder_due_at="2026-07-23T00:00:00Z",
        stall_due_at="2026-07-24T00:00:00Z", reminders_sent=0)
    repo = _ReminderTickRepo(record, scanned)
    reminded: list = []
    sched = pacing.Scheduler(
        config, repo=repo,
        reminder_sink=lambda rec, seat: reminded.append((rec, seat)))

    # Both dispatches carry the SAME pre-bump snapshot, exactly as two
    # overlapping scans of one due row would.
    work = pacing.DueWork(record=record, deadline=scanned,
                          action=pacing.AutoAction.NONE, send_reminder=True)
    sched._send_reminder(work, repo)
    sched._send_reminder(work, repo)

    assert len(reminded) == 1, (
        f"one due slot must produce one reminder; got {len(reminded)}")
    assert repo.deadline is not None and repo.deadline.reminders_sent == 1


def test_the_public_mention_is_suppressed_when_the_seat_took_the_turn_mid_race(
) -> None:
    """The mention re-validates the seat against the live table: the awaited
    seat's commit can land between the reminder sink's discard and the
    mention leg, and a mention posted from the pre-race record would name a
    taken turn as still waiting and claim a reminder was sent that was
    discarded (review v34, kimi#2)."""
    config = _config(stall_threshold_hours=72)
    record = _record(current_seat=1)
    from dataclasses import replace as _replace
    advanced = _replace(record, version=5, state={
        **record.state, "current_seat": 2})
    repo = _ReminderTickRepo(advanced, Deadline(
        game_id="G1", game_version=4, awaiting_seat=1,
        reminder_due_at="2026-07-23T00:00:00Z",
        stall_due_at="2026-07-24T00:00:00Z", reminders_sent=1))
    delivered: list[tuple[tuple, str]] = []
    sched = pacing.Scheduler(
        config, repo=repo,
        reminder_sink=lambda rec, seat: None,  # the sink delivered/discard
        view_sink=lambda views, channel: delivered.append((views, channel)))

    sched.tick_once("2026-07-23T00:00:01Z")

    mentions = [v for views, _c in delivered for v in views
                if v.surface is Surface.ANNOUNCEMENT]
    assert mentions == [], (
        "the table no longer awaits the seat: no mention may name a taken "
        "turn as waiting")


def test_the_public_mention_is_suppressed_when_the_seat_stayed_on_turn(
) -> None:
    """The mention re-validates the VERSION, not just the seat: the seat
    check alone misses the same-seat commit shapes, where under auto-pass
    the awaited seat plays, wins the trick, and leads again — `status` and
    `current_seat` are unchanged while the version moves, so the mention
    may fire only at the version the reminder described (review v35)."""
    config = _config(stall_threshold_hours=72)
    from dataclasses import replace as _replace
    scanned = _record(current_seat=1, version=4)
    # The trick folded inside one commit: the awaited seat won it and leads
    # again — same seat, new version.
    stayed = _replace(scanned, version=5)

    class _SameSeatCommitRepo(_ReminderTickRepo):
        """load_game answers the pre-commit row, then the post-commit one:
        the awaited seat's commit landing between the reminder sink's read
        and the mention leg's re-read."""

        def __init__(self, scanned: GameRecord, post: GameRecord,
                     deadline: Deadline) -> None:
            super().__init__(scanned, deadline)
            self._post = post
            self._second_read = False

        def load_game(self, game_id: str) -> GameRecord | None:
            if self._second_read:
                return self._post
            self._second_read = True
            return self.record

    repo = _SameSeatCommitRepo(scanned, stayed, _deadline(
        reminders_sent=1, reminder_due_at="2026-07-23T00:00:00Z"))
    delivered: list[tuple[tuple, str]] = []
    reminded: list = []
    sched = pacing.Scheduler(
        config, repo=repo,
        reminder_sink=lambda rec, seat: reminded.append((rec, seat)),
        view_sink=lambda views, channel: delivered.append((views, channel)))

    sched.tick_once("2026-07-23T00:00:01Z")

    assert len(reminded) == 1, (
        "the private sink leg ran — the mention leg follows it")
    mentions = [v for views, _c in delivered for v in views
                if v.surface is Surface.ANNOUNCEMENT]
    assert mentions == [], (
        "a same-seat commit took the turn the reminder described: no "
        "mention may name it as still waiting")


def test_one_items_fault_does_not_skip_the_ticks_later_work() -> None:
    """Per-item isolation in `tick_once`: the FIRST due item's repair read
    raising (a transient datastore fault, or a deletion landing between scan
    and dispatch) delays that item alone — its deadline stays in place for
    the next tick — while the SECOND due game's reminder still fires this
    tick, instead of being skipped by a whole-tick abort."""
    config = _config(stall_threshold_hours=72)
    faulting = _record()  # G1: record v4 against a deadline stamped v3
    healthy = GameRecord(
        game_id="G2", version=4, variant=Variant.GREAT_DALMUTI,
        status="active",
        state={"seats": ["p0", "p1"], "current_seat": 1,
               "trick_state": "trick_live"})
    reminded: list[tuple[GameRecord, int]] = []

    class _TwoGameRepo(_ReminderTickRepo):
        def __init__(self) -> None:
            super().__init__(healthy, Deadline(
                game_id="G2", game_version=4, awaiting_seat=1,
                reminder_due_at="2026-07-23T00:00:00Z",
                stall_due_at="2026-07-24T00:00:00Z", reminders_sent=0))

        def games_with_due_deadlines(self, now: str) -> tuple[GameRecord, ...]:
            return (faulting, self.record)

        def load_deadline(self, game_id: str) -> Deadline | None:
            if game_id == "G1":
                # The paired-halves-disagree shape that reaches the repair
                # read: a deadline stamped one version behind the record.
                return Deadline(
                    game_id="G1", game_version=3, awaiting_seat=1,
                    reminder_due_at="2026-07-23T00:00:00Z",
                    stall_due_at="2026-07-24T00:00:00Z", reminders_sent=0)
            return self.deadline

        def load_game(self, game_id: str) -> GameRecord:
            if game_id == "G1":
                raise ConnectionError("transient datastore fault")
            return self.record

    repo = _TwoGameRepo()
    sched = pacing.Scheduler(
        config, repo=repo,
        reminder_sink=lambda rec, seat: reminded.append((rec, seat)),
        view_sink=lambda views, channel: None)

    sched.tick_once("2026-07-23T00:00:01Z")

    assert [rec.game_id for rec, _seat in reminded] == ["G2"], (
        "the faulting item's raise must not skip the healthy game's reminder")
    assert sched._last_error is not None, "the fault is recorded, not swallowed"
