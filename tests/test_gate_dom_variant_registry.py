"""Gate for dom.dalmuti4.variant-registry.

Verify method: registry resolution.
Skeletal by design at Phase 6: each function names the invariant it
will enforce once the node's body is filled.

# oft: test -> req~dom.dalmuti4.variant-registry~1
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from conftest import VARIANTS
from dalmuti4 import commands
from dalmuti4.contracts import GameCommand, Variant
from dalmuti4.engine import variants

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
import http_support as h  # noqa: E402


_EXPECTED_PLAYER_RANGE = {
    # PR-005: pagat's basic game is 4 to 7 players, no clause or decision
    # extends President beyond 7. GD-005a (D-004) ratifies 4 to 8 for Great
    # Dalmuti.
    "great-dalmuti": (4, 8),
    "president": (4, 7),
}

_EXPECTED_LOW_IS_STRONG = {
    # GD-028: rank 1 is the most powerful in Great Dalmuti (low is strong).
    "great-dalmuti": True,
    # PR-023: a HIGHER card is stronger in President (low is weak).
    "president": False,
}

_EXPECTED_TAXATION_SCHEDULE = {
    # Both variants tax 2 cards from/to the top role and 1 from/to the
    # second role: GD taxation schedule, and PR-016/PR-015a (D-007) for
    # President's baseline two-card President/Scum + one-card Vice exchange.
    "great-dalmuti": ((0, 2), (1, 1)),
    "president": ((0, 2), (1, 1)),
}


@pytest.mark.parametrize("variant", VARIANTS)
def test_both_variants_resolve_to_complete_rule_sets(variant: object) -> None:
    """Every registered variant yields a rule set with all fields populated,
    and pinned to the actual per-variant values the digests and ratified
    decisions require — not just "some truthy value" (a looseness that let
    an incorrect max_players survive review previously)."""
    rs = variants.resolve(str(variant))
    assert rs.variant is Variant(variant)
    assert rs.display_name
    assert (rs.min_players, rs.max_players) == _EXPECTED_PLAYER_RANGE[str(variant)]
    assert 2 <= rs.min_players <= rs.max_players <= 12
    assert isinstance(rs.low_is_strong, bool)
    assert rs.low_is_strong is _EXPECTED_LOW_IS_STRONG[str(variant)]
    assert rs.role_names
    assert rs.taxation_schedule == _EXPECTED_TAXATION_SCHEDULE[str(variant)]
    assert Path(rs.digest_path).is_file()


def test_unknown_variant_is_rejected_listing_supported() -> None:
    """An unregistered identifier raises and names the supported variants; it
    never falls back to a default.
    """
    with pytest.raises(KeyError) as exc:
        variants.resolve("bridge")
    message = str(exc.value)
    for name in variants.supported_variants():
        assert name in message


def test_creating_a_game_with_an_unknown_variant_is_refused() -> None:
    """`04_acceptance.md`'s "an unknown variant is refused (failure)"
    scenario says "a player CREATES a game naming a variant that is not
    registered". The linked test exercised the registry lookup, one layer
    below the creation path the scenario describes.

    Drives a `create` command carrying an unregistered variant through
    `commands.route()` -- this file's own tests exercise only
    `variants.resolve()` directly, so the dispatch double used here is
    `tests/support/http_support.py`'s FakeRepo, the same one
    `tests/test_gate_dom_rules_digest.py` reuses for its own dispatch gap.
    """
    config = h.build_config()
    repo = h.FakeRepo(config)
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        command = GameCommand(
            game_id="", channel_id="C-registry", actor_id="p0", verb="create",
            args={"variant": "bridge"}, event_id="E-registry", platform="slack")
        dispatch = commands.route(command)
    finally:
        commands.bind_repository(prior)

    assert dispatch.denial is not None
    for supported in variants.supported_variants():
        assert supported in dispatch.denial


@pytest.mark.parametrize("variant", VARIANTS)
def test_low_is_strong_agrees_with_the_deck_rank_direction(
        variant: object) -> None:
    """`RuleSet.low_is_strong` and `deck.rank_direction` state the same fact
    twice, and nothing in src/ reads the RuleSet copy — only this gate forces
    the two sources of truth to agree, so a future variant cannot register
    one direction and play the other."""
    from dalmuti4.engine import deck

    rs = variants.resolve(str(variant))
    assert rs.low_is_strong is deck.rank_direction(Variant(variant)).low_is_strong
