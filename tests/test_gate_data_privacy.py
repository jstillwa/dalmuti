"""Gate for data.privacy.

Verify method: erasure round trip.
Skeletal by design at Phase 6: each function names the invariant it
will enforce once the node's body is filled.

# oft: test -> req~data.privacy~1
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.skip(
    reason="gate defined, body not yet filled: req~data.privacy~1"
)

def test_removing_an_installation_leaves_no_referencing_rows() -> None:
    """Deleting an installation removes its games and seats entirely.
    """
    raise AssertionError("gate not implemented: req~data.privacy~1")

def test_player_erasure_anonymizes_seats_preserving_others() -> None:
    """Erasing a player anonymizes their seats; other players' game records
    survive.
    """
    raise AssertionError("gate not implemented: req~data.privacy~1")
