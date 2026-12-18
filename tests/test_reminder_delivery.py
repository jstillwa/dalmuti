"""The scheduler delivers a turn-reminder to the awaiting player — the real
render + deliver tail the acceptance scenario names, not only the deadline
bump. One tick, one due reminder, one delivery: this file proves the tail
actually runs, not the reminder-interval cadence (that is `pacing.reminder_due`'s
own gate, `tests/test_gate_dom_reminders.py`).

# oft: test -> req~dom.dalmuti4.reminders~1
"""

from __future__ import annotations

from dalmuti4 import app as app_module
from dalmuti4 import commands
from dalmuti4.contracts import AppConfig, Deadline, GameRecord, Variant
from dalmuti4.pacing import Scheduler


def _config() -> AppConfig:
    return AppConfig(database_url="postgresql://unused/none", port=1,
                     enabled_platforms=("slack",), reminder_interval_hours=24,
                     stall_threshold_hours=48,                     lobby_expiry_days=7, scheduler_tick_seconds=300,
                     slack_signing_secret="s", slack_bot_token="t")


class _FakeRepo:
    """A repo with one game whose reminder is already due; upsert mutates it."""
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        # `hands` is what makes the render tail produce a prompt a player can
        # ACT on. Without it the awaited seat has no cards, so
        # `render_turn_prompt` enumerates no legal plays and the delivered
        # intent carries zero controls — an actionless reminder that the
        # content assertion below could not tell apart from a placeholder.
        # Keys are strings because that is how hands survive a JSON round trip
        # into the store; seat 0's three legal leads (5x1, 5x2, 9x1) stay under
        # `presentation.MAX_PROMPT_ACTIONS`, so the prompt renders play buttons
        # rather than degrading to the rank picker.
        self.record = GameRecord("g1", 5, Variant.GREAT_DALMUTI, "active",
                                 {"variant": "great-dalmuti", "seats": ["p0", "p1"],
                                  "current_seat": 0,
                                  "hands": {"0": {"5": 2, "9": 1},
                                            "1": {"6": 2, "10": 1}}})
        self.deadline = Deadline("g1", 5, awaiting_seat=0,
                                 reminder_due_at="2026-01-01T00:00:00Z",
                                 stall_due_at="2999-01-01T00:00:00Z", reminders_sent=0)
    def games_with_due_deadlines(self, now: str):
        return (self.record,)
    def load_deadline(self, game_id: str):
        return self.deadline
    def upsert_deadline(self, deadline: Deadline) -> None:
        self.deadline = deadline
    def bump_reminder(self, deadline: Deadline) -> bool:
        # The real store guards the UPDATE on `game_version`; mirror that, so a
        # bump built from a superseded scan is a no-op here too.
        if self.deadline.game_version != deadline.game_version:
            return False
        self.deadline = deadline
        return True
    def channel_of(self, game_id: str) -> str | None:
        return "C1"
    def load_game(self, game_id: str) -> GameRecord:
        return self.record


def test_reminder_delivery_runs_the_real_render_and_deliver_tail() -> None:
    """Drives app's real _deliver_reminder rather than substituting a lambda,
    so the render_view -> adapter.deliver tail actually executes.

    Asserts the delivered CONTENT, not only the count and the recipient: a
    reminder that arrives at the right player carrying nothing to act on is
    not a reminder, and count-plus-recipient alone stays green when the tail
    regresses to a placeholder or blanks the intent it just rendered. This is
    the same guard the walking skeleton keeps over the HTTP-caused prompt
    (`assert payload["text"] != "It's your turn."`), applied to the
    scheduler-caused one."""
    repo = _FakeRepo(_config())
    posted: list[dict] = []

    class _Adapter:
        def deliver(self, intent):
            posted.append({"text": intent.text, "to": intent.recipient_id,
                           "actions": intent.actions, "kind": intent.kind})
            return type("R", (), {"delivered": True, "message_ref": "1.1"})()

    sink = app_module._build_reminder_sink(repo, {"slack": _Adapter()})
    sched = Scheduler(_config(), repo=repo, reminder_sink=sink)

    sched.tick_once("2026-01-01T12:00:00Z")

    assert len(posted) == 1, "exactly one reminder rendered and delivered"
    assert posted[0]["to"] == "p0"
    assert posted[0]["kind"] == "turn_prompt"
    assert posted[0]["text"].strip(), "the reminder must carry rendered text"
    assert posted[0]["text"] != "It's your turn.", "the placeholder must be gone"
    # The awaited seat's own legal leads, rendered as controls the player can
    # click — the part of the tail that a blanked or fixed-string intent
    # silently drops while the count and the recipient still hold.
    assert posted[0]["actions"] == ("play 5:1", "play 5:2", "play 9:1"), (
        "the reminder must offer seat 0's real legal plays as controls")


def test_at_most_one_reminder_per_interval_across_two_ticks() -> None:
    """Acceptance: 'the scheduler ticks twice within [a reminder] interval ...
    [the player] receives exactly one reminder' (04_acceptance.md). Unlike
    `test_gate_dom_reminders.py`'s unit test of the pure `reminder_due`
    predicate — which hand-builds the post-first-reminder `Deadline` itself —
    this ticks the real `Scheduler` twice and lets `_send_reminder`'s own
    `repo.bump_reminder` call perform the state advance between ticks. A
    regression where `tick_once` delivered a reminder without persisting that
    bump would remind on every tick and would fail this test."""
    repo = _FakeRepo(_config())
    posted: list[dict] = []

    class _Adapter:
        def deliver(self, intent):
            posted.append({"text": intent.text, "to": intent.recipient_id})
            return type("R", (), {"delivered": True, "message_ref": "1.1"})()

    sink = app_module._build_reminder_sink(repo, {"slack": _Adapter()})
    sched = Scheduler(_config(), repo=repo, reminder_sink=sink)

    sched.tick_once("2026-01-01T12:00:00Z")
    sched.tick_once("2026-01-01T13:00:00Z")  # still inside the 24h interval

    assert len(posted) == 1, "two ticks within one interval yield one reminder"


def test_a_reminder_for_a_turn_that_already_moved_on_is_not_delivered() -> None:
    """When the guarded bump writes nothing, the nudge is not sent either.

    `_send_reminder` builds its bump from the deadline the SCAN read. If a turn
    committed in between, that deadline describes a turn that is over:
    `repo.bump_reminder`'s `game_version`-guarded UPDATE matches no row and
    reports False. Delivering anyway would DM the previously-awaited player
    "Your turn:" for a turn they no longer hold -- and would render it from the
    stale record, so the buttons would be wrong too.

    The scan-time record and deadline are at version 5; the store has moved to
    6. Nothing is delivered, and the store keeps its fresh row.
    """
    class _MovedOnRepo(_FakeRepo):
        def __init__(self, config: AppConfig) -> None:
            super().__init__(config)
            # What the store holds NOW: a turn committed after the scan.
            self.deadline = Deadline("g1", 6, awaiting_seat=1,
                                     reminder_due_at="2027-01-01T00:00:00Z",
                                     stall_due_at="2999-01-01T00:00:00Z",
                                     reminders_sent=0)
            # What the scan handed the classifier: the superseded version 5.
            self.scanned = Deadline("g1", 5, awaiting_seat=0,
                                    reminder_due_at="2026-01-01T00:00:00Z",
                                    stall_due_at="2999-01-01T00:00:00Z",
                                    reminders_sent=0)

        def load_deadline(self, game_id: str):
            return self.scanned

    repo = _MovedOnRepo(_config())
    fresh_before = repo.deadline
    posted: list[dict] = []

    class _Adapter:
        def deliver(self, intent):
            posted.append({"to": intent.recipient_id})
            return type("R", (), {"delivered": True, "message_ref": "1.1"})()

    sink = app_module._build_reminder_sink(repo, {"slack": _Adapter()})
    sched = Scheduler(_config(), repo=repo, reminder_sink=sink)

    work = sched.tick_once("2026-01-01T12:00:00Z")

    assert [w.send_reminder for w in work] == [True], (
        "the scenario must actually reach _send_reminder -- otherwise this "
        "passes for the wrong reason"
    )
    assert posted == [], (
        f"no reminder may be delivered for a superseded turn, got {posted!r}")
    assert repo.deadline == fresh_before, (
        "the fresh deadline must survive the declined bump untouched"
    )


def test_a_delivered_reminder_records_the_prompt_row() -> None:
    """A reminder IS a fresh prompt post the player will act on, so it must
    record the prompt row like an HTTP-caused delivery — otherwise a nudged
    player's later typed turn finds no ref and the spent post keeps its live
    buttons (review v21, kimi V21-01 route 2). The row is recorded against
    the sink's OWN repository, not the process global."""
    repo = _FakeRepo(_config())
    recorded: list[tuple] = []

    def _upsert(prompt) -> None:
        recorded.append((prompt.game_id, prompt.player_id,
                         prompt.message_ref, prompt.game_version))

    repo.upsert_prompt_message = _upsert  # type: ignore[method-assign]

    class _Adapter:
        def deliver(self, intent):
            return type("R", (), {"delivered": True,
                                  "message_ref": "1.1"})()

    sink = app_module._build_reminder_sink(repo, {"slack": _Adapter()})
    sched = Scheduler(_config(), repo=repo, reminder_sink=sink)

    sched.tick_once("2026-01-01T12:00:00Z")

    assert recorded == [("g1", "p0", "1.1", 5)], (
        "the reminder's delivered post must be recorded as the player's "
        "current prompt, against the sink's repository")


def test_the_prompt_stamp_is_the_delivery_clock_not_the_save_clock() -> None:
    """A delivery that completes first but SAVES last must not overwrite a
    same-version prompt the player saw later: the row floors on the
    player-visible delivery order, so the stamp is captured the moment
    `deliver` returns, never at save time (review v23, codex#1)."""
    import time as _time

    repo = _FakeRepo(_config())
    stamps: list[float] = []
    returns: list[float] = []

    def _upsert(prompt) -> None:
        # A slow save: by the time it runs, the wall clock has moved well
        # past the delivery's return. A save-time stamp would land here.
        _time.sleep(0.05)
        stamps.append(prompt.delivered_at)

    repo.upsert_prompt_message = _upsert  # type: ignore[method-assign]

    class _Adapter:
        def deliver(self, intent):
            result = type("R", (), {"delivered": True,
                                    "message_ref": "1.1"})()
            returns.append(_time.time())
            return result

    sink = app_module._build_reminder_sink(repo, {"slack": _Adapter()})
    sched = Scheduler(_config(), repo=repo, reminder_sink=sink)

    sched.tick_once("2026-01-01T12:00:00Z")

    assert len(stamps) == 1 and len(returns) == 1
    # The stamp sits at the delivery's return (within clock noise), not at
    # the post-sleep save: it must NOT have advanced by the sleep.
    assert abs(stamps[0] - returns[0]) < 0.05, (
        "the stamp was sampled at save time, not at delivery completion")


def test_a_reminder_whose_seat_committed_before_render_is_discarded() -> None:
    """The stale guard inside the sink: the awaited seat commits between
    `_send_reminder`'s reload and the sink's render — the reminder is
    discarded rather than delivering a dead prompt and recording a prompt row
    at a version the durable state has left (review v33, codex#1)."""
    repo = _FakeRepo(_config())
    posted: list[dict] = []
    recorded: list[tuple] = []

    def _upsert(prompt) -> None:
        recorded.append((prompt.player_id, prompt.game_version))

    repo.upsert_prompt_message = _upsert  # type: ignore[method-assign]

    # The scan/reload read answers v5 (the tick proceeds); the sink's fresh
    # read observes v6 — the seat's commit landed in between.
    reads = {"n": 0}
    versions = [repo.record.version, repo.record.version + 1]

    def _load(game_id):
        version = versions[reads["n"]] if reads["n"] < len(versions) else versions[-1]
        reads["n"] += 1
        from dataclasses import replace as _replace
        return _replace(repo.record, version=version)

    repo.load_game = _load  # type: ignore[method-assign]

    class _Adapter:
        def deliver(self, intent):
            posted.append({"text": intent.text, "to": intent.recipient_id})
            return type("R", (), {"delivered": True,
                                  "message_ref": "1.1"})()

    sink = app_module._build_reminder_sink(repo, {"slack": _Adapter()})
    sched = Scheduler(_config(), repo=repo, reminder_sink=sink)

    sched.tick_once("2026-01-01T12:00:00Z")

    assert posted == [], "a reminder rendered against a moved table is dead"
    assert recorded == [], "no prompt row may be recorded at the stale version"


def test_a_commit_landing_during_the_reminder_platform_call_saves_no_row() -> None:
    """The version-conditioned save is the atomic backstop for the whole
    delivery family: the awaited seat commits DURING the reminder's platform
    call (after the sink's staleness check, before _save_prompt), and the row
    save for the now-stale version writes nothing (review v34, codex#1)."""
    repo = _FakeRepo(_config())
    recorded: list[tuple] = []

    def _upsert(prompt) -> None:
        recorded.append((prompt.player_id, prompt.game_version))

    repo.upsert_prompt_message = _upsert  # type: ignore[method-assign]

    # Mirror the store's version-conditioned SELECT: a save for a version the
    # live record has left writes nothing.
    def _guarded_upsert(prompt) -> None:
        if repo.record.version != prompt.game_version:
            return
        _upsert(prompt)

    repo.upsert_prompt_message = _guarded_upsert  # type: ignore[method-assign]

    class _RacingAdapter:
        def deliver(self, intent):
            # The seat commits mid-call: the live record advances past the
            # reminder's version before the save runs.
            from dataclasses import replace as _r
            repo.record = _r(repo.record, version=repo.record.version + 1)
            return type("R", (), {"delivered": True,
                                  "message_ref": "1.1"})()

    sink = app_module._build_reminder_sink(repo, {"slack": _RacingAdapter()})
    sched = Scheduler(_config(), repo=repo, reminder_sink=sink)

    sched.tick_once("2026-01-01T12:00:00Z")

    assert recorded == [], (
        "a commit landing mid-delivery must leave no stale prompt row — "
        "the save is version-conditioned against the live game")


class _RecapFakeRepo(_FakeRepo):
    """The reminder repo with a non-empty recap window: a watermark for the
    awaited seat and the two play-log reads the recap surface renders from.
    The reminder sink delivers DIRECTLY rather than through the shared
    helper, so this is the regression guard for the bypass a mint-at-commit
    design would have missed."""

    def __init__(self, config: AppConfig) -> None:
        super().__init__(config)
        state = dict(self.record.state)
        state["seat_last_sequence"] = {"0": 5}
        state["round_number"] = 1
        self.record = GameRecord(self.record.game_id, self.record.version,
                                 self.record.variant, self.record.status,
                                 state)

    def plays_from(self, game_id: str, round_number: int,
                   from_sequence: int, limit: int = 12) -> tuple:
        from dalmuti4.store import Play
        plays = (
            Play(game_id, 1, 6, 1, "play", 7, 2, "2026-01-01T00:00:00Z"),
            Play(game_id, 1, 7, 1, "lead", 6, 1, "2026-01-01T00:00:01Z"),
        )
        kept = tuple(p for p in plays if p.sequence > from_sequence)
        return kept[:limit], len(kept) > limit

    def lead_sequences(self, game_id: str, round_number: int):
        return (7,)


def test_the_reminder_delivers_its_recap_before_the_prompt() -> None:
    """The reminder sink is the second prompt-delivery loop, and it delivers
    directly — so the delivery-time expansion must be wired here too,
    recap DM immediately before the reminder prompt, exactly as on the
    shared loop."""
    repo = _RecapFakeRepo(_config())
    posted: list[dict] = []

    class _Adapter:
        def deliver(self, intent):
            posted.append({"kind": intent.kind, "text": intent.text,
                           "to": intent.recipient_id})
            return type("R", (), {"delivered": True, "message_ref": "1.1"})()

    sink = app_module._build_reminder_sink(repo, {"slack": _Adapter()})
    sched = Scheduler(_config(), repo=repo, reminder_sink=sink)

    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        sched.tick_once("2026-01-01T12:00:00Z")
    finally:
        commands.bind_repository(prior)

    kinds = [p["kind"] for p in posted]
    assert kinds == ["recap", "turn_prompt"], (
        f"the reminder must deliver its recap DM before the prompt; got "
        f"{kinds!r}")
    assert posted[0]["to"] == "p0" and "What you missed" in posted[0]["text"], (
        f"the recap reaches the awaiting seat carrying the window; got "
        f"{posted[0]!r}")
