"""Hand arithmetic: a hand is a multiset of ranks, never a list of cards.

# oft: impl -> req~dom.dalmuti4.hand~1

Shape: pure-calculation. Every operation here is total — it either returns a
new hand or raises; none of them mutates its argument.
"""

from __future__ import annotations


def hand_size(hand: dict[int, int]) -> int:
    """Number of cards held.

    Postcondition: equals the sum of the hand's counts.
    """
    return sum(hand.values())


def count_of(hand: dict[int, int], rank: int) -> int:
    """Copies of `rank` held.

    Postcondition: never negative; 0 for a rank the hand does not hold.
    """
    return hand.get(rank, 0)


def add_cards(hand: dict[int, int], rank: int, count: int) -> dict[int, int]:
    """Return a new hand with `count` more copies of `rank`.

    Precondition: count >= 0.
    Postcondition: remove_cards(add_cards(h, r, n), r, n) == h.
    """
    if count < 0:
        raise ValueError(f"count must be non-negative, got {count}")
    if count == 0:
        return dict(hand)
    updated = dict(hand)
    updated[rank] = updated.get(rank, 0) + count
    return updated


def remove_cards(hand: dict[int, int], rank: int,
                 count: int) -> dict[int, int]:
    """Return a new hand with `count` fewer copies of `rank`.

    Precondition: count >= 0 and the hand holds at least `count` copies.
    Postcondition: raises ValueError and leaves `hand` unchanged when the hand
    holds fewer than `count` copies — counts never go negative.
    Postcondition: count == 0 is a no-op — returns a copy of `hand` unchanged,
    even for a rank the hand does not hold at all (there is nothing to
    validate or remove, so `held == count == 0` never reaches the
    delete-the-key branch below).
    """
    if count < 0:
        raise ValueError(f"count must be non-negative, got {count}")
    if count == 0:
        return dict(hand)
    held = hand.get(rank, 0)
    if held < count:
        raise ValueError(
            f"hand holds {held} of rank {rank}, cannot remove {count}"
        )
    updated = dict(hand)
    if held == count:
        del updated[rank]
    else:
        updated[rank] = held - count
    return updated


def holds(hand: dict[int, int], rank: int, count: int, wilds: int,
          wild_rank: int) -> bool:
    """Whether the hand can supply `count` of `rank` plus `wilds` wild cards.

    Postcondition: True only if both components are held simultaneously; this
    is the server-side check that makes a client-supplied hand irrelevant
    (discharged by req~sec.input-validation~1's crafted-play obstacle).
    Postcondition: a wild is only ever counted as an extra copy of `rank` —
    the natural-card requirement (`hand.get(rank, 0) >= count`) is checked
    independently of the wild requirement, so a wild never substitutes for
    the rank itself, only pads the set built from it (GD-032).
    """
    if count < 0 or wilds < 0:
        return False
    if rank == wild_rank:
        return hand.get(wild_rank, 0) >= count + wilds
    return hand.get(rank, 0) >= count and hand.get(wild_rank, 0) >= wilds


def is_empty(hand: dict[int, int]) -> bool:
    """Whether the hand holds no cards — the going-out condition."""
    return not any(v > 0 for v in hand.values())
