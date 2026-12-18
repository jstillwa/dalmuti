"""The climb bonus: peons who finish a round in a Dalmuti seat earn extra
points.

A Great Dalmuti house rule, always on for games minted after it shipped:
Greater Peon to Greater Dalmuti +4, Greater Peon to Lesser Dalmuti +3,
Lesser Peon to Greater Dalmuti +2, Lesser Peon to Lesser Dalmuti +1. Every
other start or finish earns nothing. Games already in flight when it shipped
carry no `climb_bonus` flag in their state and keep the base GD-048 scoring
exactly — the flag is stamped by `deal_new_game` and carried by
`deal_next_round`, so "new games only" is a property of persisted state, not
of deploy timing.

# oft: test -> req~dom.dalmuti4.standings~1
"""

from __future__ import annotations

from random import Random

from dalmuti4 import http_api
from dalmuti4.contracts import GameCommand, GameRecord, Variant
from dalmuti4.engine import game as engine_game
from dalmuti4.engine import roles as r

SEATS = {0: "ana", 1: "ben", 2: "cleo", 3: "dev"}


def _roles(*named: tuple[int, str]) -> tuple[r.SeatRole, ...]:
    return tuple(r.SeatRole(seat_index=seat, role_name=name,
                            rank_in_hierarchy=rank, tax_cards=0)
                 for rank, (seat, name) in enumerate(named))


def test_the_climb_bonus_table_pays_all_four_cells() -> None:
    """The whole house-rule table, in one round's fold.

    Seats start as GD / LD / LP / GP (ana / ben / cleo / dev) and finish
    GP first, LP second: Greater Peon to Greater Dalmuti pays +4 on top of
    the base 3, Lesser Peon to Lesser Dalmuti pays +1 on top of the base 2,
    and the Dalmuti starters earn nothing for falling.
    """
    starting = _roles((0, "Greater Dalmuti"), (1, "Lesser Dalmuti"),
                      (2, "Lesser Peon"), (3, "Greater Peon"))
    standings = r.update_standings((), (3, 2, 0, 1), SEATS,
                                   starting_roles=starting)
    by_player = {s.player_id: s for s in standings}
    assert by_player["dev"].points == 3 + 4, "Greater Peon to Greater Dalmuti"
    assert by_player["cleo"].points == 2 + 1, "Lesser Peon to Lesser Dalmuti"
    assert by_player["ana"].points == 1, "a Dalmuti falling earns no bonus"
    assert by_player["ben"].points == 0

    # The other two cells, next round: LP takes the top, GP takes second.
    starting = _roles((3, "Greater Dalmuti"), (2, "Lesser Dalmuti"),
                      (0, "Lesser Peon"), (1, "Greater Peon"))
    standings = r.update_standings(standings, (0, 1, 3, 2), SEATS,
                                   starting_roles=starting)
    by_player = {s.player_id: s for s in standings}
    assert by_player["ana"].points == 1 + 3 + 2, "Lesser Peon to Greater Dalmuti"
    assert by_player["ben"].points == 0 + 2 + 3, "Greater Peon to Lesser Dalmuti"


def test_the_bonus_pays_only_dalmuti_finishes_for_peon_starters() -> None:
    """A Greater Peon finishing third climbed a rank but not into a Dalmuti
    seat, and pays nothing; President-variant role names never match the
    table, so GD is the only variant that scores it."""
    starting = _roles((0, "Greater Dalmuti"), (1, "Lesser Dalmuti"),
                      (2, "Lesser Peon"), (3, "Greater Peon"))
    standings = r.update_standings((), (0, 1, 3, 2), SEATS,
                                   starting_roles=starting)
    by_player = {s.player_id: s for s in standings}
    assert by_player["dev"].points == 1, (
        "Greater Peon to Merchant-band finish: no bonus")
    assert r.climb_bonuses(starting, (0, 1, 3, 2)) == ()

    president = _roles((0, "President"), (1, "Vice-President"),
                       (2, "Vice-Scum"), (3, "Scum"))
    assert r.climb_bonuses(president, (3, 2, 0, 1)) == (), (
        "the table keys on Great Dalmuti peon names only")


def test_no_starting_roles_scores_exactly_as_before() -> None:
    """The fold without starting roles is byte-identical to the old scoring —
    in-flight games and every pre-existing projection test rest on it."""
    standings = r.update_standings((), (3, 0, 2, 1), SEATS)
    by_player = {s.player_id: s for s in standings}
    assert by_player["dev"].points == 3
    assert by_player["ben"].points == 0


def test_a_round_ending_play_folds_the_bonus_into_standings() -> None:
    """The engine wiring: a play that ends the round folds the climb into the
    persisted standings and names it on the state for the announcement."""
    state = {
        "variant": "great-dalmuti", "seats": ["p0", "p1"],
        "hands": {"0": {"5": 1}, "1": {"9": 1}},
        "trick_state": "trick_open", "current_seat": 0,
        "consecutive_passes": 0, "seats_holding_cards": [0, 1],
        "last_seat_to_play": None, "finish_order": [],
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
        "climb_bonus": True,
        "roles": [{"seat_index": 0, "role_name": "Greater Peon",
                   "rank_in_hierarchy": 1, "tax_cards": 0},
                  {"seat_index": 1, "role_name": "Greater Dalmuti",
                   "rank_in_hierarchy": 0, "tax_cards": 0}],
    }
    result = engine_game.apply_command(state, GameCommand(
        game_id="G1", channel_id="C1", actor_id="p0", verb="play",
        args={"seat": "0", "rank": "5", "count": "1"},
        event_id="e-climb", platform="test"))

    assert result.rejection is None, result.rejection
    standings = {str(s["player_id"]): int(s["points"])
                 for s in result.state["standings"]}
    assert standings == {"p0": 5, "p1": 0}, (
        "seat p0 started the round as Greater Peon and finished first: base "
        f"1 + climb 4; got {standings!r}")
    assert result.state["climbs"] == [
        {"player": "p0", "from_role": "Greater Peon",
         "to_role": "Greater Dalmuti", "points": 4}], (
        f"the fold names the climb for the announcement; got "
        f"{result.state.get('climbs')!r}")


def test_an_in_flight_game_without_the_flag_keeps_base_scoring() -> None:
    """The same round-ending play on a state minted before the rule shipped
    (no `climb_bonus` key) scores GD-048 base points and records no climb."""
    state = {
        "variant": "great-dalmuti", "seats": ["p0", "p1"],
        "hands": {"0": {"5": 1}, "1": {"9": 1}},
        "trick_state": "trick_open", "current_seat": 0,
        "consecutive_passes": 0, "seats_holding_cards": [0, 1],
        "last_seat_to_play": None, "finish_order": [],
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
        "roles": [{"seat_index": 0, "role_name": "Greater Peon",
                   "rank_in_hierarchy": 1, "tax_cards": 0},
                  {"seat_index": 1, "role_name": "Greater Dalmuti",
                   "rank_in_hierarchy": 0, "tax_cards": 0}],
    }
    result = engine_game.apply_command(state, GameCommand(
        game_id="G1", channel_id="C1", actor_id="p0", verb="play",
        args={"seat": "0", "rank": "5", "count": "1"},
        event_id="e-noflag", platform="test"))

    assert result.rejection is None, result.rejection
    standings = {str(s["player_id"]): int(s["points"])
                 for s in result.state["standings"]}
    assert standings == {"p0": 1, "p1": 0}
    assert "climbs" not in result.state


def test_a_new_game_carries_the_flag_and_the_advance_carries_it_forward() -> None:
    """`deal_new_game` stamps the flag; `advance_to_next_round` carries the
    flag AND the just-ended round's climbs into the next round's state —
    fresh state dicts drop anything not carried, so both need the lift."""
    started = {
        "variant": "great-dalmuti", "seats": ["p0", "p1", "p2", "p3"],
        "host_seat": 0, "round_limit": 4,
    }
    dealt = engine_game.deal_new_game(started, Random(42))
    assert dealt.get("climb_bonus") is True, (
        "every newly minted game scores with the climb bonus")

    completed = {
        "variant": "great-dalmuti", "seats": ["p0", "p1", "p2", "p3"],
        "finish_order": [3, 1, 0, 2], "round_number": 1,
        "host_seat": 0, "round_limit": 4, "standings": [],
        "climb_bonus": True,
        "climbs": [{"player": "p3", "from_role": "Greater Peon",
                    "to_role": "Greater Dalmuti", "points": 4}],
    }
    advanced = engine_game.advance_to_next_round(completed, Random(42))
    assert advanced.get("climb_bonus") is True, (
        "the flag must survive the round advance or round two reverts to "
        "base scoring")
    assert advanced.get("climbs") == completed["climbs"], (
        "the just-ended round's climbs must reach the round-end announcement, "
        "which reads the ADVANCED committed state")


def test_the_round_end_announcement_names_the_climbers() -> None:
    """A round end where a peon climbed tells the channel where the extra
    points came from — silent arithmetic is how a scoring rule gets disputed
    instead of celebrated."""
    state = {
        "variant": "great-dalmuti",
        "seats": ["alice", "bob", "cleo", "dev"],
        "current_seat": 3, "round_number": 2,
        "roles": [{"seat_index": 3, "role_name": "Greater Dalmuti",
                   "rank_in_hierarchy": 0, "tax_cards": 0},
                  {"seat_index": 1, "role_name": "Lesser Dalmuti",
                   "rank_in_hierarchy": 1, "tax_cards": 0},
                  {"seat_index": 0, "role_name": "Lesser Peon",
                   "rank_in_hierarchy": 2, "tax_cards": 0},
                  {"seat_index": 2, "role_name": "Greater Peon",
                   "rank_in_hierarchy": 3, "tax_cards": 0}],
        "climbs": [{"player": "dev", "from_role": "Greater Peon",
                    "to_role": "Greater Dalmuti", "points": 4}],
    }
    text = http_api._announcement_text(
        GameRecord("G1", 8, Variant.GREAT_DALMUTI, "active", state))
    assert "dev climbed from Greater Peon to Greater Dalmuti: +4" in text, (
        f"the round summary must name the climb and its points; got {text!r}")


def test_the_game_over_announcement_names_a_final_round_climb() -> None:
    """The final round has no next-round announcement — its climb is named
    beside the standings that just absorbed it."""
    state = {
        "variant": "great-dalmuti",
        "seats": ["alice", "bob"],
        "standings": [{"player_id": "alice", "rounds_played": 1,
                       "finishes": [0], "points": 5},
                      {"player_id": "bob", "rounds_played": 1,
                       "finishes": [1], "points": 0}],
        "climbs": [{"player": "alice", "from_role": "Greater Peon",
                    "to_role": "Greater Dalmuti", "points": 4}],
    }
    text = http_api._announcement_text(
        GameRecord("G1", 9, Variant.GREAT_DALMUTI, "complete", state))
    assert "alice climbed from Greater Peon to Greater Dalmuti: +4" in text, (
        f"the game-over text must name the final round's climb; got {text!r}")
