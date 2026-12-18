"""Gate for dom.dalmuti4.standings.

Verify method: projection reconciliation.
Skeletal by design at Phase 6: each function names the invariant it
will enforce once the node's body is filled.

# oft: test -> req~dom.dalmuti4.standings~1
"""

from __future__ import annotations

from dalmuti4.engine import roles as r

SEATS = {0: "ana", 1: "ben", 2: "cleo", 3: "dev"}


def test_standings_accumulate_across_rounds() -> None:
    """Folding each round's finish order yields the running standings.

    Points follow GD-048's optional scoring formula: one point for every
    player still holding cards when a seat goes out, the last seat scoring
    0. At 4 seats that is award 3/2/1/0 by finish position (n - 1 - position).
    """
    standings: tuple[r.Standing, ...] = ()
    standings = r.update_standings(standings, (3, 0, 2, 1), SEATS)
    by_player = {s.player_id: s for s in standings}
    assert by_player["dev"].points == 3
    assert by_player["ben"].points == 0
    assert all(s.rounds_played == 1 for s in standings)

    standings = r.update_standings(standings, (1, 0, 3, 2), SEATS)
    by_player = {s.player_id: s for s in standings}
    assert by_player["dev"].points == 3 + 1
    assert by_player["ben"].points == 0 + 3
    assert by_player["ana"].finishes == (2, 2)
    assert all(s.rounds_played == 2 for s in standings)


def test_incremental_equals_full_recompute() -> None:
    """Recomputing from all recorded rounds equals incremental accumulation
    - the projection never drifts from its source.
    """
    rounds = [(3, 0, 2, 1), (1, 0, 3, 2), (0, 1, 2, 3)]

    incremental: tuple[r.Standing, ...] = ()
    for finish in rounds:
        incremental = r.update_standings(incremental, finish, SEATS)

    # Independent route: derive expected totals directly from the round
    # data, without ever calling update_standings. If update_standings
    # drifted from its source (dropped the accumulator, double-counted a
    # round, mis-scored a position), this computation disagrees with the
    # incremental result above, because it never routes through the
    # function under test. The formula itself is GD-048's: one point per
    # player still holding cards at the moment a seat goes out, the last
    # seat scoring 0 - i.e. award = n - 1 - position.
    expected_points: dict[str, int] = {}
    expected_finishes: dict[str, list[int]] = {}
    for finish in rounds:
        n = len(finish)
        for position, seat_index in enumerate(finish):
            player = SEATS[seat_index]
            expected_points[player] = (
                expected_points.get(player, 0) + (n - 1 - position)
            )
            expected_finishes.setdefault(player, []).append(position + 1)

    by_player = {s.player_id: s for s in incremental}
    assert set(by_player) == set(expected_points)
    for player, points in expected_points.items():
        assert by_player[player].points == points
        assert list(by_player[player].finishes) == expected_finishes[player]
        assert by_player[player].rounds_played == len(expected_finishes[player])

    # Every round awards 0 + 1 + ... + (n - 1) = n(n - 1)/2 points in total
    # under GD-048 (the last-place finisher scores 0, unlike the old
    # 1..n triangular-sum scheme).
    assert sum(s.points for s in incremental) == sum(
        len(finish) * (len(finish) - 1) // 2 for finish in rounds)
