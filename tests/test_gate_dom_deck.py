"""Gate for dom.dalmuti4.deck.

Verify method: property tests over the conservation law.
Skeletal by design at Phase 6: each function names the invariant it
will enforce once the node's body is filled.

# oft: test -> req~dom.dalmuti4.deck~1
"""

from __future__ import annotations

import pytest

from conftest import VARIANTS
from dalmuti4.contracts import Variant
from dalmuti4.engine import deck as d


@pytest.mark.parametrize("variant", VARIANTS)
def test_deck_composition_matches_digest(variant: object) -> None:
    """Per-rank multiplicity and total count match the variant's digest
    exactly - Great Dalmuti r copies of rank r plus 2 Jesters, 80 total.
    """
    built = d.build_deck(Variant(variant))
    if Variant(variant) is Variant.GREAT_DALMUTI:
        for rank in range(1, 13):
            assert built[rank] == rank, f"rank {rank} must have {rank} copies"
        assert built[d.JESTER_RANK] == 2
        assert d.deck_size(built) == 80
    else:
        assert sorted(built) == list(range(3, 16))
        assert set(built.values()) == {4}
        assert d.deck_size(built) == 52

@pytest.mark.parametrize("variant", VARIANTS)
def test_deck_is_a_pure_function_of_variant(variant: object) -> None:
    """Repeated construction yields an identical multiset.
    """
    assert d.build_deck(Variant(variant)) == d.build_deck(Variant(variant))

def test_malformed_deck_raises_rather_than_dealing() -> None:
    """deck_size rejects decks with negative card counts rather than computing nonsense totals.
    """
    with pytest.raises(ValueError):
        d.deck_size({4: -1})
    assert d.deck_size({}) == 0
    assert d.deck_size({4: 3}) == 3
