"""Going out: the channel is told who just left the round.

Every test here enters through `commands.route` — the same seam a Slack or
Mattermost play enters through — never the trick primitives directly. The
engine already marks the one accepted play that empties a hand ("seat N
went out" in `EngineResult.announcements`, pinned at the engine layer by
tests/test_gate_dom_trick_cycle.py); what none of those pins catch is
whether `route()`'s post-commit view assembly ever turns that marker into a
delivered channel announcement. This suite drives the full dispatch so a
regression that drops the branch fails here.

Runs in the pure lane: the repository surface is an in-memory fake modelled
on tests/test_dispatch_claim_host.py's, so no PostgreSQL is required.

# oft: test -> req~dom.dalmuti4.trick-cycle~1
"""

from __future__ import annotations

from dalmuti4 import commands as c
from dalmuti4 import pacing
from dalmuti4.contracts import AppConfig, GameCommand, GameRecord, Surface, Variant


def _config() -> AppConfig:
    """A minimal AppConfig; the states below are hand-dealt, so no seed."""
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("slack",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300,
    )


class FakeRepo:
    """The minimal repository surface `route()` touches, in memory."""

    def __init__(self, state: dict[str, object]) -> None:
        self.record = GameRecord("G1", 1, Variant.GREAT_DALMUTI, "active", state)
        self.config = _config()
        self.audits: list[object] = []
        self.committed: GameRecord | None = None
        self.deadlines_cleared = 0
        self.receipts: set[tuple[str, str]] = set()

    def find_event_receipt(self, platform: str, event_id: str):
        return (platform, event_id) if (platform, event_id) in self.receipts else None

    def load_by_channel(self, channel_id: str) -> GameRecord:
        return self.record

    def commit_turn(self, record, expected_version, receipt,
                    audit_events, deadline=None, play=None, retire_board=False):
        self.audits.extend(audit_events)
        self.receipts.add((receipt.platform, receipt.event_id))
        self.committed = GameRecord(record.game_id, expected_version + 1,
                                    record.variant, record.status, record.state)
        self.record = self.committed
        return self.committed

    def write_audit(self, event) -> None:
        self.audits.append(event)

    def clear_deadline(self, game_id: str) -> None:
        self.deadlines_cleared += 1


def _command(verb: str, actor: str, **args: str) -> GameCommand:
    return GameCommand(game_id="G1", channel_id="C1", actor_id=actor, verb=verb,
                       args=args, event_id=f"E-{verb}-{actor}", platform="slack")


def _mid_round_state(hand0: dict[str, int]) -> dict[str, object]:
    """A 3-seat mid-round game, trick open, seat 0 to lead — the same shape
    tests/test_e2e_trick_edges.py's go-out test inserts against real
    PostgreSQL. Seat 0's hand is the variable under test."""
    return {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1", "p2"],
        "hands": {"0": hand0, "1": {"9": 2}, "2": {"10": 2}},
        "trick_state": "trick_open", "current_seat": 0, "consecutive_passes": 0,
        "seats_holding_cards": [0, 1, 2], "last_seat_to_play": None,
        "finish_order": [], "host_seat": 0, "lobby_state": "started",
        "round_limit": 5,
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
    }


def _announcement_views(dispatch) -> list:
    return [v for v in dispatch.views if v.surface is Surface.ANNOUNCEMENT]


def test_going_out_announces_the_seat_on_the_channel() -> None:
    """A play that empties seat 0's hand commits, and the dispatch carries a
    channel announcement naming the player who went out — and only that
    announcement, since the round itself continues."""
    repo = FakeRepo(_mid_round_state({"5": 1}))
    c.bind_repository(repo)  # type: ignore[arg-type]

    dispatch = c.route(_command("play", "p0", seat="0", rank="5", count="1"),
                       now="2026-07-28T00:00:00Z")

    assert dispatch.denial is None, dispatch.denial
    assert repo.committed is not None, "premise: the play must actually commit"
    assert repo.committed.state["finish_order"] == [0], "seat 0 went out"

    announcements = _announcement_views(dispatch)
    assert len(announcements) == 1, (
        f"a mid-round go-out emits exactly the go-out announcement, got "
        f"{[a.text for a in announcements]!r}")
    view = announcements[0]
    assert view.audience_id == "channel", "the go-out is public, not a DM"
    assert "p0" in (view.text or ""), "the announcement names the player"
    assert "played their last card" in (view.text or "")


def test_a_play_that_keeps_cards_announces_nothing() -> None:
    """Shedding cards without emptying the hand commits the same way but
    emits no announcement — nothing public happened beyond the board edit
    every turn posts."""
    repo = FakeRepo(_mid_round_state({"5": 2}))
    c.bind_repository(repo)  # type: ignore[arg-type]

    dispatch = c.route(_command("play", "p0", seat="0", rank="5", count="1"),
                       now="2026-07-28T00:00:00Z")

    assert dispatch.denial is None, dispatch.denial
    assert repo.committed is not None
    assert _announcement_views(dispatch) == []


def test_round_ending_go_out_on_advance_still_names_the_seat() -> None:
    """A round-ending go-out on the ADVANCE branch (not game over): the same
    commit deals the next round, so `committed` carries the NEW round's state
    when the announcement is built. The name must still be right —
    `deal_next_round` carries the join-order `seats` roster forward unchanged,
    so seat 0 is still p0 after the advance."""
    repo = FakeRepo({
        "variant": "great-dalmuti",
        "seats": ["p0", "p1"],
        "hands": {"0": {"5": 1}, "1": {"9": 1}},
        "trick_state": "trick_open", "current_seat": 0, "consecutive_passes": 0,
        "seats_holding_cards": [0, 1], "last_seat_to_play": None,
        "finish_order": [], "host_seat": 0, "lobby_state": "started",
        "round_limit": 2,
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
    })
    c.bind_repository(repo)  # type: ignore[arg-type]

    dispatch = c.route(_command("play", "p0", seat="0", rank="5", count="1"),
                       now="2026-07-28T00:00:00Z")

    assert dispatch.denial is None, dispatch.denial
    assert repo.committed is not None
    assert repo.committed.status == "active", "ADVANCE, not game over"
    assert int(repo.committed.state.get("round_number", 1)) == 2

    go_outs = [v for v in dispatch.views
               if v.surface is Surface.ANNOUNCEMENT
               and v.audience_id == "channel"
               and "played their last card" in (v.text or "")]
    assert len(go_outs) == 1, "the go-out is announced exactly once"
    assert "p0" in (go_outs[0].text or ""), (
        "the announcement names the player off the post-advance roster")


def test_notify_went_out_names_the_seat_from_the_roster() -> None:
    """Unit pin for `pacing.notify_went_out` itself, complementing the
    route-level test above: one channel ANNOUNCEMENT naming the roster
    player, with the seat-index fallback the sibling notifiers use."""
    record = GameRecord("G1", 7, Variant.GREAT_DALMUTI, "active",
                        {"seats": ["p0", "p1", "p2"]})

    views = pacing.notify_went_out(record, 1)
    assert len(views) == 1
    view = views[0]
    assert view.surface is Surface.ANNOUNCEMENT
    assert view.audience_id == "channel"
    assert view.game_version == 7
    assert "p1" in (view.text or "")

    (fallback,) = pacing.notify_went_out(record, 9)
    assert "seat 9" in (fallback.text or "")
