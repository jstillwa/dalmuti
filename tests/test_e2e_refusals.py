"""Refusals and odd inputs, end to end through route(), plus the round_limit
boundaries.

Asserts the specific refusal (and its reason) for the illegal actions a live
game must reject, and the exact multi-round behavior the finite round_limit
produces, all against real PostgreSQL:

  * joining a game that has already started is refused ("already started");
  * playing out of turn is refused by authorization ("not your turn"), with no
    state change;
  * a seat playing cards it does not hold is refused by engine validation, with
    no card removed and no version bump;
  * create with round_limit=1 plays exactly one round and then the game is over;
  * create with an explicit larger round_limit plays exactly that many rounds.

# oft: test -> req~dom.dalmuti4.command-router~1
# oft: test -> req~dom.dalmuti4.round-lifecycle~1
# oft: test -> req~sec.access-control~1
"""

from __future__ import annotations

import itertools
import os
from collections.abc import Iterator

import pytest

from support import game_driver as gd

DB = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives refusals through route() against real PostgreSQL (D-002)",
)


@pytest.fixture
def bound_repo(postgres: object) -> Iterator[object]:
    yield gd.setup_repo(postgres)


@DB
def test_join_after_start_is_refused(bound_repo: object) -> None:
    """A join arriving after the game has started is refused, and the roster is
    unchanged."""
    from dalmuti4 import commands as c

    repo = bound_repo
    events = itertools.count()
    game_id, _ = gd.create_join_start(repo, "great-dalmuti", 2, events)

    late = c.route(gd.cmd("join", "p9", events))
    assert late.denial is not None, "a join after start must be refused"
    assert "already started" in late.denial.lower(), (
        f"the denial should say the game already started, got {late.denial!r}")
    seats = repo.load_game(game_id).state["seats"]  # type: ignore[attr-defined]
    assert "p9" not in seats and len(seats) == 4, "the roster is unchanged"


@DB
def test_play_out_of_turn_is_refused(bound_repo: object) -> None:
    """A seated player acting out of turn is denied by authorization; the turn
    pointer and version are unchanged."""
    from dalmuti4 import commands as c

    repo = bound_repo
    events = itertools.count()
    game_id, _ = gd.create_join_start(repo, "great-dalmuti", 2, events)
    before = repo.load_game(game_id)  # type: ignore[attr-defined]
    leader = int(before.state["current_seat"])  # type: ignore[arg-type]

    # A seat OTHER than the leader tries to play while the leader holds the
    # turn (the leader itself is the dealt current_seat, D-031).
    other = (leader + 1) % len(before.state["seats"])
    out = c.route(gd.cmd("play", str(before.state["seats"][other]), events,
                         seat=str(other), rank="6", count="1"))
    assert out.denial is not None, "an out-of-turn play must be refused"
    assert "turn" in out.denial.lower(), (
        f"the denial should cite the turn, got {out.denial!r}")

    after = repo.load_game(game_id)  # type: ignore[attr-defined]
    assert after.version == before.version, "a denied play commits nothing"
    assert after.state["current_seat"] == leader, "the turn pointer did not move"


@DB
def test_play_cards_not_held_is_refused(bound_repo: object) -> None:
    """The current seat proposing more copies of a rank than it holds is refused
    by engine validation; no card is removed and the version does not advance."""
    from dalmuti4 import commands as c

    repo = bound_repo
    events = itertools.count()
    game_id, _ = gd.create_join_start(repo, "great-dalmuti", 2, events)
    before = repo.load_game(game_id)  # type: ignore[attr-defined]
    # The LEADER is the dealt current_seat (D-031) — the refusal this test
    # pins comes from engine legality, which only the seat holding the turn
    # ever reaches (a non-leader is answered by authorization first).
    leader = int(before.state["current_seat"])  # type: ignore[arg-type]
    hand = dict(before.state["hands"][str(leader)])

    # Choose a rank the leader holds, then propose far more copies than it
    # has — a set the seat provably does not hold. (A rank IN the deck, so
    # parsing succeeds and the refusal comes from engine legality, not arg
    # validation.)
    rank = next(iter(hand))
    overclaim = int(hand[rank]) + 3
    refused = c.route(gd.cmd("play", str(before.state["seats"][leader]),
                             events, seat=str(leader), rank=rank,
                             count=str(overclaim)))
    assert refused.denial is not None, "playing cards you don't hold must be refused"

    after = repo.load_game(game_id)  # type: ignore[attr-defined]
    assert after.version == before.version, "a refused play commits nothing"
    assert after.state["hands"][str(leader)] == hand, "no card was removed"


@DB
@pytest.mark.parametrize("round_limit", [1, 3])
def test_round_limit_is_honored_exactly(bound_repo: object,
                                        round_limit: int) -> None:
    """round_limit=1 plays a single round then ends; a larger explicit limit
    plays exactly that many rounds. Every player's standings reflect one finish
    per round played.

    PR-047a (derived, D-005): "a session ends ... when the round limit chosen
    at lobby creation is reached" — the round-limit half of that ruling,
    proved by `final.status == "complete"` below. See
    test_e2e_active_cancel.py::test_host_cancels_own_active_game for the
    other half (the host ends it)."""
    repo = bound_repo
    result = gd.drive_full_game(repo, "great-dalmuti", round_limit, 80)

    assert result["round_numbers"] == list(range(1, round_limit + 1)), (
        f"exactly {round_limit} round(s) must be played, saw "
        f"{result['round_numbers']}")

    final = repo.load_game(result["game_id"])  # type: ignore[attr-defined]
    assert final.status == "complete", "the game ends after the round limit"
    for s in final.state["standings"]:
        assert s["rounds_played"] == round_limit, (
            f"{s['player_id']} played {s['rounds_played']} of {round_limit} rounds")


@DB
def test_a_malformed_play_is_refused_not_a_server_error(bound_repo: object) -> None:
    """`/dalmuti play abc 1` gets an explanation, not an HTTP 500.

    Found by external review (codex P1 / kimi K-05). `route()` called
    `engine_game.apply_command` bare; `proposal_from_command` raises ValueError
    for a missing, non-integer or out-of-deck rank/count; and `route()` handled
    only `EngineResult.rejection`. So the exception propagated through
    `http_api.plan` into `do_POST`'s catch-all and answered a generic 500.

    The README already warns that `/dalmuti play 3:2` is the natural mistake —
    the colon form is what a rendered button carries and is never typed,
    because both adapters split slash text on whitespace. So the typo the
    documentation anticipates was exactly the one that returned an internal
    error instead of telling the player what went wrong.
    """
    from dalmuti4 import commands as c

    repo = bound_repo
    events = itertools.count()
    gd.create_join_start(repo, "great-dalmuti", 2, events)
    # The malformed-argument path only runs for the seat holding the turn
    # (D-031 made that seat a random draw), so the sweep must act as the
    # dealt leader or authorization answers before parsing ever happens.
    dealt = repo.load_by_channel("C1")  # type: ignore[attr-defined]
    leader_seat = int(dealt.state["current_seat"])  # type: ignore[arg-type]
    leader = str(dealt.state["seats"][leader_seat])  # type: ignore[index]

    for rank, count in (("abc", "1"), ("3:2", "1"), ("99", "1"), ("", "1"),
                        ("²", "1"), ("123", "1")):
        dispatch = c.route(gd.cmd("play", leader, events, seat=str(leader_seat),
                                  rank=rank, count=count))
        assert dispatch.denial is not None, (
            f"play rank={rank!r} count={count!r} must be REFUSED with a "
            f"message; a raise here becomes a 500 at the HTTP boundary")
        assert dispatch.views == (), (
            "a refused play must commit nothing and render nothing")
