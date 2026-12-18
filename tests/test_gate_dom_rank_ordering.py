"""Gate for dom.dalmuti4.rank-ordering.

Verify method: property tests over the order laws.
Skeletal by design at Phase 6: each function names the invariant it
will enforce once the node's body is filled.

# oft: test -> req~dom.dalmuti4.rank-ordering~1
"""

from __future__ import annotations

import pytest

from conftest import VARIANTS
from dalmuti4.contracts import Variant
from dalmuti4.engine import deck as d
from dalmuti4.engine.validation import Pile, beats_pile


@pytest.mark.parametrize("variant", VARIANTS)
def test_beats_is_strict_total_order_per_variant(variant: object) -> None:
    """For distinct ranks exactly one of beats(a,b)/beats(b,a) holds; the
    relation is irreflexive and transitive.
    """
    v = Variant(variant)
    ranks = sorted(d.build_deck(v))
    for a in ranks:
        assert d.beats(v, a, a) is False
        for b in ranks:
            if a != b:
                assert d.beats(v, a, b) != d.beats(v, b, a)
    for a in ranks:
        for b in ranks:
            for c in ranks:
                if d.beats(v, a, b) and d.beats(v, b, c):
                    assert d.beats(v, a, c)

@pytest.mark.parametrize("variant", VARIANTS)
def test_direction_matches_the_digest_declaration(variant: object) -> None:
    """Great Dalmuti: rank 1 beats every other rank (GD-028). President: the
    2 beats every other rank (PR-023). This is the test that catches an
    inverted game - the highest-consequence defect available here.
    """
    v = Variant(variant)
    direction = d.rank_direction(v)
    ranks = sorted(d.build_deck(v))
    assert direction.strongest_rank in ranks
    for other in ranks:
        if other != direction.strongest_rank:
            assert d.beats(v, direction.strongest_rank, other)
            assert not d.beats(v, other, direction.strongest_rank)
    if v is Variant.GREAT_DALMUTI:
        assert direction.low_is_strong is True
        assert direction.strongest_rank == 1
        assert direction.weakest_rank == 13
        assert d.JESTER_RANK == 13
        assert d.beats(v, 1, 12)
        assert not d.beats(v, 12, 1)
        assert d.beats(v, direction.strongest_rank, direction.weakest_rank)
        assert not d.beats(v, direction.weakest_rank, direction.strongest_rank)
    else:
        assert direction.low_is_strong is False
        assert direction.strongest_rank == 15
        assert direction.weakest_rank == 3
        assert d.beats(v, 15, 3)
        assert not d.beats(v, 3, 15)
        assert d.beats(v, direction.strongest_rank, direction.weakest_rank)
        assert not d.beats(v, direction.weakest_rank, direction.strongest_rank)

    open_pile = Pile(is_open=True, rank=0, count=0, played_by_seat=-1)
    assert beats_pile(v, direction.strongest_rank, 2, open_pile) is True

    standing = Pile(is_open=False, rank=direction.weakest_rank, count=2,
                    played_by_seat=0)
    assert beats_pile(v, direction.strongest_rank, 2, standing) is True
    assert beats_pile(
        v, direction.weakest_rank, 2,
        Pile(False, direction.strongest_rank, 2, 0)
    ) is False

@pytest.mark.parametrize("variant", VARIANTS)
def test_count_must_match_the_pile(variant: object) -> None:
    """Both variants require the played count to equal the count led
    (GD-030, PR-025).
    """
    v = Variant(variant)
    strongest = d.rank_direction(v).strongest_rank
    weakest = d.rank_direction(v).weakest_rank
    standing = Pile(is_open=False, rank=weakest, count=2, played_by_seat=0)
    assert beats_pile(v, strongest, 3, standing) is False
    assert beats_pile(v, strongest, 1, standing) is False
    assert beats_pile(v, strongest, 2, standing) is True

def test_cross_variant_comparison_raises() -> None:
    """Comparing ranks from different variants raises rather than returning
    a meaningless answer.
    """
    with pytest.raises(ValueError):
        d.beats(Variant.PRESIDENT, 1, 4)
    with pytest.raises(ValueError):
        d.beats(Variant.GREAT_DALMUTI, 15, 4)
