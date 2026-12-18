"""Gate for dom.dalmuti4.deal.

Verify method: partition and balance properties.
Skeletal by design at Phase 6: each function names the invariant it
will enforce once the node's body is filled.

# oft: test -> req~dom.dalmuti4.deal~1
"""

from __future__ import annotations

from random import Random

import pytest

from conftest import VARIANTS
from dalmuti4.contracts import Variant
from dalmuti4.engine.deck import build_deck
from dalmuti4.engine.round import deal


@pytest.mark.parametrize("variant", VARIANTS)
def test_deal_partitions_deck_and_balances_hands(variant: object) -> None:
    """The multiset union of dealt hands equals the deck exactly, and hand
    sizes differ by at most one."""
    v = Variant(variant)
    deck = build_deck(v)
    for seats in range(4, 9):
        hands = deal(deck, seats, Random(11))
        union: dict[int, int] = {}
        for hand in hands:
            for rank, count in hand.items():
                union[rank] = union.get(rank, 0) + count
        assert union == deck
        sizes = [sum(h.values()) for h in hands]
        assert max(sizes) - min(sizes) <= 1


def test_shuffle_uses_the_injected_random_source() -> None:
    """Dealing draws only from the injected source; no module-level RNG is
    consulted."""
    deck = build_deck(Variant.GREAT_DALMUTI)
    assert deal(deck, 4, Random(5)) == deal(deck, 4, Random(5))
    assert deal(deck, 4, Random(5)) != deal(deck, 4, Random(6))


def test_card_loss_or_duplication_fails_before_persisting() -> None:
    """A deal not conserving the deck aborts before any state is written."""
    with pytest.raises(ValueError):
        deal(build_deck(Variant.GREAT_DALMUTI), 0, Random(1))
