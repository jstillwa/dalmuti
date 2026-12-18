"""A settled exchange is announced ONCE, by the commit that settled it.

Caught live at a game's end: the game-over commit re-delivered all four
participants their round-3 taxation notices, content byte-identical to the
settlement hours earlier, with the hand line rendered from the current
post-game state. One player read theirs as round-1 taxation in the NEW game.

Root cause is scope, not content. `route` emitted the settle notices on EVERY
`round_over` commit, unconditionally, because an ADVANCING boundary is where the
next round's exchange has just run. Game over is also `round_over` — and it
does NOT advance, so `committed.state` is still the completed round's, still
carrying its `taxation_result`, and the notice went out again.

The distinction the fix rests on, verified against the engine rather than
assumed: `deal_next_round` does not carry `taxation_result` forward, so a state
that has one after an advance got it from THAT advance's settlement. An
advancing boundary's notices are therefore correct and were never duplicates —
only the non-advancing one (game over) re-sent anything.

# oft: test -> req~dom.dalmuti4.taxation~1
# oft: test -> req~ux.presentation~1
"""

from __future__ import annotations

from random import Random

from dalmuti4 import commands as c
from dalmuti4.contracts import AppConfig, GameCommand, GameRecord, Surface, Variant
from dalmuti4.engine import game as eg


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("mattermost",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300, deterministic_seed=5)


class _Repo:
    def __init__(self, state: dict, round_limit: int) -> None:
        self.record = GameRecord("G1", 9, Variant.GREAT_DALMUTI, "active",
                                 dict(state, round_limit=round_limit))
        self.config = _config()
        self.committed: GameRecord | None = None

    def find_event_receipt(self, platform, event_id):
        return None

    def load_by_channel(self, channel_id):
        return self.record

    def write_audit(self, event):
        return None

    def clear_deadline(self, game_id):
        return None

    def delete_board_message(self, game_id):
        return None

    def commit_turn(self, record, expected_version, receipt, audit_events,
                    deadline=None, play=None, retire_board=False):
        self.committed = GameRecord(record.game_id, expected_version + 1,
                                    record.variant, record.status, record.state,
                                    record.game_code)
        self.record = self.committed
        return self.committed


def _round_two_state() -> dict:
    """A playable round 2, dealt by the production dealer — so it carries the
    `taxation_result` the round-1→2 advance really produced."""
    started = {"variant": "great-dalmuti", "seats": ["p0", "p1", "p2", "p3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": 4}
    one = eg.deal_new_game(started, Random(7))
    state = eg.advance_to_next_round(
        dict(one, finish_order=[2, 0, 3, 1], current_seat=None), Random(11))
    assert state.get("taxation_result"), (
        "premise: this state must carry the exchange the advance settled")
    return state


def _one_card_from_going_out(state: dict, round_limit: int) -> tuple:
    """That state reduced so the seat on turn ends the round with one play."""
    seat = int(state["current_seat"])
    hand = {int(r): int(n) for r, n in state["hands"][str(seat)].items()}
    rank = max(hand)
    # Only the acting seat and one other hold cards, and the actor holds a
    # single card: playing it empties its hand, leaving one holder, which ends
    # the round (GD-045).
    other = next(s for s in range(len(state["seats"])) if s != seat)
    reduced = dict(
        state,
        hands={**{str(s): {} for s in range(len(state["seats"]))},
               str(seat): {str(rank): 1}, str(other): {"4": 2}},
        seats_holding_cards=[seat, other],
        finish_order=[s for s in range(len(state["seats"]))
                      if s not in (seat, other)],
        pile={"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
        trick_state="trick_open", manual_pass=True, round_limit=round_limit,
    )
    return reduced, seat, rank


def _play(state: dict, seat: int, rank: int, round_limit: int,
          event: str = "E") -> tuple:
    repo = _Repo(state, round_limit)
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        dispatch = c.route(
            GameCommand(game_id="", channel_id="C1",
                        actor_id=state["seats"][seat], verb="play",
                        args={"rank": str(rank), "count": "1"},
                        event_id=event, platform="mattermost"),
            now="2026-08-18T00:00:00Z")
    finally:
        c.bind_repository(prior)
    return dispatch, repo


def _settle_notices(dispatch) -> list:
    """The private settle notices a dispatch emitted.

    Surface.HAND with `text` SET. Two emitters share that surface — this one and
    `notify_hand_after_acting`, which shows the seat that just played what it
    now holds — and only the taxation notice carries the note explaining WHY the
    hand is being shown (`render_hand` prints `view.text` above the cards). A
    surface-only filter counts the post-play hand as a settle notice, which is
    how this helper first mis-read an ordinary turn.
    """
    return [v for v in dispatch.views
            if v.surface is Surface.HAND and v.text]


# --- the defect ------------------------------------------------------------


def test_the_game_over_commit_re_announces_nothing() -> None:
    """The live defect. Game over is `round_over` but does NOT advance, so the
    committed state is still the finished round's and still carries its
    exchange. Announcing it there sends every participant a second copy of a
    settlement that happened rounds ago, with a hand line rendered from the
    post-game state — which is how one read as round-1 taxation in a new game.
    """
    state, seat, rank = _one_card_from_going_out(_round_two_state(),
                                                 round_limit=2)

    dispatch, repo = _play(state, seat, rank, round_limit=2)

    assert dispatch.denial is None, dispatch.denial
    assert repo.committed.status == "complete", (
        f"premise: this must be the GAME-OVER commit; got "
        f"{repo.committed.status!r}")
    assert repo.committed.state.get("taxation_result"), (
        "premise: the stale record must still be in state — that is the whole "
        "hazard, and a fix that merely cleared it would be a different fix")
    assert _settle_notices(dispatch) == [], (
        f"game over settles no exchange, so it announces none; got "
        f"{[v.audience_id for v in _settle_notices(dispatch)]}")


def test_an_ordinary_commit_after_a_settlement_re_announces_nothing() -> None:
    """The same rule one step earlier: the exchange is old news by the next
    turn, and every turn re-announcing it would bury the game in duplicates."""
    state = _round_two_state()
    seat = int(state["current_seat"])
    rank = max(int(r) for r in state["hands"][str(seat)])

    dispatch, _ = _play(dict(state, manual_pass=True), seat, rank,
                        round_limit=4)

    assert dispatch.denial is None, dispatch.denial
    assert _settle_notices(dispatch) == [], (
        f"an ordinary play settles nothing; got "
        f"{[v.audience_id for v in _settle_notices(dispatch)]}")


# --- what must keep working ------------------------------------------------


def test_an_advancing_boundary_still_announces_its_new_exchange() -> None:
    """The behaviour the unconditional call existed for, and the half that was
    never broken: an advancing boundary re-deals and runs the next round's
    taxation in the same commit, so its notices are that round's — not a
    repeat. `deal_next_round` clears `taxation_result`, so a result present
    after an advance can only have come from that advance."""
    state, seat, rank = _one_card_from_going_out(_round_two_state(),
                                                 round_limit=4)

    dispatch, repo = _play(state, seat, rank, round_limit=4)

    assert dispatch.denial is None, dispatch.denial
    assert repo.committed.status == "active", "premise: this must ADVANCE"
    assert repo.committed.state["round_number"] == 3
    notices = _settle_notices(dispatch)
    assert notices, "the new round's traders must be told what moved"
    told = {v.audience_id for v in notices}
    exchanged = {state["seats"][int(k)]
                 for k, moved in repo.committed.state["taxation_result"].items()
                 if moved.get("gave") or moved.get("got")}
    assert told == exchanged, (
        f"exactly the seats that traded, and this round's: told {told}, "
        f"traded {exchanged}")


def test_a_chosen_exchange_is_announced_on_the_commit_that_settles_it() -> None:
    """The taxation-choice path. Its advance returns UNTAXED with no result at
    all, so the boundary announces nothing; the notice belongs to the final
    `tax` commit, which is where the engine marks the settlement."""
    started = {"variant": "great-dalmuti", "seats": ["p0", "p1", "p2", "p3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": 4,
               "taxation_choice": True}
    one = eg.deal_new_game(started, Random(7))
    paused = eg.advance_to_next_round(
        dict(one, finish_order=[2, 0, 3, 1], current_seat=None), Random(11))
    assert not paused.get("taxation_result"), (
        "premise: a paused advance settles nothing yet")

    # Answer every owed pick; only the LAST commit settles.
    seen: list[int] = []
    repo = _Repo(paused, 4)
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        step = 0
        while repo.record.state.get("taxation_window"):
            window = repo.record.state["taxation_window"]
            seat = int(sorted(window, key=int)[0])
            hand = {int(r): int(n) for r, n
                    in repo.record.state["hands"][str(seat)].items()}
            picked = {int(r): int(n) for r, n
                      in (repo.record.state.get("taxation_chosen") or {})
                      .get(str(seat), {}).items()}
            rank = max(r for r, n in hand.items() if n - picked.get(r, 0) > 0)
            step += 1
            dispatch = c.route(
                GameCommand(game_id="", channel_id="C1",
                            actor_id=paused["seats"][seat], verb="tax",
                            args={"rank": str(rank)}, event_id=f"E-{step}",
                            platform="mattermost"),
                now="2026-08-18T00:00:00Z")
            assert dispatch.denial is None, dispatch.denial
            seen.append(len(_settle_notices(dispatch)))
    finally:
        c.bind_repository(prior)

    assert sum(1 for n in seen if n) == 1, (
        f"exactly one commit announces the exchange; got per-commit notice "
        f"counts {seen}")
    assert seen[-1] > 0, (
        f"and it is the commit that CLOSED the window; got {seen}")
