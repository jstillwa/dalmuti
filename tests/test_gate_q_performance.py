"""Gate for q.performance.

Verify method: ack latency under the platform deadline, and that slower
work is delivered as an explicit follow-up rather than blocking the ack.

# oft: test -> req~q.performance~1
"""

from __future__ import annotations

import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from dalmuti4 import commands
from dalmuti4.contracts import GameRecord, Variant
from dalmuti4.http_api import ACK_TARGET_MS, deliver_pending, plan

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
from http_support import (  # noqa: E402
    FakeRepo,
    build_config,
    slack_adapter,
    slack_request,
    slash_body,
)


@pytest.fixture
def bound_fake_repo() -> Iterator[FakeRepo]:
    """Bind a fake Repository for the router, restoring the prior binding after
    so the process-wide binding never leaks between tests."""
    prior = commands._repository
    repo = FakeRepo(build_config())
    commands.bind_repository(repo)
    try:
        yield repo
    finally:
        commands.bind_repository(prior)


def test_ack_p95_under_target(bound_fake_repo: FakeRepo) -> None:
    """p95 acknowledgement latency over 100 interactions stays under
    ACK_TARGET_MS against the local platform mock.
    """
    config = build_config()
    adapter = slack_adapter()
    latencies: list[float] = []
    for i in range(100):
        # A distinct workspace isolates this test from every other file's use
        # of the process-global per-workspace rate limiter (http_api._RATE_STATE).
        request = slack_request(slash_body(
            text="create great-dalmuti", user_id=f"U{i}", team_id="T_PERF_ACK"))
        t0 = time.perf_counter()
        plan(request, config, {"slack": adapter}, "POST", "/slack/commands")
        latencies.append((time.perf_counter() - t0) * 1000.0)

    # p95 over 100 ascending samples: index 94 is the 95th value.
    latencies.sort()
    p95 = latencies[94]
    assert p95 <= ACK_TARGET_MS, f"p95={p95:.1f}ms exceeds {ACK_TARGET_MS}ms"


def test_slow_work_is_delivered_as_follow_up() -> None:
    """An interaction whose processing exceeds the ack deadline still acks
    immediately and delivers its outcome afterwards.

    Proves the ack-then-deliver split (req~q.performance~1) against a real
    plan() -> deliver_pending() pair, driven through a live two-seat game so
    the dispatch actually produces a follow-up view. A views-free command
    (e.g. `create`) would let a reversed ack/deliver ordering pass unnoticed,
    since there would be nothing to eagerly deliver either way:
    (a) plan() returns a complete ack, with a real pending view attached,
        while zero outbound deliveries have happened — acking never waits
        on, or triggers, delivery;
    (b) only the later, explicit call to deliver_pending reaches the
        transport.
    """

    class _ActiveGameRepo:
        """Just enough surface for a real `play` to route end to end: an
        active two-seat game, deadline plumbing, and the render seam
        (load_game) deliver_pending reads through post-ack."""

        def __init__(self, config: object) -> None:
            self.config = config
            self._committed: GameRecord | None = None

        def find_event_receipt(self, platform: str, event_id: str) -> None:
            return None

        def load_by_channel(self, channel_id: str) -> GameRecord:
            # Once a turn has committed, later loads within the SAME dispatch
            # (the auto-pass loop re-loads after forcing a pass) must see it —
            # otherwise a second load reads the pre-play snapshot forever,
            # which desyncs `current_seat`/hands from what was just committed
            # and authorization then denies the forced pass as "not your turn".
            if self._committed is not None:
                return self._committed
            return GameRecord("G-play", 1, Variant.GREAT_DALMUTI, "active", {
                "variant": "great-dalmuti", "seats": ["U1", "U2"],
                "hands": {"0": {"5": 1, "9": 2}, "1": {"6": 1, "9": 2}},
                "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
                "trick_state": "trick_open", "current_seat": 0,
                "seats_holding_cards": [0, 1], "consecutive_passes": 0,
                "last_seat_to_play": None, "finish_order": [],
            })

        def write_audit(self, event: object) -> None:
            # sink: the budget gate times the route, not the audit trail
            pass

        def upsert_installation(self, platform: str, workspace_id: str,
                                bot_token_ref: str) -> str:
            return "inst-1"

        def commit_turn(self, record: GameRecord, expected_version: int,
                        receipt: object, audit_events: tuple,
                        deadline: object = None, play: object = None,
                        retire_board: bool = False) -> GameRecord:
            # The engine already computed the correct post-play state; this
            # just stamps the committed version, same as a real commit would.
            self._committed = GameRecord(record.game_id, expected_version + 1,
                                         record.variant, record.status,
                                         record.state)
            return self._committed

        def clear_deadline(self, game_id: str) -> None:
            pass

        def load_game(self, game_id: str) -> GameRecord:
            assert self._committed is not None
            return self._committed

    sent: list[dict] = []
    adapter = slack_adapter(sent=sent)
    config = build_config()
    prior = commands._repository
    commands.bind_repository(_ActiveGameRepo(config))  # type: ignore[arg-type]
    try:
        # Seat U1 (seat 0) leads a legal play that doesn't end the round, so
        # the router notifies the other seat with a real turn-prompt view.
        request = slack_request(slash_body(
            text="play 5 1", user_id="U1", team_id="T_PERF_DELIVER",
            channel_id="C1"))
        result = plan(request, config, {"slack": adapter}, "POST",
                     "/slack/commands")

        assert result.response.status == 200
        assert result.views, "the scenario must produce a real follow-up view"
        assert sent == [], "plan() must not deliver while producing the ack"

        deliver_pending(result)

        # 3, not 1: the next seat's turn prompt, the public board (C10) that
        # now follows every committed turn, and the durable DM outcome line a
        # TYPED play owes the acting player (the ack itself is ephemeral and
        # vanishes on reload, so the outcome is also delivered as a private
        # message).
        assert len(sent) == 3, "deliver_pending must reach the adapter's transport"
        assert sent[0]["payload"], "the delivered payload must carry real content"
    finally:
        commands.bind_repository(prior)
