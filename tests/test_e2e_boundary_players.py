"""Full games at the BOUNDARY player counts, both variants, end to end.

Drives a whole multi-round game through the real command router against real
PostgreSQL at each variant's minimum and maximum supported seat count — Great
Dalmuti at 4 (GD-004) and 8 (GD-005a), President at 4 and 7 (PR-005) — and proves
the same end-to-end guarantees hold at both extremes:

  * the game reaches status "complete" with an overall winner named;
  * the deck is CONSERVED every round (80 cards for Great Dalmuti, 52 for
    President) — measured at the start of each round, so a card-loss regression in
    the deal or the between-rounds taxation fails loudly; and
  * standings accumulate exactly one finish per player per round, so every
    player's rounds_played equals the round_limit.

These exercise the seat-count edges the single-count full-game acceptance test
(test_full_game_e2e.py) does not: the largest deal (eight seats) and the
president maximum (seven seats), where taxation pairs and turn order span the
widest hierarchy.

# oft: test -> req~dom.dalmuti4.round-lifecycle~1
# oft: test -> req~dom.dalmuti4.command-router~1
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

from support import game_driver as gd

DB = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives full multi-round games through route() against real "
           "PostgreSQL (D-002)",
)


@pytest.fixture
def bound_repo(postgres: object) -> Iterator[object]:
    """A migrated/truncated repo with the deal seed pinned, the installation
    seeded, and route() bound to it."""
    yield gd.setup_repo(postgres)


@DB
@pytest.mark.parametrize(
    "variant_id, expected_deck, n_players",
    [
        ("great-dalmuti", 80, 4),   # GD minimum
        ("great-dalmuti", 80, 8),   # GD maximum
        ("president", 52, 4),         # PR minimum
        ("president", 52, 7),         # PR maximum
    ],
)
def test_boundary_player_count_full_game(bound_repo: object, variant_id: str,
                                         expected_deck: int,
                                         n_players: int) -> None:
    """A full two-round game at a boundary seat count reaches completion with a
    winner; the deck is conserved every round and standings accumulate one finish
    per player per round."""
    from dalmuti4 import commands as c

    repo = bound_repo
    round_limit = 2
    result = gd.drive_full_game(repo, variant_id, round_limit, expected_deck,
                                n_players=n_players)

    # Round numbers incremented across the whole game (1, 2).
    assert result["round_numbers"] == list(range(1, round_limit + 1)), (
        f"round_number must increment each round, saw {result['round_numbers']}")

    # The deck is conserved at the start of every round (deal + taxation neither
    # dropped nor duplicated a card).
    assert result["per_round_deck_totals"] == [expected_deck] * round_limit, (
        f"every round must hold the full {expected_deck}-card deck, saw "
        f"{result['per_round_deck_totals']}")

    # The game is over: persisted complete and no longer the channel's live game.
    final = repo.load_game(result["game_id"])  # type: ignore[attr-defined]
    assert final.status == "complete", "the game must end at status complete"
    assert repo.load_by_channel("C1") is None, (  # type: ignore[attr-defined]
        "a completed game is no longer the channel's live game")

    # Standings accumulated one finish per player per round, for every seat.
    standings = final.state["standings"]
    assert {s["player_id"] for s in standings} == set(result["seats"]), (
        "every seated player has a cumulative standing")
    assert len(standings) == n_players, "one standing row per seated player"
    for s in standings:
        assert s["rounds_played"] == round_limit, (
            f"each player accumulates one finish per round; {s['player_id']} has "
            f"{s['rounds_played']} of {round_limit}")

    # Game over named the overall winner: a public channel announcement fired and
    # the completing commit recorded a game.completed audit naming the winner.
    dispatch = result["dispatch"]
    assert dispatch is not None
    from dalmuti4.contracts import Surface
    assert any(v.surface is Surface.ANNOUNCEMENT and v.audience_id == "channel"
               for v in dispatch.views), (
        "game over delivers a public channel announcement")
    completed = [a for a in dispatch.audit if a.event == "game.completed"]
    assert completed, "the completing commit records a game.completed audit"
    announced_winner = completed[0].detail.get("winner")
    assert announced_winner, "the game-over announcement names a winner"

    # The named winner is the cumulative standings leader (most points, ties
    # broken by player id ascending) — the order roles.update_standings sorts by.
    expected_winner = min(
        standings, key=lambda s: (-int(s["points"]), str(s["player_id"]))
    )["player_id"]
    assert announced_winner == expected_winner, (
        "the announced winner must be the overall standings leader")
    assert announced_winner in result["seats"]

    # A play after completion is refused — the game is no longer live.
    denied = c.route(gd.cmd("play", "p0", result["events"],
                            seat="0", rank="1", count="1"))
    assert denied.denial is not None
    assert "no active game" in denied.denial.lower(), (
        f"a play after game over must be refused, got {denied.denial!r}")
