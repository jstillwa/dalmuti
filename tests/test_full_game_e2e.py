"""Full-game end-to-end: drive route() through a MULTI-ROUND game to completion.

This is the multi-round loop's acceptance test. It plays a whole game through
the real command router against real PostgreSQL — create -> join -> start ->
(play a round to its end -> role assignment + automatic taxation into the next
round) -> ... -> game over — and asserts the loop's guarantees end to end for
BOTH shipped variants:

  * round_number increments round over round;
  * every non-first round is dealt fresh, taxed (a card provably moved versus
    the pre-tax deal), and led by the top role (the prior round's first
    finisher);
  * standings accumulate one finish per player per round;
  * at the round_limit the game reaches status "complete" with the overall
    winner named in the game-over announcement; and
  * a play submitted after completion is refused (the completed game is no
    longer live, so route() answers "no active game").

The harness leans on the engine's OWN legality — `enumerate_legal_plays` — to
choose a legal action each turn, so it never encodes a private notion of what is
playable: it reads the current seat's real hand, and either leads/beats with a
legal set or passes when it holds none. The deal is pinned to a seed so the
per-round taxation spot-check can compare against a reproducible pre-tax deal.

# oft: test -> req~dom.dalmuti4.round-lifecycle~1
# oft: test -> req~dom.dalmuti4.command-router~1
"""

from __future__ import annotations

import itertools
import os
from dataclasses import replace
from typing import Iterator

import pytest

from dalmuti4.contracts import GameCommand, Surface, Variant
from dalmuti4.engine.validation import Pile, enumerate_legal_plays

# A pinned seed makes both the deal and (therefore) the whole game reproducible,
# which is what lets the taxation spot-check below compare an advanced round's
# hands against the round's pre-tax deal without reconstructing the shuffle.
SEED = 424242

# Bound every round-driving loop so a harness that cannot make legal progress
# fails loudly instead of hanging. A round sheds at most `deck` cards, with at
# most a full pass cycle between plays, so this is generously above the worst
# case for either variant's four-seat deal.
MAX_STEPS = 2000

MIN_SEATS = 4  # both variants' minimum (GD-004, PR-005)


def _cmd(verb: str, actor: str, events: "itertools.count[int]",
         channel: str = "C1", **args: str) -> GameCommand:
    """One command with a fresh, unique event id (so no route() call replays a
    prior receipt)."""
    return GameCommand(game_id="", channel_id=channel, actor_id=actor, verb=verb,
                       args=args, event_id=f"E{next(events)}", platform="slack")


def _seed_installation(repo: object) -> None:
    with repo.connection() as conn:  # type: ignore[attr-defined]
        conn.execute(
            "INSERT INTO installations (installation_id, platform, workspace_id, "
            "bot_token_ref) VALUES ('I1', 'slack', 'W1', 'ref')"
        )


def _int_hand(str_hand: dict) -> dict[int, int]:
    """A stored str-keyed hand ({"5": 1}) as the int-keyed shape the legality
    enumerator consumes ({5: 1})."""
    return {int(rank): int(count) for rank, count in str_hand.items()}


def _pile_of(state: dict) -> Pile:
    p = state["pile"]
    return Pile(is_open=bool(p["is_open"]), rank=int(p["rank"]),
                count=int(p["count"]), played_by_seat=int(p["played_by_seat"]))


def _choose_action(variant: Variant, state: dict, seat: int) -> tuple[str, dict]:
    """Pick a LEGAL action for `seat` from the engine's own enumeration.

    When the pile is open the seat must lead — the enumeration always offers at
    least one lead, so a legal play is always chosen. When the pile stands the
    seat plays a legal beat if it holds one, else passes. To drive the round to
    its end quickly the choice sheds the largest legal set (tie-broken toward the
    lower rank), so hands empty and seats go out without wasted cycles.
    """
    hand = _int_hand(state["hands"][str(seat)])
    legal = enumerate_legal_plays(variant, hand, _pile_of(state), seat)
    if legal:
        best = max(legal, key=lambda pr: (pr.count + pr.wilds, -pr.rank))
        return "play", {"seat": str(seat), "rank": str(best.rank),
                        "count": str(best.count), "wilds": str(best.wilds)}
    return "pass", {"seat": str(seat)}


def _play_round_to_completion(repo: object, game_id: str, variant: Variant,
                              events: "itertools.count[int]"
                              ) -> tuple[object, object, list[int]]:
    """Play the current round through route() until it ends.

    Returns `(record_after, last_dispatch, observed_finish_order)` where
    `record_after` is the game once this round has ended — either the freshly
    advanced next round (status "active", a higher round_number) or the finished
    game (status "complete") — and `observed_finish_order` is the finish order
    seen just before the round-ending action (its head is the round's first
    finisher, which the next round seats to lead).

    Fails loudly rather than looping forever if it cannot make legal progress.
    """
    from dalmuti4 import commands as c

    last_dispatch: object = None
    observed_finish: list[int] = []
    for _ in range(MAX_STEPS):
        rec = repo.load_game(game_id)  # type: ignore[attr-defined]
        if rec.status == "complete":
            return rec, last_dispatch, observed_finish
        state = rec.state
        start_round = int(state.get("round_number", 1))
        seat = state.get("current_seat")
        assert seat is not None, (
            "an active round must always name a current seat to act")
        observed_finish = [int(s) for s in state.get("finish_order", [])]

        verb, args = _choose_action(variant, state, int(seat))
        actor = str(state["seats"][int(seat)])
        dispatch = c.route(_cmd(verb, actor, events, **args))
        assert dispatch.denial is None, (
            f"legal {verb} for seat {seat} was refused: {dispatch.denial}")
        last_dispatch = dispatch

        after = repo.load_game(game_id)  # type: ignore[attr-defined]
        if (after.status == "complete"
                or int(after.state.get("round_number", 1)) != start_round):
            return after, dispatch, observed_finish
    raise AssertionError(
        f"round did not complete within {MAX_STEPS} steps — the harness could "
        f"not drive the trick cycle to a finish")


def _create_join_start(repo: object, variant_id: str, round_limit: int,
                       events: "itertools.count[int]") -> tuple[str, dict]:
    """create -> join to the four-seat minimum -> host start, all through
    route(). Returns `(game_id, round_one_hands)` — the freshly dealt round-one
    hands are captured so the round-two taxation spot-check can compare against
    them (the pinned seed deals every round identically before taxing)."""
    from dalmuti4 import commands as c

    created = c.route(_cmd("create", "p0", events, variant=variant_id,
                           workspace_id="W1", round_limit=str(round_limit)))
    assert created.denial is None, created.denial
    game_id = repo.load_by_channel("C1").game_id  # type: ignore[attr-defined]

    for player in ("p1", "p2", "p3"):
        joined = c.route(_cmd("join", player, events))
        assert joined.denial is None, f"join {player}: {joined.denial}"

    started = c.route(_cmd("start", "p0", events))
    assert started.denial is None, started.denial

    active = repo.load_game(game_id)  # type: ignore[attr-defined]
    assert active.status == "active"
    assert active.state["current_seat"] in range(MIN_SEATS), (
        "round one leads at a random valid seat (D-031)")
    assert len(active.state["seats"]) == MIN_SEATS
    return game_id, dict(active.state["hands"])


def _drive_full_game(repo: object, variant_id: str, round_limit: int,
                     expected_deck: int) -> dict:
    """Play a full multi-round game to completion and return the observations
    the per-variant assertions check."""
    variant = Variant(variant_id)
    events: "itertools.count[int]" = itertools.count()

    game_id, round_one_hands = _create_join_start(repo, variant_id, round_limit,
                                                  events)

    round_numbers: list[int] = []
    prev_finish: list[int] = []
    completing_dispatch: object = None
    final_state: dict = {}

    for _ in range(round_limit + 2):  # a small guard above round_limit rounds
        rec = repo.load_game(game_id)  # type: ignore[attr-defined]
        assert rec.status == "active", (
            f"a round should start active, got {rec.status}")
        state = rec.state
        rn = int(state.get("round_number", 1))
        round_numbers.append(rn)

        if rn > 1:
            # A non-first round is dealt fresh, taxed, and led by the top role.
            total = sum(sum(h.values()) for h in state["hands"].values())
            assert total == expected_deck, (
                f"round {rn} must be dealt the full conserved {expected_deck}-"
                f"card deck, got {total}")
            # Taxation spot-check: with the pinned seed every round deals the
            # same pre-tax hands, so an advanced round differing from round one's
            # deal proves automatic taxation actually moved cards.
            assert state["hands"] != round_one_hands, (
                "automatic taxation must have moved at least one card versus the "
                "identical pre-tax deal")
            # Top role leads: the new leader is the prior round's first finisher.
            assert prev_finish, "the prior round must have recorded a finish order"
            assert state["current_seat"] == prev_finish[0], (
                "the first finisher (top role) must lead the taxed round")
            assert state["current_seat"] in state["seats_holding_cards"]

        final_rec, dispatch, observed_finish = _play_round_to_completion(
            repo, game_id, variant, events)
        prev_finish = observed_finish

        if final_rec.status == "complete":
            completing_dispatch = dispatch
            final_state = final_rec.state
            break
        assert int(final_rec.state.get("round_number", 1)) == rn + 1, (
            "an unfinished game must advance to exactly the next round")
    else:
        raise AssertionError("game never reached completion within round_limit")

    return {
        "game_id": game_id,
        "final_state": final_state,
        "round_numbers": round_numbers,
        "dispatch": completing_dispatch,
        "events": events,
        "seats": list(final_state.get("seats", [])),
    }


@pytest.fixture
def seeded_postgres(postgres: object) -> Iterator[object]:
    """The migrated/truncated test repository with a pinned deal seed and the
    installation seeded, bound as the process repository route() commits
    through."""
    from dalmuti4 import commands as c

    postgres.config = replace(postgres.config,  # type: ignore[attr-defined]
                              deterministic_seed=SEED)
    _seed_installation(postgres)
    c.bind_repository(postgres)  # type: ignore[arg-type]
    yield postgres


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives a full multi-round game through route() against real "
           "PostgreSQL (D-002)",
)
@pytest.mark.parametrize(
    "variant_id, expected_deck",
    [("great-dalmuti", 80), ("president", 52)],
)
def test_full_game_plays_to_completion(seeded_postgres: object, variant_id: str,
                                       expected_deck: int) -> None:
    """A full two-round game plays to `status="complete"` with a winner named,
    for BOTH variants: round numbers increment, later rounds are dealt + taxed +
    top-role-led, standings accumulate, and a play after completion is refused.
    """
    from dalmuti4 import commands as c

    repo = seeded_postgres
    round_limit = 2
    result = _drive_full_game(repo, variant_id, round_limit, expected_deck)

    # Round numbers incremented across the whole game (1, 2).
    assert result["round_numbers"] == list(range(1, round_limit + 1)), (
        f"round_number must increment each round, saw {result['round_numbers']}")

    # The game is over: persisted complete, and no longer live.
    final = repo.load_game(result["game_id"])  # type: ignore[attr-defined]
    assert final.status == "complete", "the game must end at status complete"
    assert repo.load_by_channel("C1") is None, (  # type: ignore[attr-defined]
        "a completed game is no longer the channel's live game")

    # Standings accumulated one finish per player per round.
    standings = final.state["standings"]
    assert {s["player_id"] for s in standings} == set(result["seats"]), (
        "every seated player has a cumulative standing")
    for s in standings:
        assert s["rounds_played"] == round_limit, (
            f"each player accumulates one finish per round; {s['player_id']} has "
            f"{s['rounds_played']} of {round_limit}")

    # Game over named the overall winner: a public channel announcement was
    # emitted and the completing commit recorded the winner durably.
    dispatch = result["dispatch"]
    assert dispatch is not None
    assert any(v.surface is Surface.ANNOUNCEMENT and v.audience_id == "channel"
               for v in dispatch.views), (
        "game over delivers a public channel announcement")
    completed = [a for a in dispatch.audit if a.event == "game.completed"]
    assert completed, "the completing commit records a game.completed audit"
    announced_winner = completed[0].detail.get("winner")
    assert announced_winner, "the game-over announcement names a winner"

    # The named winner is the cumulative standings leader (most points, ties
    # broken by player id) — the same rule roles.update_standings sorts by.
    expected_winner = min(
        standings, key=lambda s: (-int(s["points"]), str(s["player_id"]))
    )["player_id"]
    assert announced_winner == expected_winner, (
        "the announced winner must be the overall standings leader")
    assert announced_winner in result["seats"]

    # A play after completion is refused — the game is no longer live.
    denied = c.route(_cmd("play", "p0", result["events"],
                          seat="0", rank="1", count="1"))
    assert denied.denial is not None
    assert "no active game" in denied.denial.lower(), (
        f"a play after game over must be refused, got {denied.denial!r}")
