"""Gate for lobby-verb dispatch through the engine facade and the new-game
deal converter.

Verify method: the engine facade (game.apply_command) turns lobby verbs
(join/leave/start/cancel) into lobby state transitions, and deal_new_game
converts a started lobby into a playable round-one state that the play path
accepts. These wire the already-tested lobby state machine
(tests/test_gate_dom_lobby.py) and dealer (tests/test_gate_dom_deal.py) into
the facade; this module does not re-prove their internals.

# oft: test -> req~dom.dalmuti4.lobby~1
# oft: test -> req~dom.dalmuti4.deal~1
"""

from __future__ import annotations

from random import Random

from dalmuti4.contracts import GameCommand, Variant
from dalmuti4.engine import game as g
from dalmuti4.engine.deck import build_deck


def command(verb: str, actor: str = "p0", **args: str) -> GameCommand:
    return GameCommand(game_id="G1", channel_id="C1", actor_id=actor, verb=verb,
                       args=args, event_id="E1", platform="slack")


def open_four() -> dict[str, object]:
    """An open 4-seat Great-Dalmuti lobby, built through the facade: p0 opens
    (and hosts), p1/p2/p3 join."""
    state = g.open_new_lobby("C1", "p0", Variant.GREAT_DALMUTI, None)
    for p in ("p1", "p2", "p3"):
        state = g.apply_command(state, command("join", actor=p)).state
    return state


def started_four() -> dict[str, object]:
    """A 4-seat lobby the host has started (lobby_state 'started')."""
    return g.apply_command(open_four(), command("start", actor="p0")).state


# --- open_new_lobby ---------------------------------------------------------

def test_open_new_lobby_seats_creator_as_host() -> None:
    """open_new_lobby seats the creator at 0, makes them host, and opens."""
    state = g.open_new_lobby("C1", "p0", Variant.GREAT_DALMUTI, 5)

    assert state["seats"] == ["p0"]
    assert state["host_seat"] == 0
    assert state["lobby_state"] == "open"
    assert state["variant"] == "great-dalmuti"
    assert state["round_limit"] == 5


# --- apply_command lobby dispatch -------------------------------------------

def test_join_adds_a_seat() -> None:
    """A join against an open lobby seats the new player and stays open."""
    result = g.apply_command(g.open_new_lobby("C1", "p0", Variant.GREAT_DALMUTI,
                                              None),
                             command("join", actor="p1"))

    assert result.rejection is None
    assert result.state["seats"] == ["p0", "p1"]
    assert result.state["lobby_state"] == "open"


def test_leave_releases_a_seat() -> None:
    """A leave releases the seat and keeps the lobby open."""
    result = g.apply_command(open_four(), command("leave", actor="p3"))

    assert result.rejection is None
    assert "p3" not in result.state["seats"]  # type: ignore[operator]


def test_start_below_minimum_is_rejected_naming_the_minimum() -> None:
    """A start below min_players is refused, naming the minimum, and the lobby
    stays open (state unchanged)."""
    three = g.open_new_lobby("C1", "p0", Variant.GREAT_DALMUTI, None)
    for p in ("p1", "p2"):
        three = g.apply_command(three, command("join", actor=p)).state

    result = g.apply_command(three, command("start", actor="p0"))

    assert result.rejection is not None
    assert "4" in result.rejection.reason
    assert result.rejection.clause_id == "req~dom.dalmuti4.lobby~1"
    assert result.state is three, "a refused start returns the input state object"


def test_non_host_start_is_rejected() -> None:
    """Only the host may start; a seated non-host is refused and the lobby is
    left open (state unchanged)."""
    lobby_state = open_four()

    result = g.apply_command(lobby_state, command("start", actor="p1"))

    assert result.rejection is not None
    assert "host" in result.rejection.reason.lower()
    assert result.state is lobby_state, "a refused start returns the input state"


def test_host_start_returns_a_started_state_with_announcement() -> None:
    """A host start at/above minimum marks the lobby started and announces the
    game start, without dealing (no hands yet)."""
    result = g.apply_command(open_four(), command("start", actor="p0"))

    assert result.rejection is None
    assert result.state["lobby_state"] == "started"
    assert result.state["seats"] == ["p0", "p1", "p2", "p3"]
    assert any("starting" in a for a in result.announcements)
    assert "hands" not in result.state, "start freezes the roster but does not deal"


def test_host_cancel_cancels_the_lobby() -> None:
    """The host may cancel an open lobby."""
    result = g.apply_command(open_four(), command("cancel", actor="p0"))

    assert result.rejection is None
    assert result.state["lobby_state"] == "cancelled"


def test_lobby_verb_against_a_started_state_is_rejected() -> None:
    """A lobby verb against an already-started state is refused sensibly, and
    the state is returned unchanged."""
    started = started_four()

    result = g.apply_command(started, command("join", actor="p9"))

    assert result.rejection is not None
    assert "already started" in result.rejection.reason
    assert result.state is started


def test_lobby_verb_against_a_stateless_dict_is_rejected() -> None:
    """A lobby verb against a state with no open lobby (e.g. a playing state,
    which carries no 'open' lobby_state) is refused rather than crashing."""
    playing_like = {"variant": "great-dalmuti", "seats": ["p0"]}

    result = g.apply_command(playing_like, command("start", actor="p0"))

    assert result.rejection is not None
    assert result.state is playing_like


def test_claim_host_is_routable_and_seats_the_claimant() -> None:
    """req~dom.dalmuti4.lobby~1's "absent host" obstacle requires a started
    game's host controls become
    claimable by any seated player, and `pacing.notify_host_escalated` ANNOUNCES that to the
    channel on every escalation. An engine function no verb can reach does not
    discharge that obligation — the announcement must have a true referent."""
    from dalmuti4 import commands as c

    assert c.resolve_handler("claim_host") is not None, (
        "claim_host must be a routable verb; the escalation announcement "
        "promises players they can use it")

    state: dict[str, object] = {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1", "p2", "p3"],
        "lobby_state": "started",
        "host_seat": None,          # the state host_inactive leaves behind
        "current_seat": 0,
    }
    result = g.apply_command(state, command("claim_host", actor="p2"))

    assert result.rejection is None, (
        f"a seated player must be able to claim an absent host: {result.rejection}")
    assert result.state["host_seat"] == 2, (
        "the claiming player's seat becomes the host seat")


def test_claim_host_refuses_a_non_seated_actor() -> None:
    """Only a seated player may claim; a channel bystander may not."""
    state: dict[str, object] = {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1", "p2", "p3"],
        "lobby_state": "started",
        "host_seat": None,
        "current_seat": 0,
    }
    result = g.apply_command(state, command("claim_host", actor="p9"))

    assert result.rejection is not None, "a non-seated actor must be refused"
    assert result.state["host_seat"] is None, "a refused claim seats nobody"


# --- deal_new_game: deterministic, conserving, str-keyed --------------------

def test_deal_new_game_is_deterministic_given_a_seed() -> None:
    """Same started state and same seed -> identical hands; a different seed
    -> different hands (the RNG is injected, not ambient)."""
    started = started_four()

    first = g.deal_new_game(started, Random(42))
    second = g.deal_new_game(started, Random(42))
    other = g.deal_new_game(started, Random(43))

    assert first["hands"] == second["hands"]
    assert first["hands"] != other["hands"]


def test_deal_new_game_conserves_the_deck_and_balances_hands() -> None:
    """Every card is dealt exactly once and hand sizes differ by at most one;
    hands are str-keyed at both levels (seat index and rank)."""
    playable = g.deal_new_game(started_four(), Random(7))
    hands = playable["hands"]

    union: dict[int, int] = {}
    for hand in hands.values():  # type: ignore[union-attr]
        for rank, count in hand.items():
            union[int(rank)] = union.get(int(rank), 0) + count
    assert union == build_deck(Variant.GREAT_DALMUTI)

    sizes = [sum(h.values()) for h in hands.values()]  # type: ignore[union-attr]
    assert max(sizes) - min(sizes) <= 1

    assert all(isinstance(k, str) for k in hands)  # type: ignore[union-attr]
    assert all(isinstance(rk, str)
               for h in hands.values()  # type: ignore[union-attr]
               for rk in h)


def test_deal_new_game_leader_is_a_random_valid_seat_and_shape_matches() -> None:
    """Round 1 leads at a RANDOM seat (D-031): the leader is always a valid
    seat index, is pinned by the seed, and varies across seeds; taxation is
    skipped (seats stay in join order), and the state carries exactly the
    playable shape."""
    started = started_four()
    playable = g.deal_new_game(started, Random(1))

    assert playable["current_seat"] in range(4)
    assert (g.deal_new_game(started, Random(1))["current_seat"]
            == playable["current_seat"]), "same seed draws the same leader"
    leaders = {g.deal_new_game(started, Random(s))["current_seat"]
               for s in range(50)}
    assert len(leaders) > 1, (
        f"the round-one lead must vary across deals, got {leaders!r}")
    assert playable["seats"] == ["p0", "p1", "p2", "p3"]
    assert playable["trick_state"] == "trick_open"
    assert playable["consecutive_passes"] == 0
    assert playable["seats_holding_cards"] == [0, 1, 2, 3]
    assert playable["last_seat_to_play"] is None
    assert playable["finish_order"] == []
    assert playable["pile"] == {"is_open": True, "rank": 0, "count": 0,
                                "played_by_seat": -1}
    assert playable["host_seat"] == 0


# --- integration: the dealt state is playable -------------------------------

def test_dealt_state_is_accepted_by_the_play_path() -> None:
    """The crux: a deal_new_game output fed straight to apply_command(play)
    for a card the LEADER actually holds is accepted (rejection is None) and
    the card is removed from that seat's hand — proof the dealt state is
    playable. The leader is the dealt current_seat (D-031), whoever it is."""
    playable = g.deal_new_game(started_four(), Random(1234))
    leader = int(playable["current_seat"])  # type: ignore[arg-type]
    actor = str(playable["seats"][leader])  # type: ignore[index]
    hand: dict[str, int] = playable["hands"][str(leader)]  # type: ignore[index,assignment]
    # A non-wild rank the leader holds (13 is Great Dalmuti's Jester/wild).
    rank = next((r for r in hand if r != "13"), next(iter(hand)))
    before = hand[rank]

    result = g.apply_command(
        playable, command("play", actor=actor, seat=str(leader),
                          rank=rank, count="1"))

    assert result.rejection is None, (
        f"the dealt state must be accepted by the play path, got "
        f"{result.rejection}"
    )
    after: dict[str, int] = result.state["hands"][str(leader)]  # type: ignore[index,assignment]
    assert after.get(rank, 0) == before - 1, "the played card is removed"
