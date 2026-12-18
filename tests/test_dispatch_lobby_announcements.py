"""The lobby's two open-the-table announcements — game created, player
joined — driven end to end through the real command router.

Both enter through `commands.route`, the same seam a typed slash command
enters through. The engine's lobby transitions were already correct; what
this file pins is the ROUTER's view assembly: a `create` whose dispatch
carried no view at all told the channel nothing (the creator's ephemeral ack
is the only trace), and a `join`'s board refresh edits one message in place,
which notifies nobody — seats filled in silence while the host waited for a
table the channel could not see forming. The announcements are the channel's
only ping-able record of either event.

# oft: test -> req~dom.dalmuti4.lobby~1
# oft: test -> req~ux.presentation~1
"""

from __future__ import annotations

from dalmuti4 import commands as c
from dalmuti4.contracts import (
    AppConfig,
    GameCommand,
    GameRecord,
    Surface,
    Variant,
)


def _config() -> AppConfig:
    """A minimal AppConfig; neither verb deals cards, so no seed is needed."""
    return AppConfig(
        database_url="postgresql://unused/none",
        port=8123,
        enabled_platforms=("slack",),
        reminder_interval_hours=24,
        stall_threshold_hours=48,
        lobby_expiry_days=7,
        scheduler_tick_seconds=300,
    )


class CreateRepo:
    """The repository surface a `create` touches, in memory."""

    def __init__(self) -> None:
        self.config = _config()
        self.created: list[GameRecord] = []

    def find_event_receipt(self, platform, event_id):
        return None

    def record_event_receipt(self, receipt):
        return None

    def load_by_channel(self, channel_id):
        return None

    def load_live_game(self, token, installation_id=None):
        return None

    def resolve_installation(self, platform, workspace_id):
        return "I1"

    def create_game(
        self, record, installation_id, channel_id, receipt, audit_events, deadline=None
    ):
        self.created.append(record)
        return record

    def write_audit(self, event):
        return None


class JoinRepo:
    """The repository surface a `join` touches, in memory (the
    tests/test_dispatch_claim_host.py fake, minus the claim-specific bits)."""

    def __init__(self, state: dict[str, object]) -> None:
        self.record = GameRecord("G1", 1, Variant.GREAT_DALMUTI, "lobby", state)
        self.config = _config()

    def find_event_receipt(self, platform, event_id):
        return None

    def load_by_channel(self, channel_id):
        return self.record

    def commit_turn(
        self,
        record,
        expected_version,
        receipt,
        audit_events,
        deadline=None,
        play=None,
        retire_board=False,
    ):
        self.record = GameRecord(
            record.game_id,
            expected_version + 1,
            record.variant,
            record.status,
            record.state,
        )
        return self.record

    def write_audit(self, event):
        return None


def _bind(repo: object) -> object:
    prior = c._repository
    c.bind_repository(repo)
    return prior


def _command(verb: str, actor: str, **args: str) -> GameCommand:
    return GameCommand(
        game_id="",
        channel_id="C1",
        actor_id=actor,
        verb=verb,
        args=args,
        event_id=f"E-{verb}-{actor}",
        platform="slack",
    )


def test_create_announces_the_new_game_to_the_channel() -> None:
    """A create's dispatch carries one channel ANNOUNCEMENT naming the
    creator and the verb that takes a seat — without it the channel's only
    trace of a new game is an ack only the creator ever sees."""
    repo = CreateRepo()
    prior = _bind(repo)
    try:
        dispatch = c.route(
            _command("create", "ana", variant="great-dalmuti", workspace_id="W1"),
            now="2026-08-27T00:00:00Z",
        )
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is None, dispatch.denial
    announcements = [v for v in dispatch.views if v.surface is Surface.ANNOUNCEMENT]
    assert len(announcements) == 1, (
        f"expected exactly one announcement, got {[v.surface for v in dispatch.views]}"
    )
    view = announcements[0]
    assert view.audience_id == "channel"
    text = view.text or ""
    assert "ana" in text, f"the announcement must name the creator: {text!r}"
    assert "`join`" in text, (
        f"the announcement must carry the verb that takes a seat: {text!r}"
    )


def test_join_announces_the_joiner_and_names_the_start_minimum() -> None:
    """A join below the variant minimum announces the joiner, the seated
    count, and how many more the table needs before it can start."""
    repo = JoinRepo(
        {
            "variant": "great-dalmuti",
            "seats": ["ana", "ben", "cleo"],
            "host_seat": 0,
            "lobby_state": "open",
            "round_limit": 4,
        }
    )
    prior = _bind(repo)
    try:
        dispatch = c.route(_command("join", "dev"), now="2026-08-27T00:00:00Z")
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is None, dispatch.denial
    announcements = [v for v in dispatch.views if v.surface is Surface.ANNOUNCEMENT]
    assert len(announcements) == 1, (
        f"expected exactly one announcement, got {[v.surface for v in dispatch.views]}"
    )
    view = announcements[0]
    assert view.audience_id == "channel"
    text = view.text or ""
    assert "dev" in text, f"the announcement must name the joiner: {text!r}"
    assert "4 seated" in text, f"the announcement must count the seats: {text!r}"
    assert "needed to start" not in text, (
        f"a table at the minimum needs no shortfall line: {text!r}"
    )
    # The public board still follows the committed verb.
    assert any(v.surface is Surface.BOARD for v in dispatch.views)


def test_join_below_the_minimum_names_the_shortfall() -> None:
    """A join that leaves the table short of players says how many more are
    needed, so the channel can see the table is not startable yet."""
    repo = JoinRepo(
        {
            "variant": "great-dalmuti",
            "seats": ["ana", "ben"],
            "host_seat": 0,
            "lobby_state": "open",
            "round_limit": 4,
        }
    )
    prior = _bind(repo)
    try:
        dispatch = c.route(_command("join", "cleo"), now="2026-08-27T00:00:00Z")
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is None, dispatch.denial
    view = next(v for v in dispatch.views if v.surface is Surface.ANNOUNCEMENT)
    text = view.text or ""
    assert "3 seated, 4 needed to start" in text, (
        f"a short table must name the shortfall: {text!r}"
    )


def test_a_refused_join_announces_nothing() -> None:
    """A join the engine refuses (an already-started game) never reaches the
    commit, so it must emit no join announcement — a refusal is answered to
    the actor alone."""
    repo = JoinRepo(
        {
            "variant": "great-dalmuti",
            "seats": ["ana", "ben", "cleo", "dev"],
            "host_seat": 0,
            "lobby_state": "started",
            "round_limit": 4,
        }
    )
    prior = _bind(repo)
    try:
        dispatch = c.route(_command("join", "els"), now="2026-08-27T00:00:00Z")
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is not None
    assert dispatch.views == (), f"a refused join emits nothing, got {dispatch.views!r}"
