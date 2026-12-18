"""Gate for q.reliability.

Verify method: restart preserves confirmed plays, and a failed-delivery
prompt is named for reissue.

Two invariants, each covering one half of req~q.reliability~1:

* `test_restart_preserves_acknowledged_play` (DB lane) proves a play
  acknowledged (committed) before a restart is present, and applied, when
  read back from a freshly reconnected Repository.
* `test_a_failed_delivery_is_recorded_and_its_game_is_named_for_resume`
  (pure) proves two independent facts about the same fixture game:
  `record_delivery_failure` records a failed delivery as an AuditEvent, and
  `resume_after_restart` separately names that same game (an active game
  with a live current seat) as one still awaiting a turn.
  `resume_after_restart` decides purely from each GameRecord's own `status`
  and `current_seat` — it never reads the AuditEvent
  `record_delivery_failure` returns — so this is not a wired round trip
  between the two functions, only proof that both hold for the one fixture
  that needs them both at runtime.

  The test is named for what it proves. Nothing HERE renders, delivers or
  persists: it exercises two pure functions directly. `record_delivery_failure`
  is wired in production now — both delivery loops call it through
  `http_api._record_prompt_delivery_failure` when a turn prompt is refused,
  and `tests/test_delivery_audit.py` pins that seam — so this file proves its
  RETURN SHAPE, not that it is reachable.

  `resume_after_restart` remains unwired: it names the games that WOULD be
  re-prompted on boot and re-prompts none, because a lost prompt already heals
  within one reminder interval. Do not read this file as evidence that a
  reissue pass runs at startup; `app.build_app` starts the scheduler without
  one, and `decomposition/exclusions.md` carries that as a symbol-level entry.

# oft: test -> req~q.reliability~1
"""

from __future__ import annotations

from dataclasses import replace

from dalmuti4.contracts import AuditEvent, GameCommand, GameRecord, Variant
from dalmuti4.pacing import record_delivery_failure, resume_after_restart


def _active_two_seat_state() -> dict[str, object]:
    """A trick_open state for two seats, each holding a low card plus a
    padding pair — seat 0's play at rank 5 doesn't empty its hand, so the
    round stays open and route() reaches the commit path rather than a
    round-boundary one. Same shape as
    test_gate_rt_backing_services.py's `_two_seat_state()`; kept local (not
    imported) to match this codebase's convention of each gate file owning
    its own fixtures.

    Seat 1 holds rank 3 — a genuine legal reply to seat 0's rank-5 lead —
    rather than a rank weaker than 5. This test proves the durability of ONE
    specific acknowledged play; giving seat 1 nothing to decide would let the
    post-commit auto-pass loop (Task 5) force its pass too, in the same
    commit, moving the observable state past the exact snapshot this test
    pins.
    """
    return {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1"],
        "hands": {"0": {"5": 1, "9": 2}, "1": {"3": 1, "9": 2}},
        "trick_state": "trick_open",
        "current_seat": 0,
        "consecutive_passes": 0,
        "seats_holding_cards": [0, 1],
        "last_seat_to_play": None,
        "finish_order": [],
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
    }


def test_restart_preserves_acknowledged_play(postgres) -> None:
    """A play acknowledged before a restart is present and applied after it.

    Seeds an active two-seat game directly via `create_game`, routes a legal
    `play` for seat 0 through the real `commands.route()` against the
    `postgres` fixture's Repository (an acknowledged, committed play), then
    discards that Repository and reconnects a brand-new one to the same
    database before reading the channel back.

    This is not a real process restart — Task 3's subprocess boot test
    covers actual process lifecycle, and Task 10's
    `test_restart_between_interactions_changes_nothing` already gates
    restart-invariance in general. What this test adds is specific to
    req~q.reliability~1's "acknowledged play" claim: it asserts not just
    that *a* row survives, but that the SPECIFIC play — the card leaving
    seat 0's hand, the pile reflecting it, the pointer moving to seat 1 —
    is durably present at the version the commit produced, when read
    through a connection that was not involved in committing it.
    """
    from dalmuti4 import commands
    from dalmuti4.store import EventReceipt, Repository

    config = postgres.config
    installation_id = postgres.upsert_installation("slack", "W1", "ref")
    seed = GameRecord("G-reliability", 1, Variant.GREAT_DALMUTI, "active",
                      _active_two_seat_state())
    receipt = EventReceipt("slack", "E-seed", "G-reliability", "created", "")
    audit = AuditEvent("game.created", "G-reliability", "p0", "created", {})
    postgres.create_game(seed, installation_id, "C-reliability", receipt, (audit,))

    prior = commands._repository
    try:
        commands.bind_repository(postgres)
        dispatch = commands.route(GameCommand(
            game_id="G-reliability", channel_id="C-reliability", actor_id="p0",
            verb="play", args={"seat": "0", "rank": "5", "count": "1"},
            event_id="E-play", platform="slack"))
        assert dispatch.denial is None, dispatch.denial

        # Restart simulation: discard the Repository that committed the play
        # and reconnect a brand-new one to the same database before reading
        # back — the play must be visible through a connection that played
        # no part in committing it.
        rebuilt = Repository(config)
        rebuilt.connect()
        try:
            loaded = rebuilt.load_by_channel("C-reliability")
        finally:
            rebuilt.close()
    finally:
        commands.bind_repository(prior)

    assert loaded is not None, "the game must still be found by channel after restart"
    assert loaded.version == 2, (
        "the acknowledged play committed one version forward of the seed"
    )
    assert loaded.state["hands"]["0"] == {"9": 2}, (
        "seat 0's played 5 is gone from its hand — the play was applied, "
        "not merely a version bump"
    )
    assert loaded.state["current_seat"] == 1, "the turn pointer moved to seat 1"
    assert loaded.state["pile"] == {
        "is_open": False, "rank": 5, "count": 1, "played_by_seat": 0,
    }, "the pile reflects the acknowledged play"
    assert loaded.state["trick_state"] == "trick_live"


def test_a_failed_delivery_is_recorded_and_its_game_is_named_for_resume() -> None:
    """A failed-delivery prompt is recorded, and the game it belongs to is
    separately named by resume_after_restart as awaiting a turn.

    Named for what it proves. Nothing below renders, delivers, persists or
    re-issues a prompt — it exercises two pure functions, neither of which has
    a caller in `src/`.

    `tests/test_gate_dom_notifications.py::test_delivery_failure_is_recorded_for_reissue`
    already proves `record_delivery_failure`'s return shape in isolation (an
    AuditEvent on failure, None on success); the failure-path assertions
    below repeat three of those checks as the precondition for what follows
    — the only net-new field here is `actor_id`. What this test adds: it
    also calls `resume_after_restart` and confirms it independently names
    the same game.

    `resume_after_restart` does not consume the AuditEvent: its filter
    (the comprehension in `pacing.resume_after_restart`) reads only each GameRecord's own
    `status` and `current_seat`, never the delivery-failure record. So this
    is not a round trip or a functional link between the two calls — it is
    proof that two independent facts hold for the same fixture game, which
    is what req~q.reliability~1 needs in practice (a failed delivery is
    recorded, AND that same still-awaiting game is named for reissue on
    restart) even though nothing in the implementation wires one call to the
    other. The contrast case (a completed game with no current seat,
    included in the same input tuple) proves `resume_after_restart` is
    actually filtering on those fields rather than returning everything it
    is handed.
    """
    active = GameRecord(
        game_id="G1", version=4, variant=Variant.GREAT_DALMUTI, status="active",
        state={"seats": ["p0", "p1"], "current_seat": 1, "hands": {"1": {"5": 1}}},
    )

    failure = record_delivery_failure(active, seat_index=1, delivered=False)
    assert isinstance(failure, AuditEvent)
    assert failure.outcome == "delivery_failed"
    assert failure.game_id == "G1"
    assert failure.actor_id == "p1", "the failure names the seat that missed the prompt"

    done = replace(active, status="complete",
                   state={**active.state, "current_seat": None})

    resumed = resume_after_restart((done, active), now="2026-07-25T00:00:00Z")

    assert active in resumed, (
        "the game whose prompt failed to deliver must be named for a "
        "reissued prompt on restart"
    )
    assert done not in resumed, (
        "a completed game with no current seat is not awaiting a turn and "
        "must not be named — proves resume_after_restart filters rather "
        "than echoing its input"
    )
