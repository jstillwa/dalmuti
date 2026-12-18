"""Tests for round turn-order reseating and dynamic lesser-roles configuration.

Validates:
1. Turn order in rounds after round 1 follows the social hierarchy:
   GD/President -> LD/VP (if enabled) -> randomized citizens -> LP/Vice-Scum (if enabled) -> GP/Scum.
2. Trick cycle advances clockwise through `turn_order`.
3. Default `lesser_roles` is False for <= 5 players and True for >= 6 players.
4. Lobby configuration `/dalmuti config lesser-roles on|off` overrides the default.
5. Role assignment and taxation reflect 3 tiers vs 5 tiers depending on `lesser_roles`.
"""

from __future__ import annotations

import itertools
from random import Random

from dalmuti4.contracts import Variant
from dalmuti4.engine import game as eg
from dalmuti4.engine import roles as rolesm
from dalmuti4.engine import trick as tm
from dalmuti4.engine import variants
from dalmuti4.engine.validation import Pile
from support.game_driver import cmd


def test_lesser_roles_default_by_player_count() -> None:
    """<= 5 players defaults to lesser_roles=False; >= 6 players defaults to True."""
    for count in (4, 5):
        state = {"variant": "great-dalmuti", "seats": [f"p{i}" for i in range(count)]}
        assert eg._effective_lesser_roles(state, count) is False

    for count in (6, 7, 8):
        state = {"variant": "great-dalmuti", "seats": [f"p{i}" for i in range(count)]}
        assert eg._effective_lesser_roles(state, count) is True


def test_lesser_roles_explicit_override() -> None:
    """Explicit config on state overrides the player count default."""
    state_4_on = {"variant": "great-dalmuti", "seats": ["p0", "p1", "p2", "p3"],
                  "lesser_roles": True}
    assert eg._effective_lesser_roles(state_4_on, 4) is True

    state_6_off = {"variant": "great-dalmuti", "seats": [f"p{i}" for i in range(6)],
                   "lesser_roles": False}
    assert eg._effective_lesser_roles(state_6_off, 6) is False


def test_assign_roles_with_lesser_roles_off() -> None:
    """When lesser_roles=False, 3 tiers exist: GD/President, Merchants/Citizens, GP/Scum."""
    rs_gd = variants.resolve("great-dalmuti")
    finish_4 = (2, 0, 3, 1)
    assigned_gd = rolesm.assign_roles(Variant.GREAT_DALMUTI, finish_4,
                                      rs_gd.role_names, lesser_roles=False)
    roles_by_seat = {s.seat_index: s.role_name for s in assigned_gd}
    tax_by_seat = {s.seat_index: s.tax_cards for s in assigned_gd}

    assert roles_by_seat[2] == "Greater Dalmuti"
    assert roles_by_seat[0] == "Merchant"
    assert roles_by_seat[3] == "Merchant"
    assert roles_by_seat[1] == "Greater Peon"

    assert tax_by_seat[2] == 2
    assert tax_by_seat[0] == 0
    assert tax_by_seat[3] == 0
    assert tax_by_seat[1] == -2


def test_assign_roles_with_lesser_roles_on() -> None:
    """When lesser_roles=True, full 5-tier taxonomy and 2-tier tax schedule apply."""
    rs_gd = variants.resolve("great-dalmuti")
    finish_6 = (5, 4, 3, 2, 1, 0)
    assigned = rolesm.assign_roles(Variant.GREAT_DALMUTI, finish_6,
                                  rs_gd.role_names, lesser_roles=True)
    roles_by_seat = {s.seat_index: s.role_name for s in assigned}
    tax_by_seat = {s.seat_index: s.tax_cards for s in assigned}

    assert roles_by_seat[5] == "Greater Dalmuti" and tax_by_seat[5] == 2
    assert roles_by_seat[4] == "Lesser Dalmuti" and tax_by_seat[4] == 1
    assert roles_by_seat[3] == "Merchant" and tax_by_seat[3] == 0
    assert roles_by_seat[2] == "Merchant" and tax_by_seat[2] == 0
    assert roles_by_seat[1] == "Lesser Peon" and tax_by_seat[1] == -1
    assert roles_by_seat[0] == "Greater Peon" and tax_by_seat[0] == -2


def test_trick_advances_along_turn_order() -> None:
    """Trick rotation advances through turn_order rather than numeric seat index."""
    # Custom turn order: seat 2 -> seat 0 -> seat 3 -> seat 1
    turn_order = (2, 0, 3, 1)
    status = tm.TrickStatus(
        state=tm.TrickState.TRICK_LIVE,
        current_seat=2,
        pile=Pile(is_open=False, rank=10, count=1, played_by_seat=2),
        consecutive_passes=0,
        seats_holding_cards=(0, 1, 2, 3),
        last_seat_to_play=2,
        finish_order=(),
        turn_order=turn_order,
    )

    nxt = tm.next_seat_holding_cards(status, 2)
    assert nxt == 0, "After seat 2, turn order specifies seat 0"

    nxt2 = tm.next_seat_holding_cards(status, 0)
    assert nxt2 == 3, "After seat 0, turn order specifies seat 3"

    nxt3 = tm.next_seat_holding_cards(status, 3)
    assert nxt3 == 1, "After seat 3, turn order specifies seat 1"

    nxt4 = tm.next_seat_holding_cards(status, 1)
    assert nxt4 == 2, "After seat 1, turn order wraps to seat 2"


def test_trick_skips_eliminated_seats_in_turn_order() -> None:
    """When a seat has gone out, turn order skips over it to the next eligible seat."""
    turn_order = (2, 0, 3, 1)
    status = tm.TrickStatus(
        state=tm.TrickState.TRICK_LIVE,
        current_seat=2,
        pile=Pile(is_open=False, rank=10, count=1, played_by_seat=2),
        consecutive_passes=0,
        seats_holding_cards=(2, 3, 1),  # seat 0 has gone out
        last_seat_to_play=2,
        finish_order=(0,),
        turn_order=turn_order,
    )

    nxt = tm.next_seat_holding_cards(status, 2)
    assert nxt == 3, "Seat 0 is out, so turn advances from 2 directly to 3"


def test_deal_next_round_establishes_hierarchy_turn_order() -> None:
    """deal_next_round computes turn_order matching the new hierarchy with randomized citizens."""
    finish_6 = (4, 2, 0, 1, 3, 5)
    completed = {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1", "p2", "p3", "p4", "p5"],
        "finish_order": list(finish_6),
        "round_number": 1,
        "host_seat": 0,
        "round_limit": None,
        "standings": [],
        "lesser_roles": True,
    }
    dealt = eg.deal_next_round(completed, Random(99))
    turn_order = dealt["turn_order"]
    assert isinstance(turn_order, list)

    assert turn_order[0] == 4, "Greater Dalmuti is first in turn order"
    assert turn_order[1] == 2, "Lesser Dalmuti is second in turn order"
    assert set(turn_order[2:4]) == {0, 1}, "Merchants are in middle of turn order"
    assert turn_order[4] == 3, "Lesser Peon is second to last"
    assert turn_order[5] == 5, "Greater Peon is last in turn order"


def test_config_lesser_roles_lobby_command() -> None:
    """The host can change lesser-roles setting in an open lobby."""
    events = itertools.count(1)
    lobby_state = eg.open_new_lobby("C1", "host_user", Variant.GREAT_DALMUTI, 4)

    # Valid values
    cmd_on = cmd("config", "host_user", events, text="lesser-roles on")
    lobby_status_on = eg._lobby_status_of(lobby_state, cmd_on)
    assert lobby_status_on is not None
    outcome, patch = eg._apply_config_setting(lobby_status_on, cmd_on)
    assert outcome.denial is None
    assert patch == {"lesser_roles": True}

    cmd_off = cmd("config", "host_user", events, text="lesser-roles off")
    lobby_status_off = eg._lobby_status_of(lobby_state, cmd_off)
    assert lobby_status_off is not None
    outcome, patch = eg._apply_config_setting(lobby_status_off, cmd_off)
    assert outcome.denial is None
    assert patch == {"lesser_roles": False}

    # Invalid value
    cmd_invalid = cmd("config", "host_user", events, text="lesser-roles maybe")
    lobby_status_inv = eg._lobby_status_of(lobby_state, cmd_invalid)
    assert lobby_status_inv is not None
    outcome, patch = eg._apply_config_setting(lobby_status_inv, cmd_invalid)
    assert outcome.denial is not None
    assert "needs `on` or `off`" in outcome.denial
