"""Reusable full-stack game driver for the comprehensive e2e + edge suite.

Drives games through the REAL command router (`commands.route`) against real
PostgreSQL, leaning on the engine's OWN legality (`enumerate_legal_plays`) to
choose a legal action each turn — so the driver never encodes a private notion of
what is playable: it reads the current seat's real hand and either leads/beats
with a legal set or passes when it holds none.

Extracted from tests/test_full_game_e2e.py (Piece 5-2) so every edge-case suite
shares one proven driver instead of copying the loop (DRY). The pinned SEED makes
the deal — and therefore the whole game — reproducible, which is what lets the
per-round taxation and conservation spot-checks compare against a fixed deal.

Every round-driving loop is bounded (`MAX_STEPS`): a driver that cannot make
legal progress fails loudly rather than hanging.
"""

from __future__ import annotations

import itertools
from dataclasses import replace

from dalmuti4.contracts import GameCommand, Variant
from dalmuti4.engine.validation import Pile, enumerate_legal_plays

# A pinned seed makes both the deal and (therefore) the whole game reproducible.
SEED = 424242

# Bound every round-driving loop so a driver that cannot make legal progress
# fails loudly instead of hanging. A round sheds at most `deck` cards, with at
# most a full pass cycle between plays; this is generously above the worst case
# for either variant's largest (eight-seat) deal.
MAX_STEPS = 4000


def cmd(verb: str, actor: str, events: "itertools.count[int]",
        channel: str = "C1", *, platform: str = "slack", game_id: str = "",
        expected_version: int | None = None, **args: object) -> GameCommand:
    """One command with a fresh, unique event id (so no route() call replays a
    prior receipt). Argument values are stringified — the router parses them.

    `platform`, `game_id` and `expected_version` are keyword-only, so a game
    argument that happened to share one of those names (e.g. a variant
    literally called "platform") lands in `**args` rather than silently
    binding to the wrong parameter.

    `platform`, `game_id` and `expected_version` default to the plain Slack
    shape: no game-id claim, no version claim. Pass all three explicitly to
    produce what a real Mattermost button actually sends — every press
    carries BOTH a signed `game_id` and an `expected_version` together
    (`src/dalmuti4/adapters/mattermost.py`'s `to_command`,
    `GameCommand(game_id=game_id, ..., expected_version=...)` in the same
    call) — never an `expected_version` claim with no game_id, which no real
    adapter path produces (tests/support/contracts/fixture-parity.md: a
    fixture must build such a command through this driver rather than
    hand-rolling one no adapter path is otherwise seen producing)."""
    return GameCommand(
        game_id=game_id, channel_id=channel, actor_id=actor, verb=verb,
        args={k: str(v) for k, v in args.items()},
        event_id=f"E{next(events)}", platform=platform,
        expected_version=expected_version)


def seed_installation(repo: object, installation_id: str = "I1",
                      workspace_id: str = "W1", platform: str = "slack") -> None:
    """Insert the workspace installation a create resolves against."""
    with repo.connection() as conn:  # type: ignore[attr-defined]
        conn.execute(
            "INSERT INTO installations (installation_id, platform, workspace_id, "
            "bot_token_ref) VALUES (%s, %s, %s, 'ref')",
            (installation_id, platform, workspace_id),
        )


def setup_repo(repo: object, *, seed: int | None = SEED) -> object:
    """Pin the deal seed (deterministic where it matters), seed the installation,
    and bind the repository route() commits through. Returns the repo."""
    from dalmuti4 import commands as c

    if seed is not None:
        repo.config = replace(repo.config,  # type: ignore[attr-defined]
                              deterministic_seed=seed)
    seed_installation(repo)
    c.bind_repository(repo)  # type: ignore[arg-type]
    return repo


def int_hand(str_hand: dict) -> dict[int, int]:
    """A stored str-keyed hand ({"5": 1}) as the int-keyed shape the legality
    enumerator consumes ({5: 1})."""
    return {int(rank): int(count) for rank, count in str_hand.items()}


def pile_of(state: dict) -> Pile:
    p = state["pile"]
    return Pile(is_open=bool(p["is_open"]), rank=int(p["rank"]),
                count=int(p["count"]), played_by_seat=int(p["played_by_seat"]))


def choose_action(variant: Variant, state: dict, seat: int) -> tuple[str, dict]:
    """Pick a LEGAL action for `seat` from the engine's own enumeration.

    When the pile stands the seat plays a legal beat if it holds one, else
    passes. To drive the round to its end quickly the choice sheds the largest
    legal set (tie-broken toward the lower rank), so hands empty and seats go out
    without wasted cycles.
    """
    hand = int_hand(state["hands"][str(seat)])
    legal = enumerate_legal_plays(variant, hand, pile_of(state), seat)
    if legal:
        best = max(legal, key=lambda pr: (pr.count + pr.wilds, -pr.rank))
        return "play", {"seat": str(seat), "rank": str(best.rank),
                        "count": str(best.count), "wilds": str(best.wilds)}
    return "pass", {"seat": str(seat)}


def players(n: int) -> tuple[str, ...]:
    """The canonical player ids p0..p{n-1}; p0 is the creator/host."""
    return tuple(f"p{i}" for i in range(n))


def play_by_code(actor: str, event_id: str, code: str, rank: object,
                 count: object, *, channel: str = "D1",
                 platform: str = "mattermost",
                 workspace_id: str = "W1") -> GameCommand:
    """A play addressed by game code, the DM shape both adapters parse.

    Mirrors production exactly: the top-level `game_id` stays empty and the
    code travels as `args["game_id"]` (`src/dalmuti4/adapters/mattermost.py`'s
    named-game branches and `src/dalmuti4/adapters/slack.py`'s single
    `args["game_id"] = named` site) - and the command carries the
    caller's installation binding `args["workspace_id"]`, which every
    parsed command seeds from the platform's team id
    (`= {"workspace_id": team_id}` in both adapters), so named-game
    resolution stays inside the authenticated installation.
    """
    return GameCommand(
        game_id="", channel_id=channel, actor_id=actor, verb="play",
        args={"rank": str(rank), "count": str(count), "game_id": str(code),
              "workspace_id": workspace_id},
        event_id=event_id, platform=platform)


def tax_two_ranks(actor: str, event_id: str, rank: object, rank2: object, *,
                  channel: str = "C1",
                  platform: str = "mattermost") -> GameCommand:
    """A taxation pick naming two ranks in one command.

    Mirrors the Mattermost parser's president-faces double pick, which emits
    `args["rank2"] = ranks[1]` alongside `args["rank"]`
    (`src/dalmuti4/adapters/mattermost.py`)."""
    return GameCommand(
        game_id="", channel_id=channel, actor_id=actor, verb="tax",
        args={"rank": str(rank), "rank2": str(rank2)},
        event_id=event_id, platform=platform)


def create_join_start(repo: object, variant_id: str, round_limit: int,
                      events: "itertools.count[int]", *, n_players: int = 4,
                      channel: str = "C1", workspace_id: str = "W1"
                      ) -> tuple[str, dict]:
    """create -> join to `n_players` -> host start, all through route().

    Returns `(game_id, round_one_hands)` — the freshly dealt round-one hands are
    captured so a later round's taxation spot-check can compare against them (the
    pinned seed deals every round identically before taxing).
    """
    from dalmuti4 import commands as c

    roster = players(n_players)
    created = c.route(cmd("create", roster[0], events, channel=channel,
                          variant=variant_id, workspace_id=workspace_id,
                          round_limit=round_limit))
    assert created.denial is None, created.denial
    game_id = repo.load_by_channel(channel).game_id  # type: ignore[attr-defined]

    for player in roster[1:]:
        joined = c.route(cmd("join", player, events, channel=channel))
        assert joined.denial is None, f"join {player}: {joined.denial}"

    started = c.route(cmd("start", roster[0], events, channel=channel))
    assert started.denial is None, started.denial

    active = repo.load_game(game_id)  # type: ignore[attr-defined]
    assert active.status == "active"
    assert active.state["current_seat"] in range(n_players), (
        "round one leads at a random valid seat (D-031)")
    assert len(active.state["seats"]) == n_players
    return game_id, dict(active.state["hands"])


def deck_total(state: dict) -> int:
    """The total cards held across every seat in `state` (conservation check)."""
    return sum(sum(int(v) for v in hand.values())
               for hand in state["hands"].values())


def play_round_to_completion(repo: object, game_id: str, variant: Variant,
                             events: "itertools.count[int]", channel: str = "C1"
                             ) -> tuple[object, object, list[int]]:
    """Play the current round through route() until it ends.

    Returns `(record_after, last_dispatch, observed_finish_order)` where
    `record_after` is the game once this round has ended — the freshly advanced
    next round (status "active", higher round_number) or the finished game
    (status "complete") — and `observed_finish_order` is the finish order seen
    just before the round-ending action. Fails loudly rather than looping forever.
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

        verb, args = choose_action(variant, state, int(seat))
        actor = str(state["seats"][int(seat)])
        dispatch = c.route(cmd(verb, actor, events, channel=channel, **args))
        assert dispatch.denial is None, (
            f"legal {verb} for seat {seat} was refused: {dispatch.denial}")
        last_dispatch = dispatch

        after = repo.load_game(game_id)  # type: ignore[attr-defined]
        if (after.status == "complete"
                or int(after.state.get("round_number", 1)) != start_round):
            return after, dispatch, observed_finish
    raise AssertionError(
        f"round did not complete within {MAX_STEPS} steps — the driver could "
        f"not drive the trick cycle to a finish")


def play_to_game_over(repo: object, game_id: str, variant: Variant,
                      events: "itertools.count[int]", channel: str = "C1"
                      ) -> object:
    """Resume a game mid-flight and drive every remaining round to completion.

    Bounded across rounds; returns the completed GameRecord. Used by edge tests
    that mutate a game (e.g. a scheduler auto-pass) and then need to prove the
    game still progresses to a clean finish.
    """
    for _ in range(MAX_STEPS):
        rec = repo.load_game(game_id)  # type: ignore[attr-defined]
        if rec.status == "complete":
            return rec
        play_round_to_completion(repo, game_id, variant, events, channel)
    raise AssertionError("game never reached completion within the step bound")


def drive_full_game(repo: object, variant_id: str, round_limit: int,
                    expected_deck: int, *, n_players: int = 4,
                    channel: str = "C1") -> dict:
    """Play a full multi-round game to completion and return observations.

    The returned dict carries `round_numbers`, `per_round_deck_totals` (the
    conserved deck size measured at the start of every round), the completing
    `dispatch`, the `final_state`, `seats`, and the still-open `events` counter.
    """
    variant = Variant(variant_id)
    events: "itertools.count[int]" = itertools.count()

    game_id, round_one_hands = create_join_start(
        repo, variant_id, round_limit, events, n_players=n_players,
        channel=channel)

    round_numbers: list[int] = []
    per_round_deck: list[int] = []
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
        per_round_deck.append(deck_total(state))

        if rn > 1:
            # A non-first round is dealt fresh, taxed, and led by the top role.
            assert state["hands"] != round_one_hands, (
                "automatic taxation must have moved at least one card versus the "
                "identical pre-tax deal")
            assert prev_finish, "the prior round must have recorded a finish order"
            assert state["current_seat"] == prev_finish[0], (
                "the first finisher (top role) must lead the taxed round")
            assert state["current_seat"] in state["seats_holding_cards"]

        final_rec, dispatch, observed_finish = play_round_to_completion(
            repo, game_id, variant, events, channel)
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
        "per_round_deck_totals": per_round_deck,
        "dispatch": completing_dispatch,
        "events": events,
        "seats": list(final_state.get("seats", [])),
        "expected_deck": expected_deck,
    }
