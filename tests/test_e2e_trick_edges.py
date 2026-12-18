"""Trick-cycle edges WITHIN a live game, end to end through route().

Drives the trick cycle through the real command router against real PostgreSQL
and asserts the specific persisted outcome of three edges:

  * an all-pass cycle reopens the trick for the seat that last led — after every
    other holder passes consecutively, the pile reopens and the turn returns to
    the leader (GD-038/GD-037);
  * a play that empties a hand puts that seat into finish_order and the game
    CONTINUES with the remaining seats (the round does not end while two or more
    seats still hold cards); and
  * a replayed identical command mid-game (same platform+event_id) applies
    nothing (D-010) — no card is double-removed and the version does not advance
    a second time.

The all-pass edge runs on a real seeded deal; the going-out and replay edges use
a crafted active state persisted directly (the exact pattern the scheduler and
router gates use) so the boundary condition is reached deterministically.

# oft: test -> req~dom.dalmuti4.trick-cycle~1
# oft: test -> req~dom.dalmuti4.command-router~1
"""

from __future__ import annotations

import itertools
import json
import os
from collections.abc import Iterator

import pytest

from support import game_driver as gd

DB = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives the trick cycle through route() against real PostgreSQL (D-002)",
)


@pytest.fixture
def bound_repo(postgres: object) -> Iterator[object]:
    yield gd.setup_repo(postgres)


def _insert_active_game(repo: object, state: dict, *, game_id: str = "G1",
                        channel: str = "C1", version: int = 1) -> None:
    """Insert one active game in `channel` at `version` (installation I1 is seeded
    by the fixture)."""
    with repo.connection() as conn:  # type: ignore[attr-defined]
        conn.execute(
            "INSERT INTO games (game_id, installation_id, channel_id, variant, "
            "status, version, state) VALUES "
            "(%s, 'I1', %s, 'great-dalmuti', 'active', %s, %s)",
            (game_id, channel, version, json.dumps(state)),
        )


def _non_wild_single(hand: dict) -> str:
    """A non-Jester rank key present in `hand`, to lead as a clean single."""
    for rank_key in hand:
        if int(rank_key) != 13:  # 13 is Great Dalmuti's Jester/wild
            return rank_key
    raise AssertionError(f"no non-wild card to lead from {hand!r}")


@DB
def test_all_pass_cycle_reopens_trick_for_the_last_leader(bound_repo: object) -> None:
    """The leader leads a single; the other seats each pass. After the last
    pass the trick reopens (open pile) and the turn returns to the leader —
    the last seat to play leads the fresh trick. The leader is the dealt
    current_seat (D-031), read rather than assumed."""
    from dalmuti4 import commands as c

    repo = bound_repo
    events = itertools.count()
    game_id, _ = gd.create_join_start(repo, "great-dalmuti", 3, events)

    dealt = repo.load_game(game_id)  # type: ignore[attr-defined]
    leader = int(dealt.state["current_seat"])  # type: ignore[arg-type]
    leader_actor = str(dealt.state["seats"][leader])  # type: ignore[index]
    hand = dealt.state["hands"][str(leader)]  # type: ignore[index]
    lead_rank = _non_wild_single(hand)
    before = int(hand[lead_rank])

    led = c.route(gd.cmd("play", leader_actor, events, seat=str(leader),
                         rank=lead_rank, count="1"))
    assert led.denial is None, led.denial

    for seat in ((leader + k) % 4 for k in range(1, 4)):
        # A real dealt hand may leave a seat with no legal reply to the
        # leader's single, in which case the post-commit auto-pass loop
        # (Task 5) has already forced its pass as part of an EARLIER seat's
        # route() call — there is nothing left to submit for it here.
        # Reading current_seat first keeps this loop correct either way,
        # without hard-coding which seats end up auto-passed for a given
        # seed.
        current = repo.load_game(game_id).state["current_seat"]  # type: ignore[attr-defined]
        if current != seat:
            continue
        actor = str(dealt.state["seats"][seat])  # type: ignore[index]
        passed = c.route(gd.cmd("pass", actor, events, seat=str(seat)))
        assert passed.denial is None, f"pass by seat {seat}: {passed.denial}"

    reopened = repo.load_game(game_id)  # type: ignore[attr-defined]
    assert reopened.state["trick_state"] == "trick_open", "the trick reopened"
    assert reopened.state["pile"]["is_open"] is True, "the pile is open again"
    assert reopened.state["current_seat"] == leader, (
        "the last seat to play (the leader) leads the reopened trick")
    assert reopened.state["consecutive_passes"] == 0, "the pass run reset on reopen"
    # The leader shed exactly the one card it led and still holds the rest.
    assert int(reopened.state["hands"][str(leader)].get(lead_rank, 0)) == before - 1
    assert leader in reopened.state["seats_holding_cards"], "the leader did not go out"


@DB
def test_going_out_records_finish_order_and_game_continues(bound_repo: object) -> None:
    """A play that empties a seat's hand puts that seat into finish_order while
    two other seats still hold cards, so the round CONTINUES (status active, no
    round advance) rather than ending."""
    from dalmuti4 import commands as c

    repo = bound_repo
    state = {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1", "p2"],
        "hands": {"0": {"5": 1}, "1": {"9": 2}, "2": {"10": 2}},
        "trick_state": "trick_open", "current_seat": 0, "consecutive_passes": 0,
        "seats_holding_cards": [0, 1, 2], "last_seat_to_play": None,
        "finish_order": [], "host_seat": 0, "lobby_state": "started",
        "round_limit": 5,
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
    }
    _insert_active_game(repo, state)

    dispatch = c.route(gd.cmd("play", "p0", itertools.count(),
                              seat="0", rank="5", count="1"))
    assert dispatch.denial is None, dispatch.denial

    after = repo.load_game("G1")  # type: ignore[attr-defined]
    assert after.status == "active", "the game continues after one seat goes out"
    assert int(after.state.get("round_number", 1)) == 1, "no round advance"
    assert after.state["finish_order"] == [0], "the emptied seat is recorded first out"
    assert after.state["hands"]["0"] == {}, "seat 0's hand is empty"
    assert 0 not in after.state["seats_holding_cards"], "seat 0 no longer holds cards"
    assert after.state["seats_holding_cards"] == [1, 2], "two seats still hold cards"
    assert after.state["current_seat"] == 1, "the turn passes to the next holder"
    # The go-out itself IS announced to the channel, naming the seat that
    # went out; the round-complete announcement is NOT (this is not a round
    # end), so the go-out is the only announcement this turn emits.
    from dalmuti4.contracts import Surface
    announcements = [v for v in dispatch.views
                     if v.surface is Surface.ANNOUNCEMENT]
    assert len(announcements) == 1, (
        "a mid-round go-out emits exactly the go-out announcement")
    assert "p0" in (announcements[0].text or ""), "it names the seat that went out"
    assert "played their last card" in (announcements[0].text or "")


@DB
def test_replayed_command_mid_game_applies_nothing(bound_repo: object) -> None:
    """Re-submitting the exact same command (same platform+event_id) replays its
    recorded receipt and applies nothing: the card is not removed twice and the
    version does not advance a second time (D-010)."""
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameCommand

    state = {
        "variant": "great-dalmuti",
        # Seat 1 holds a rank-3 single, a genuine legal reply to seat 0's
        # rank-5 lead below — this test is about replay idempotency (D-010),
        # not auto-pass, so seat 1's hand must NOT be forced-passable or the
        # post-commit auto-pass loop (Task 5) would cascade further than this
        # test's single `play` and desynchronize the pinned version numbers.
        "seats": ["p0", "p1", "p2", "p3"],
        "hands": {"0": {"5": 1, "9": 2}, "1": {"3": 1, "9": 2},
                  "2": {"7": 1, "9": 2}, "3": {"8": 1, "9": 2}},
        "trick_state": "trick_open", "current_seat": 0, "consecutive_passes": 0,
        "seats_holding_cards": [0, 1, 2, 3], "last_seat_to_play": None,
        "finish_order": [], "host_seat": 0, "lobby_state": "started",
        "round_limit": 5,
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
    }
    _insert_active_game(repo=bound_repo, state=state)
    repo = bound_repo

    play = GameCommand(game_id="G1", channel_id="C1", actor_id="p0", verb="play",
                       args={"seat": "0", "rank": "5", "count": "1"},
                       event_id="E-dup", platform="slack")

    first = c.route(play)
    assert first.denial is None, first.denial
    once = repo.load_game("G1")  # type: ignore[attr-defined]
    assert once.version == 2, "the accepted play advanced the version once"
    assert once.state["hands"]["0"] == {"9": 2}, "the played 5 was removed once"

    # Exact redelivery: same platform + event_id.
    replay = c.route(play)
    assert replay.denial is None, "a replayed receipt is not an error"
    assert replay.views == () and replay.audit == (), (
        "a receipt short-circuit applies nothing and emits no new views/audit")

    twice = repo.load_game("G1")  # type: ignore[attr-defined]
    assert twice.version == 2, "the replay did not advance the version again"
    assert twice.state["hands"]["0"] == {"9": 2}, (
        "the replay did not remove the card a second time")
