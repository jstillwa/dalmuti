"""`/dalmuti config` — the table's settings, visible and host-changeable in
the lobby.

The settings a `create` chooses (variant, rounds, manual-pass,
taxation-choice) were invisible: `manual_pass`/`taxation_choice` appeared on
no player-facing surface, and `help` listed `create`'s flags with no
explanation. `config` shows them, `config help` explains them, and the host
may change everything except the variant until the game starts — the engine
refuses later because every runtime read (round termination, auto-pass
gating, taxation setup) runs off the dealt state.

# oft: test -> req~dom.dalmuti4.lobby~1
# oft: test -> req~q.usability~1
"""

from __future__ import annotations

import json
from uuid import uuid4

from dalmuti4 import commands as c
from dalmuti4 import http_api
from dalmuti4.adapters.mattermost import MattermostAdapter, MattermostCredentials
from dalmuti4.contracts import AppConfig, GameRecord, InboundRequest, Variant

GAME_ID = uuid4().hex
CHANNEL = "C_TABLE"


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none",
        port=8123,
        enabled_platforms=("mattermost",),
        reminder_interval_hours=24,
        stall_threshold_hours=48,
        lobby_expiry_days=7,
        scheduler_tick_seconds=300,
    )


def _lobby_state() -> dict[str, object]:
    return {
        "variant": "great-dalmuti",
        "seats": ["alice", "bob"],
        "host_seat": 0,
        "round_limit": 4,
        "manual_pass": False,
        "taxation_choice": False,
        "lobby_state": "open",
    }


class FakeRepo:
    def __init__(
        self, state: dict[str, object] | None = None, status: str = "lobby"
    ) -> None:
        self.record = GameRecord(
            GAME_ID,
            3,
            Variant.GREAT_DALMUTI,
            status,
            state if state is not None else _lobby_state(),
        )
        self.config = _config()
        self.committed: GameRecord | None = None
        self.receipts: dict[tuple[str, str], object] = {}

    def find_event_receipt(self, platform: str, event_id: str):
        return self.receipts.get((platform, event_id))

    def record_event_receipt(self, receipt) -> None:
        self.receipts.setdefault((receipt.platform, receipt.event_id), receipt)

    def load_by_channel(self, channel_id: str) -> GameRecord | None:
        return self.record if channel_id == CHANNEL else None

    def load_game(self, game_id: str) -> GameRecord:
        return self.record

    def commit_turn(
        self, record, expected_version, receipt, audit_events, deadline=None, play=None, retire_board=False):
        self.record_event_receipt(receipt)
        self.committed = GameRecord(
            record.game_id,
            expected_version + 1,
            record.variant,
            record.status,
            record.state,
        )
        self.record = self.committed
        return self.committed

    def write_audit(self, event) -> None:
        return None

    def clear_deadline(self, game_id: str) -> None:
        return None


def _adapter(calls: list[dict]) -> MattermostAdapter:
    def _record(url: str, token: str, payload: dict, http_method: str = "POST") -> dict:
        calls.append({"url": url, "payload": payload, "method": http_method})
        return {"id": f"post-{len(calls)}"}

    def _get(url: str, token: str) -> dict:
        return {"id": "bot-id"} if url.endswith("/users/me") else {}

    return MattermostAdapter(
        MattermostCredentials(
            webhook_token="tok",
            bot_token="bot",
            base_url="https://mm.test",
            public_base_url="https://svc.test",
        ),
        _config(),
        http_post=_record,
        http_get=_get,
    )


def _drive(repo: FakeRepo, adapter, text: str, user: str, trigger: str) -> str:
    """Run one typed command through plan+deliver and return the ack TEXT."""
    request = InboundRequest(
        "mattermost",
        {},
        (
            f"token=tok&team_id=ws&channel_id={CHANNEL}&user_id={user}"
            f"&command=%2Fdalmuti&text={text.replace(' ', '+')}"
            f"&trigger_id={trigger}"
        ).encode("utf-8"),
        "2026-08-21T00:00:00Z",
    )
    result = http_api.plan(
        request, _config(), {"mattermost": adapter}, "POST", "/mattermost/commands"
    )
    http_api.deliver_pending(result)
    return json.loads(result.response.body)["text"]


def test_config_shows_the_tables_settings() -> None:
    repo = FakeRepo()
    calls: list[dict] = []
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        ack = _drive(repo, _adapter(calls), "config", "bob", "t1")
    finally:
        c.bind_repository(prior)
    assert ack.startswith(
        "⚙️ Settings: great-dalmuti · 4 rounds · auto-pass on · tax cards automatic"
    )


def test_config_help_answers_with_no_game_in_the_channel() -> None:
    """`config help` is most useful where a game is about to be created, so
    it must not require one."""

    class _NoGame(FakeRepo):
        def load_by_channel(self, channel_id: str) -> GameRecord | None:
            return None

    repo = _NoGame()
    calls: list[dict] = []
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        ack = _drive(repo, _adapter(calls), "config help", "anyone", "t2")
    finally:
        c.bind_repository(prior)
    assert "Game settings" in ack and "manual-pass" in ack


def test_the_host_changes_rounds_and_the_channel_is_told() -> None:
    repo = FakeRepo()
    calls: list[dict] = []
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        ack = _drive(repo, _adapter(calls), "config rounds 6", "alice", "t3")
    finally:
        c.bind_repository(prior)
    assert ack.startswith("✅ Settings updated — ⚙️ Settings: great-dalmuti · 6 rounds")
    assert repo.committed.state["round_limit"] == 6
    announcements = [
        x["payload"]
        for x in calls
        if x["url"].endswith("/api/v4/posts")
        and "host changed the game's settings" in str(x["payload"])
    ]
    assert announcements, [str(x["payload"])[:80] for x in calls]


def test_the_host_flips_the_flags() -> None:
    repo = FakeRepo()
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        _drive(repo, _adapter([]), "config manual-pass on", "alice", "t4")
        ack = _drive(repo, _adapter([]), "config taxation-choice on", "alice", "t5")
    finally:
        c.bind_repository(prior)
    assert repo.record.state["manual_pass"] is True
    assert repo.record.state["taxation_choice"] is True
    assert "manual passes only · tax cards chosen" in ack


def test_a_non_host_cannot_change_settings() -> None:
    repo = FakeRepo()
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        ack = _drive(repo, _adapter([]), "config rounds 2", "bob", "t6")
    finally:
        c.bind_repository(prior)
    assert ack.startswith("🚫 only the host may change")
    assert repo.committed is None


def test_settings_are_frozen_once_the_game_starts() -> None:
    started = _lobby_state()
    started["lobby_state"] = "started"
    repo = FakeRepo(started, status="active")
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        ack = _drive(repo, _adapter([]), "config rounds 2", "alice", "t7")
    finally:
        c.bind_repository(prior)
    assert ack.startswith("🚫 the game has already started")


def test_bad_values_are_refused_in_words() -> None:
    repo = FakeRepo()
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        bad_number = _drive(repo, _adapter([]), "config rounds zero", "alice", "t8")
        bad_flag = _drive(repo, _adapter([]), "config manual-pass maybe", "alice", "t9")
        unknown = _drive(repo, _adapter([]), "config variant president", "alice", "t10")
    finally:
        c.bind_repository(prior)
    assert bad_number.startswith("🚫 rounds needs a number")
    assert bad_flag.startswith("🚫 manual-pass needs `on` or `off`")
    # The variant is deliberately not mutable — it is live-read from the
    # games table and changes the vocabulary players have already seen.
    assert unknown.startswith("🚫 unknown setting")


def test_status_names_the_settings_too() -> None:
    from dalmuti4 import presentation
    from dalmuti4.contracts import GameView, Surface
    from dalmuti4.engine import game as engine_game

    state = _lobby_state()
    view = GameView(
        game_id=GAME_ID,
        game_version=3,
        audience_id="alice",
        surface=Surface.TURN_PROMPT,
    )
    summary = presentation.render_status(
        view, engine_game.public_projection(state), {}, game_token="CODE"
    )
    assert any(
        line.startswith(
            "⚙️ Settings: great-dalmuti · 4 rounds · auto-pass on · tax cards automatic"
        )
        for line in summary.splitlines()
    ), summary


def test_help_explains_the_settings_and_the_wild_thirteens() -> None:
    text = c.help_text()
    assert "/dalmuti config" in text
    assert "Game settings" in text and "manual-pass" in text
    # The wild-card fact a bare `13` never states on its own.
    assert "13" in text and "wild" in text
    config_text = c.config_help_text()
    assert config_text in text, (
        "one source of truth: help's paragraph is config_help_text verbatim"
    )


def test_setters_refuse_trailing_garbage() -> None:
    """The grammar is exact: `config rounds 6 extra` must not silently change
    the round limit while a pasted explanatory word rides along (review v21,
    codex#4). All three settings, one test each."""
    repo = FakeRepo()
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        for text in ("config rounds 6 extra", "config manual-pass on please",
                     "config taxation-choice off now"):
            ack = _drive(repo, _adapter([]), text, "alice", f"t-{text}")
            assert ack.startswith("🚫 config takes exactly one setting"), ack
        assert repo.committed is None
    finally:
        c.bind_repository(prior)


def test_a_denied_config_show_consumes_no_receipt() -> None:
    """The no-argument SHOW shape is a query: its denials (no game in the
    channel; actor holds no seat) sit outside the receipt boundary like every
    other query's, so a redelivery re-evaluates instead of replaying a
    refusal (review v21, codex#3)."""

    class _NoGame(FakeRepo):
        def load_by_channel(self, channel_id: str) -> GameRecord | None:
            return None

    no_game = _NoGame()
    not_seated = FakeRepo()  # bob holds no seat? he does — seat swap:
    state = _lobby_state()
    state["seats"] = ["alice"]
    not_seated = FakeRepo(state)
    prior = c._repository
    c.bind_repository(no_game)  # type: ignore[arg-type]
    try:
        _drive(no_game, _adapter([]), "config", "bob", "t-nogame")
        assert no_game.receipts == {}, "a denied config show wrote a receipt"
    finally:
        c.bind_repository(prior)
    prior = c._repository
    c.bind_repository(not_seated)  # type: ignore[arg-type]
    try:
        _drive(not_seated, _adapter([]), "config", "bob", "t-notseated")
        assert not_seated.receipts == {}, "a denied config show wrote a receipt"
    finally:
        c.bind_repository(prior)


def test_a_replayed_config_setter_answers_the_acceptance_not_a_read_fault(
        ) -> None:
    """A platform redelivery of an accepted `config <setting> <value>` replays
    from the receipt alone (no record loaded); the ack must say the settings
    were updated, not claim a transient read failure the player would retry
    (review v21, glm#1 / kimi V21-04)."""
    repo = FakeRepo()
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        first = _drive(repo, _adapter([]), "config rounds 6", "alice",
                       "trig-replay")
        # The platform redelivers the SAME event (same trigger id): route
        # finds the accepted receipt and answers from it with no record.
        got = _drive(repo, _adapter([]), "config rounds 6", "alice",
                     "trig-replay")
    finally:
        c.bind_repository(prior)
    assert first.startswith("✅ Settings updated — ⚙️"), first
    assert got == "✅ Settings updated.", got


def test_a_concurrent_duplicate_config_neither_dupplies_followups_nor_lies(
        ) -> None:
    """The VersionConflict loser of a duplicate delivery replays the
    acceptance with NO record: no second durable outcome, no ack naming the
    pre-change settings (review v21, kimi V21-02/V21-04b)."""
    from dalmuti4.store import VersionConflict

    repo = FakeRepo()

    def _conflicting_commit(record, expected_version, receipt, audit_events,
                            deadline=None, play=None, retire_board=False):
        repo.record_event_receipt(receipt)
        # The sibling's accepted receipt is already recorded — the loser's
        # `_event_already_accepted` check finds it.
        raise VersionConflict("lost the race")

    repo.commit_turn = _conflicting_commit  # type: ignore[method-assign]
    calls: list[dict] = []
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        got = _drive(repo, _adapter(calls), "config rounds 6", "alice",
                     "trig-cas")
    finally:
        c.bind_repository(prior)
    assert got == "✅ Settings updated.", got
    # No second public announcement from the loser (its dispatch carries no
    # views and no record).
    assert not [x for x in calls if "host changed" in str(x["payload"])]
