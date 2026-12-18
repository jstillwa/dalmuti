"""President ranks are an ENCODING; every surface must show the card face.

`engine.deck.build_deck` gives President thirteen ranks numbered 3..15, and its
own comment states what they encode: 3-10, then J, Q, K, A, 2. Nothing inverted
that mapping for display, so a hand of two Queens rendered `12 12` and the
deuce — the strongest card in the game (PR-023) — rendered `15`. Reported live.

Great Dalmuti is unaffected: its ranks ARE its card names (1..12 plus the
Jester at 13), so its rendering must come out byte-identical, which is pinned
here rather than assumed.

One mapping, both directions, beside the encoding it inverts. Display goes
through it; every wire value, signed context and parsed contract stays
INTERNAL.

# oft: test -> req~ux.presentation~1
# oft: test -> req~ux.accessibility~1
"""

from __future__ import annotations

import pytest

from dalmuti4.contracts import Variant
from dalmuti4.engine.deck import build_deck, rank_from_label, rank_label

GD = Variant.GREAT_DALMUTI
PR = Variant.PRESIDENT


# --- the mapping -----------------------------------------------------------


def test_great_dalmuti_ranks_render_as_their_own_numbers() -> None:
    """Byte-identical to what every GD surface has always printed. GD's ranks
    are its card names, so a mapping that changed anything here would be
    inventing a vocabulary the game does not have."""
    for rank in sorted(build_deck(GD)):
        assert rank_label(GD, rank) == str(rank)


def test_president_ranks_render_as_card_faces() -> None:
    """The encoding, inverted: 3-10 keep their numbers, and the five face-or-
    special ranks get the names players actually use."""
    assert [rank_label(PR, r) for r in range(3, 16)] == [
        "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K", "A", "2"]


def test_the_deuce_is_the_strongest_card_and_reads_as_a_two() -> None:
    """The one that made the defect obvious in play: internal 15 is the deuce,
    PR-023's most powerful card, and it was rendering as "15"."""
    from dalmuti4.engine.deck import rank_direction

    assert rank_direction(PR).strongest_rank == 15
    assert rank_label(PR, 15) == "2"


def test_every_rank_in_each_deck_has_a_label() -> None:
    """Total over both decks, so no surface can meet a rank it cannot name."""
    for variant in (GD, PR):
        for rank in build_deck(variant):
            assert rank_label(variant, rank), (variant, rank)


def test_a_rank_outside_the_deck_falls_back_to_its_number() -> None:
    """Total beyond the deck too: a renderer handed a rank this variant does
    not have prints the number rather than raising inside a turn prompt."""
    assert rank_label(PR, 99) == "99"
    assert rank_label(GD, 0) == "0"


def test_no_label_collides_inside_a_variant() -> None:
    """The property that makes typed input unambiguous. Worth pinning because
    GD's Jester is internal 13 and President's K is also internal 13 — the same
    number, different variants, and never both in one deck (PR-003: no jokers
    in the basic game)."""
    for variant in (GD, PR):
        labels = [rank_label(variant, r) for r in build_deck(variant)]
        assert len(set(labels)) == len(labels), (variant, labels)


# --- the inverse, for typed input ------------------------------------------


def test_a_typed_face_resolves_to_its_internal_rank() -> None:
    """What a player types is what the prompt printed."""
    assert rank_from_label(PR, "J") == 11
    assert rank_from_label(PR, "Q") == 12
    assert rank_from_label(PR, "K") == 13
    assert rank_from_label(PR, "A") == 14


def test_typed_faces_are_case_insensitive() -> None:
    """Phone keyboards capitalize and players do not think about it."""
    for token, rank in (("j", 11), ("q", 12), ("k", 13), ("a", 14)):
        assert rank_from_label(PR, token) == rank
        assert rank_from_label(PR, token.upper()) == rank


def test_a_bare_two_in_president_is_the_deuce() -> None:
    """Unambiguous because internal rank 2 does not exist in this deck — the
    encoding starts at 3 — so a player typing `2` can only mean the card
    printed as `2`, which is internal 15."""
    assert 2 not in build_deck(PR)
    assert rank_from_label(PR, "2") == 15


def test_internal_numbers_stay_accepted_in_president() -> None:
    """Back compatibility: 11-15 are the internal ranks and every DM printed
    before this change told players to type them."""
    for rank in range(3, 16):
        assert rank_from_label(PR, str(rank)) == rank


def test_great_dalmuti_input_is_unchanged_and_rejects_faces() -> None:
    """GD has no J/Q/K/A in its vocabulary, so a face token there is not a
    rank at all — refused cleanly by the caller rather than silently mapped
    into some other card."""
    for rank in sorted(build_deck(GD)):
        assert rank_from_label(GD, str(rank)) == rank
    for token in ("j", "Q", "k", "A"):
        assert rank_from_label(GD, token) is None


def test_an_unparseable_token_resolves_to_nothing() -> None:
    """None rather than a guess: the caller turns it into the existing
    unknown-rank refusal, which names the token back to the player."""
    for token in ("", "x", "zz", "1a", "Q2", "-3"):
        assert rank_from_label(PR, token) is None


@pytest.mark.parametrize("variant", [GD, PR])
def test_label_and_lookup_round_trip_for_every_dealt_rank(variant) -> None:
    """The two directions are one mapping. Asserted as a round trip so a
    future edit cannot change one half and leave the other behind."""
    for rank in build_deck(variant):
        assert rank_from_label(variant, rank_label(variant, rank)) == rank
