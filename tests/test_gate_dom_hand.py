"""Gate for dom.dalmuti4.hand.

Verify method: multiset laws.
Skeletal by design at Phase 6: each function names the invariant it
will enforce once the node's body is filled.

# oft: test -> req~dom.dalmuti4.hand~1
"""

from __future__ import annotations

import pytest

from dalmuti4.engine import hand as h


def test_hand_multiset_laws() -> None:
    """remove(add(h,c),c) == h; counts never go negative; size equals the sum
    of counts after any operation sequence."""
    start = {4: 1, 7: 2, 8: 3}
    assert h.remove_cards(h.add_cards(start, 7, 2), 7, 2) == start
    assert h.hand_size(start) == 6
    assert h.count_of(start, 11) == 0
    assert h.count_of(start, 7) == 2
    grown = h.add_cards(start, 11, 2)
    assert h.hand_size(grown) == 8
    assert all(v > 0 for v in grown.values())
    assert start == {4: 1, 7: 2, 8: 3}, "inputs must never be mutated"
    assert h.remove_cards(grown, 4, 1) == {7: 2, 8: 3, 11: 2}
    assert h.is_empty({}) is True
    assert h.is_empty(start) is False
    # add_cards with count == 0 returns an unchanged copy, not the same object
    zero_added = h.add_cards(start, 99, 0)
    assert zero_added == start
    assert zero_added is not start
    # remove_cards with count == 0 is likewise a no-op copy, both for a rank
    # the hand holds (7) and for a rank it does not hold at all (99) — the
    # latter used to raise KeyError from `del updated[rank]` on a key that
    # was never inserted (held == count == 0 falsely took the delete branch)
    zero_removed_held = h.remove_cards(start, 7, 0)
    assert zero_removed_held == start
    assert zero_removed_held is not start
    zero_removed_absent = h.remove_cards(start, 99, 0)
    assert zero_removed_absent == start
    assert zero_removed_absent is not start


def test_over_removal_is_rejected_and_leaves_the_hand_unchanged() -> None:
    """Removing more copies than held raises and mutates nothing."""
    start = {7: 2}
    with pytest.raises(ValueError):
        h.remove_cards(start, 7, 3)
    with pytest.raises(ValueError):
        h.remove_cards(start, 9, 1)
    with pytest.raises(ValueError):
        h.add_cards(start, 7, -1)
    with pytest.raises(ValueError):
        h.remove_cards(start, 7, -1)
    assert start == {7: 2}


def test_holds_requires_both_components_simultaneously() -> None:
    """A play's natural cards and its wilds must both be present at once."""
    assert h.holds({8: 2, 13: 1}, rank=8, count=2, wilds=1, wild_rank=13) is True
    assert h.holds({8: 2}, rank=8, count=2, wilds=1, wild_rank=13) is False
    assert h.holds({8: 1, 13: 1}, rank=8, count=2, wilds=1, wild_rank=13) is False
    assert h.holds({13: 2}, rank=13, count=2, wilds=0, wild_rank=13) is True
    # When rank == wild_rank, natural and wild cards compete for the same pool
    assert h.holds({13: 3}, rank=13, count=2, wilds=2, wild_rank=13) is False
    assert h.holds({13: 4}, rank=13, count=2, wilds=2, wild_rank=13) is True
    # Guard branches: negative counts/wilds always return False
    assert h.holds({8: 2, 13: 1}, rank=8, count=-1, wilds=1, wild_rank=13) is False
    assert h.holds({8: 2, 13: 1}, rank=8, count=2, wilds=-1, wild_rank=13) is False
