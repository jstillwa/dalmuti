"""Role assignment from finish order, and cumulative standings.

# oft: impl -> req~dom.dalmuti4.role-assignment~1
# oft: impl -> req~dom.dalmuti4.standings~1

Shapes: pure-calculation (role assignment) and aggregator-projection
(standings, derived from the rounds that are the source of truth).
"""

from __future__ import annotations

from dataclasses import dataclass

from ..contracts import Variant


@dataclass(frozen=True)
class SeatRole:
    """One seat's role for the coming round.

    `tax_cards` is how many cards this seat receives (positive) or pays
    (negative); 0 for the neutral middle roles that exchange nothing.
    """

    seat_index: int
    role_name: str
    rank_in_hierarchy: int
    tax_cards: int


@dataclass(frozen=True)
class Standing:
    """One player's cumulative record across the rounds of a game.

    Neither base game scores or declares a winner by default (GD-047,
    PR-041) — computing and presenting `Standing` is an opt-in projection a
    caller may skip entirely. `points` implements GD-048's optional scoring
    formula: as each player goes out, they score one point for every player
    still holding cards at that moment, and the last player to go out scores
    0. This is GD-048 verbatim for Great Dalmuti. For President it is
    one legitimate scheme among several pagat records rather than a
    byte-identical match to any one of them — PR-042 is what grants that
    latitude ("Any of these is a legitimate choice; none is uniquely
    canonical"), not GD-048, which states a single formula with no such
    latitude.
    """

    player_id: str
    rounds_played: int
    finishes: tuple[int, ...]
    points: int


@dataclass(frozen=True)
class Climb:
    """One peon's rise into a Dalmuti seat in a single round, with its bonus.

    `finish_position` is the 0-indexed place the seat took in the round's
    finish order — 0 and 1 are the Dalmuti seats. The role name that finish
    earns for the NEXT round is a hierarchy fact the caller derives from
    `assign_roles`; the bonus itself depends only on where the seat started
    and where it landed.
    """

    seat_index: int
    from_role: str
    finish_position: int
    points: int


_CLIMB_BONUS: dict[tuple[str, int], int] = {
    ("Greater Peon", 0): 4,
    ("Greater Peon", 1): 3,
    ("Lesser Peon", 0): 2,
    ("Lesser Peon", 1): 1,
}
"""Bonus points for starting a round as a peon and finishing in a Dalmuti
seat, keyed by (starting role name, 0-indexed finish position).

A Great Dalmuti house rule: the deeper the peon and the higher the climb,
the larger the bonus. Only the two peon roles and only the two Dalmuti
finish positions appear in the table, so any other start or any
Merchant-band-or-lower finish earns nothing. President-variant role names
never match a key, which is what keeps this a Great-Dalmuti-only rule
without a variant branch.
"""


def climb_bonuses(starting_roles: tuple[SeatRole, ...],
                  finish_order: tuple[int, ...],
                  lesser_roles: bool = True) -> tuple[Climb, ...]:
    """The peon-to-Dalmuti climbs one round produced, in finish order.

    Postcondition: one Climb per seat that STARTED the round in a peon role
    (named by `starting_roles`) and FINISHED it in position 0 or 1 (a Dalmuti
    seat), carrying the `_CLIMB_BONUS` points for that pair. When `lesser_roles`
    is False, only finish position 0 is a Dalmuti seat. Every other seat
    is absent, and a round where no peon reached a Dalmuti seat yields ().
    Order follows the finish order, so an announcement lists climbers the way
    the table watched them go out.
    """
    start_by_seat = {role.seat_index: role.role_name
                     for role in starting_roles}
    climbs = []
    for position, seat_index in enumerate(finish_order):
        if not lesser_roles and position != 0:
            continue
        points = _CLIMB_BONUS.get((start_by_seat.get(seat_index, ""), position))
        if points is None:
            continue
        climbs.append(Climb(seat_index=seat_index,
                            from_role=start_by_seat[seat_index],
                            finish_position=position,
                            points=points))
    return tuple(climbs)


def assign_roles(variant: Variant, finish_order: tuple[int, ...],
                 role_names: tuple[str, ...],
                 lesser_roles: bool = True) -> tuple[SeatRole, ...]:
    """Map a finish order to the next round's roles.

    Precondition: `finish_order` lists every remaining seat exactly once, in
    the order they emptied their hands.
    Postcondition (bijection): each seat receives exactly one role and each
    role is used at most once; the first to finish takes the highest role and
    the last takes the lowest (GD-046, PR-040) — one role per hierarchy rank,
    exactly one top role and one bottom role at every seat count (GD-011,
    PR-008, PR-009a). Roles are re-derived here from `finish_order` alone on
    every call; nothing about a seat's role persists independently of it
    (PR-010).
    Postcondition: unpaired middle seats receive the neutral role with
    tax_cards == 0 — Merchants/Citizens pay no tax by default (GD-021,
    PR-009a).
    Postcondition: a seat no longer in the game is absent from the result, the
    remaining order compacted rather than assigned around a missing player.
    """
    n = len(finish_order)
    if n == 0:
        return ()
    from .variants import resolve, schedule_pairs

    full_schedule = resolve(variant.value).taxation_schedule
    schedule = full_schedule if lesser_roles else ((0, 2),)
    tax = {seat_index: 0 for seat_index in finish_order}
    for top_seat, bottom_seat, cards in schedule_pairs(finish_order, schedule):
        tax[top_seat] += cards
        tax[bottom_seat] -= cards

    assigned = []
    for rank, seat_index in enumerate(finish_order):
        if lesser_roles:
            if rank < 2:
                name = role_names[min(rank, len(role_names) - 1)]
            elif rank >= n - 2:
                name = role_names[len(role_names) - (n - rank)]
            else:
                name = role_names[2]
        else:
            if rank == 0:
                name = role_names[0]
            elif rank == n - 1:
                name = role_names[-1]
            else:
                name = role_names[2]
        assigned.append(SeatRole(seat_index=seat_index, role_name=name,
                                 rank_in_hierarchy=rank,
                                 tax_cards=tax[seat_index]))
    return tuple(assigned)


def seat_order_for_round(roles: tuple[SeatRole, ...]) -> tuple[int, ...]:
    """Seat order for the coming round, highest role first.

    Postcondition: the highest role leads the first trick (GD-026, PR-014a),
    and every other seat follows in strict descending hierarchy order
    (GD-012). This is a computed turn order only — no seat index is ever
    reassigned to reflect it, matching pagat's own framing that physically
    rearranging players by rank is cosmetic (PR-011).
    """
    return tuple(role.seat_index
                 for role in sorted(roles, key=lambda s: s.rank_in_hierarchy))


def update_standings(standings: tuple[Standing, ...],
                     finish_order: tuple[int, ...],
                     seat_players: dict[int, str],
                     starting_roles: tuple[SeatRole, ...] | None = None,
                     lesser_roles: bool = True,
                     ) -> tuple[Standing, ...]:
    """Fold one round's finish order into the cumulative standings.

    Postcondition (GD-048): the finisher at 0-indexed `position` in an
    `n`-player round scores `n - 1 - position` points — one point for every
    player still holding cards at the moment this seat went out, and the
    last seat to go out (`position == n - 1`) scores 0. This is GD-048
    verbatim for Great Dalmuti and a legitimate PR-042 scheme for President.
    Postcondition (climb bonus): when `starting_roles` is given, a seat that
    started the round in a peon role and finished it in a Dalmuti seat
    additionally scores its `_CLIMB_BONUS` points on top of the GD-048 award.
    The argument absent awards no bonus and scores exactly as before — a game
    minted before the rule passes no roles, so in-flight games keep base
    scoring.
    Postcondition (projection): recomputing from every recorded round yields
    the same result as incremental accumulation — standings never drift from
    the rounds that are their source of truth.
    Postcondition: recomputation from the full round history is
    deterministic, but this function does not detect or reject a duplicate
    round — its signature carries no round identity, so it cannot tell "this
    round was already recorded" apart from "a new round with the same
    outcome." Replaying the same finish_order doubles every affected
    player's rounds_played, finishes, and points. Callers are responsible
    for not re-submitting an already-recorded round; see decisions.md D-010
    and rfi.md R-004.
    """
    climbs = (climb_bonuses(starting_roles, finish_order, lesser_roles)
              if starting_roles is not None else ())
    bonus_by_seat = {climb.seat_index: climb.points for climb in climbs}
    by_player = {s.player_id: s for s in standings}
    n = len(finish_order)
    for position, seat_index in enumerate(finish_order):
        try:
            player = seat_players[seat_index]
        except KeyError:
            raise ValueError(
                f"finish_order names seat {seat_index}, which has no entry "
                f"in seat_players; every seat in finish_order must map to a "
                f"player id in seat_players"
            ) from None
        prior = by_player.get(player)
        place = position + 1
        award = n - 1 - position + bonus_by_seat.get(seat_index, 0)
        if prior is None:
            by_player[player] = Standing(player_id=player, rounds_played=1,
                                         finishes=(place,), points=award)
        else:
            by_player[player] = Standing(
                player_id=player,
                rounds_played=prior.rounds_played + 1,
                finishes=prior.finishes + (place,),
                points=prior.points + award,
            )
    return tuple(sorted(by_player.values(),
                        key=lambda s: (-s.points, s.player_id)))
