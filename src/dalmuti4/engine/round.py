"""Round lifecycle, dealing, and revolution detection.

# oft: impl -> req~dom.dalmuti4.round-lifecycle~1
# oft: impl -> req~dom.dalmuti4.deal~1
# oft: impl -> req~dom.dalmuti4.revolution~1

Shapes: state-machine (the lifecycle) and pure-calculation (dealing, with
randomness injected rather than ambient; revolution detection).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from random import Random

from ..contracts import Variant


class RoundState(str, Enum):
    """States of the round machine. `COMPLETE` and `ABANDONED` are absorbing
    for their own events."""

    DEALING = "dealing"
    TAXATION = "taxation"
    PLAYING = "playing"
    COMPLETE = "complete"
    ABANDONED = "abandoned"


@dataclass(frozen=True)
class RoundStatus:
    """The round's full state.

    `hierarchy` is empty in the game's first round, which is what makes
    taxation skippable there. This matches President's base rule directly —
    the first hand has no exchange (PR-012). For Great Dalmuti it is a
    documented deviation from GD-015 (which presupposes GD-013's seating
    draw already built a hierarchy before the first deal); this engine does
    not implement that draw, so round one genuinely has no hierarchy to tax
    against — see decisions.md D-013.
    """

    state: RoundState
    round_number: int
    variant: Variant
    hierarchy: tuple[str, ...]
    finish_order: tuple[int, ...]


def begin_round(status: RoundStatus, seat_count: int,
                rng: Random) -> RoundStatus:
    """Apply `begin_round`: advance the round lifecycle state — opening
    TAXATION when a hierarchy exists, else PLAYING — without building,
    shuffling, or dealing; those steps are performed separately by `deal()`.

    Precondition: `seat_count` and `rng` are threaded through this signature
    for parameter symmetry with the composition root's `deal()` step, which
    the caller invokes alongside this one — `begin_round` itself neither
    shuffles nor deals with either argument, and the shuffle-quality
    obligation stays where the shuffle actually happens: `deal()`'s own
    docstring.
    Note: this engine has no player-facing "dealer" seat or role at all — the
    deal is an automatic system action with no identity to assign, which
    trivially satisfies PR-007 (the dealer's identity has no mechanical
    consequence in the basic game beyond the first-lead reference point,
    PR-012, so any consistent choice — including no dealer at all — is fine).
    Postcondition: transitions to TAXATION when a hierarchy exists, else
    straight to PLAYING with seats in join order. Taxation is never skipped
    once a hierarchy exists — it is mandatory for the low roles, not
    declinable (GD-017), except by a declared revolution (GD-023).

    Production call site: engine/game.py — see `deal_new_game`,
    `deal_next_round`, `settle_taxation` and `apply_command`'s ROUND_DONE
    branch, each of which builds a `RoundStatus` from persisted flat state
    and writes the answer back under `game.ROUND_LIFECYCLE_KEY`.
    """
    if status.state not in (RoundState.DEALING, RoundState.COMPLETE):
        return status
    if seat_count < 1:
        raise ValueError(f"seat_count must be >= 1, got {seat_count}")
    next_state = (RoundState.TAXATION if status.hierarchy
                  else RoundState.PLAYING)
    return replace(status, state=next_state,
                   round_number=status.round_number + 1, finish_order=())


def taxation_done(status: RoundStatus) -> RoundStatus:
    """Apply `taxation_done`: seat players in role order and open play.

    Precondition: every required transfer of the exchange has been applied.

    Production call site: engine/game.py — see `deal_new_game`,
    `deal_next_round`, `settle_taxation` and `apply_command`'s ROUND_DONE
    branch, each of which builds a `RoundStatus` from persisted flat state
    and writes the answer back under `game.ROUND_LIFECYCLE_KEY`.
    """
    if status.state is not RoundState.TAXATION:
        return status
    return replace(status, state=RoundState.PLAYING)


def round_over(status: RoundStatus,
               finish_order: tuple[int, ...]) -> RoundStatus:
    """Apply `round_over`: record the finish order and complete the round.

    Precondition: at most one seat still holds cards.
    Postcondition: `finish_order` contains every seat exactly once, the last
    entry being the player left holding cards.

    Production call site: engine/game.py — see `deal_new_game`,
    `deal_next_round`, `settle_taxation` and `apply_command`'s ROUND_DONE
    branch, each of which builds a `RoundStatus` from persisted flat state
    and writes the answer back under `game.ROUND_LIFECYCLE_KEY`.
    """
    if status.state is not RoundState.PLAYING:
        return status
    return replace(status, state=RoundState.COMPLETE,
                   finish_order=finish_order)


def abandon_round(status: RoundStatus, reason: str) -> RoundStatus:
    """Apply `abandon_round`: terminate a round that cannot be completed.

    Precondition: seated players fell below the variant minimum.
    Postcondition: the game record is retained and marked abandoned; it is
    never silently continued and never resumable.
    """
    if status.state in (RoundState.COMPLETE, RoundState.ABANDONED):
        return status
    return replace(status, state=RoundState.ABANDONED)


def deal(deck: dict[int, int], seat_count: int,
         rng: Random) -> tuple[dict[int, int], ...]:
    """Shuffle and distribute the whole deck, one card at a time in seat order.

    Precondition: seat_count >= 1; `rng` is injected — this module never
    reaches for a module-level RNG, so the shuffle's quality is the composition
    root's decision (delegated to req~q.security~1's predictable-shuffle
    obstacle).
    Postcondition (partition): the multiset union of the returned hands equals
    `deck` exactly — no card is lost or duplicated.
    Postcondition (balance): the largest hand exceeds the smallest by at most
    one card, and no compensation is made for the seats that receive fewer —
    an uneven deal is legal, not an error (GD-008, PR-006). Dealing one card
    at a time starting from index 0 and proceeding through every seat before
    wrapping matches both digests' clockwise, one-at-a-time deal order
    (GD-007, PR-006). This takes a seat COUNT, not a seat order, so it fixes
    the rotation only; GD-007's "starts with the Greater Dalmuti" is the
    caller's half, and `game._deal_seat_order` is where the caller now meets
    it — dealt index i goes to the seat at hierarchy position i, falling back
    to join order for round one's empty hierarchy (D-013).
    """
    from .deck import deck_size

    if seat_count < 1:
        raise ValueError(f"seat_count must be >= 1, got {seat_count}")
    total = deck_size(deck)
    if total < 1:
        raise ValueError("deck must not be empty")
    cards: list[int] = []
    for rank, count in sorted(deck.items()):
        cards.extend([rank] * count)
    rng.shuffle(cards)
    hands: list[dict[int, int]] = [{} for _ in range(seat_count)]
    for i, rank in enumerate(cards):
        target = hands[i % seat_count]
        target[rank] = target.get(rank, 0) + 1
    dealt: dict[int, int] = {}
    for h in hands:
        for rank, count in h.items():
            dealt[rank] = dealt.get(rank, 0) + count
    if dealt != {r: c for r, c in deck.items() if c}:
        raise ValueError("deal did not conserve the deck")
    return tuple(hands)


def detect_revolution(variant: Variant,
                      hand: dict[int, int]) -> bool:
    """Whether `hand` satisfies its variant's revolution clause.

    Postcondition: Great Dalmuti — the hand holds both Jesters (GD-023);
    President — always False. PR-018's four-of-a-kind revolution is a pagat
    VARIANT triggered by cards *played* during a trick (four singles in
    succession, or a played set of four), not by a dealt hand, and PR-020a
    rules that President has no escalated or taxation-cancelling revolution.
    Revolution is a Great-Dalmuti-only mechanic in this implementation (see
    decisions.md D-008; the ambiguity is recorded as rfi.md R-001).
    Postcondition: pure predicate; declaring is the caller's decision, made
    inside the window fixed by GD-025a, before any transfer is applied.
    """
    from .deck import JESTER_RANK

    if variant is Variant.GREAT_DALMUTI:
        return hand.get(JESTER_RANK, 0) >= 2
    return False


def apply_revolution(status: RoundStatus, declarer_id: str) -> RoundStatus:
    """Apply `revolution_declared`: cancel taxation, and invert the
    hierarchy when the declarer is specifically the Greater Peon.

    Precondition: declared before any taxation transfer has been applied;
    `declarer_id` names the player who declared, so the caller cannot omit
    identifying them.
    Postcondition: moves TAXATION (or DEALING) straight to PLAYING,
    cancelling taxation for the deal in every case (GD-023); a no-op in any
    other state. When `status.variant` is `Variant.GREAT_DALMUTI`,
    `status.hierarchy` is non-empty, and `declarer_id` equals its last entry
    (the Greater Peon), this is a *greater revolution* (GD-024): `hierarchy`
    becomes `tuple(reversed(hierarchy))`, reversing the entire social order
    for the deal — the former Greater Peon becomes `hierarchy[0]`, the new
    Greater Dalmuti, who leads the first trick (GD-026: "After a greater
    revolution, this is the player who was the Greater Peon before the
    reversal"; `RoundStatus` carries no separate leader field, so the
    reversed head is that answer). Any other qualifying declarer, or any
    declarer at all for `Variant.PRESIDENT`, cancels taxation without touching
    `hierarchy`. Round one's empty hierarchy (D-013) can never satisfy the
    Greater-Peon condition, so a greater revolution cannot fire there, and
    `hierarchy` is never fabricated.
    This reopens decisions.md D-009 through its own stated door — the
    revisit condition was exactly this signature widening — and is recorded
    as D-015; see also rfi.md R-003. Great-Dalmuti-only by construction: the
    `status.variant is Variant.GREAT_DALMUTI` guard enforces D-008 directly,
    rather than relying solely on `detect_revolution` always being False for
    `Variant.PRESIDENT` at the caller.
    """
    if status.state not in (RoundState.DEALING, RoundState.TAXATION):
        return status
    hierarchy = status.hierarchy
    if (status.variant is Variant.GREAT_DALMUTI and hierarchy
            and declarer_id == hierarchy[-1]):
        hierarchy = tuple(reversed(hierarchy))
    return replace(status, state=RoundState.PLAYING, hierarchy=hierarchy)
