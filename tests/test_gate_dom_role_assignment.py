"""Gate for dom.dalmuti4.role-assignment.

Verify method: table per player count.
Skeletal by design at Phase 6: each function names the invariant it
will enforce once the node's body is filled.

# oft: test -> req~dom.dalmuti4.role-assignment~1
"""

from __future__ import annotations

import pytest

from dalmuti4.contracts import Variant
from dalmuti4.engine import roles as r
from dalmuti4.engine import variants


@pytest.mark.parametrize("finish_style", ["join_order", "reversed"])
@pytest.mark.parametrize("player_count", range(4, 9))
def test_finish_order_maps_to_roles_per_player_count(player_count: object,
                                                      finish_style: str) -> None:
    """Each supported player count assigns exactly the roles and seat order
    the digest specifies.

    `finish_style="reversed"` runs the same table against a finish order
    where seat index and finish position diverge (seat n-1 finishes first,
    seat 0 last) — the "a round completes and roles are reassigned" scenario's
    "the first to finish takes the
    highest role", not merely "seat index maps to role", which the
    `join_order` case alone cannot distinguish (there, seat index and finish
    position are numerically identical)."""
    n = int(player_count)
    rs = variants.resolve("great-dalmuti")
    finish = (tuple(range(n)) if finish_style == "join_order"
              else tuple(range(n - 1, -1, -1)))
    assigned = r.assign_roles(Variant.GREAT_DALMUTI, finish, rs.role_names)

    assert len(assigned) == n
    assert [s.seat_index for s in assigned] == list(finish), (
        "the FIRST-TO-FINISH seat (finish[0]) must take the top role, "
        "regardless of its seat index")
    assert [s.rank_in_hierarchy for s in assigned] == list(range(n))
    assert assigned[0].role_name == rs.role_names[0]
    assert assigned[-1].role_name == rs.role_names[-1]
    assert assigned[0].tax_cards == 2
    assert assigned[-1].tax_cards == -2
    assert assigned[1].tax_cards == 1
    assert assigned[-2].tax_cards == -1
    assert sum(s.tax_cards for s in assigned) == 0
    assert r.seat_order_for_round(assigned) == finish


def test_middle_seats_take_the_neutral_role_and_exchange_nothing() -> None:
    """Unpaired middle positions get the neutral role with zero tax cards."""
    rs = variants.resolve("great-dalmuti")
    assigned = r.assign_roles(Variant.GREAT_DALMUTI, tuple(range(6)),
                              rs.role_names)
    middles = assigned[2:-2]
    assert middles, "6 players must leave neutral middles"
    for seat in middles:
        assert seat.tax_cards == 0
        assert seat.role_name == rs.role_names[2]


def test_departed_player_compacts_the_order() -> None:
    """A player absent from the game is not assigned a role; the order
    compacts."""
    rs = variants.resolve("great-dalmuti")
    assigned = r.assign_roles(Variant.GREAT_DALMUTI, (3, 0, 2), rs.role_names)
    assert [s.seat_index for s in assigned] == [3, 0, 2]
    assert [s.rank_in_hierarchy for s in assigned] == [0, 1, 2]
    assert assigned[0].role_name == rs.role_names[0]
    assert assigned[-1].role_name == rs.role_names[-1]
    assert sum(s.tax_cards for s in assigned) == 0
