"""Gate for ux.accessibility.

Verify method: a11y checklist.
Skeletal by design at Phase 6: each function names the invariant it
will enforce once the node's body is filled.

# oft: test -> req~ux.accessibility~1
"""

from __future__ import annotations

import pytest

from conftest import SURFACES

pytestmark = pytest.mark.skip(
    reason="gate defined, body not yet filled: req~ux.accessibility~1"
)

@pytest.mark.parametrize("surface", SURFACES)
def test_no_meaning_carried_by_colour_or_emoji_alone(surface: object) -> None:
    """Every surface's plain-text rendering carries its full meaning and
    every interactive element has a label.
    """
    raise AssertionError("gate not implemented: req~ux.accessibility~1")
