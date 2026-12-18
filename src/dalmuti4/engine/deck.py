"""Deck construction and rank ordering.

# oft: impl -> req~dom.dalmuti4.deck~1
# oft: impl -> req~dom.dalmuti4.rank-ordering~1

Shape: pure-calculation. No clock, no RNG, no IO — the shuffle lives in
engine/round.py where randomness is injected explicitly.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..contracts import Variant

JESTER_RANK: int = 13
"""Nominal rank of the Jester: a Jester played alone counts as rank 13
(GD-003). Weaker than every numbered rank in Great Dalmuti (GD-028), and the
rank of a Jester-only set per GD-035a."""


@dataclass(frozen=True)
class RankDirection:
    """Which way rank power runs in a variant.

    `low_is_strong` is True for Great Dalmuti (GD-028: rank 1 is the most
    powerful card) and False for President (PR-023: the 2 is the most
    powerful card). This is data, never a hardcoded comparison operator: the
    single highest-consequence defect available in this system is a game that
    runs with the ordering inverted.
    """

    low_is_strong: bool
    strongest_rank: int
    weakest_rank: int


def build_deck(variant: Variant) -> dict[int, int]:
    """Construct the variant's deck as rank -> count.

    Precondition: `variant` is registered.
    Postcondition: for Great Dalmuti the result is {r: r for r in 1..12} plus
    {JESTER_RANK: 2}, totalling 80 cards (GD-001); for President the result is
    13 ranks of 4 cards, totalling 52 (PR-001).
    Postcondition: the result is a pure function of `variant` alone.
    """
    if variant is Variant.GREAT_DALMUTI:
        deck = {rank: rank for rank in range(1, 13)}
        deck[JESTER_RANK] = 2
        return deck
    if variant is Variant.PRESIDENT:
        # President's 13 ranks (3..15, encoding 3-10/J/Q/K/A/2) are named by
        # rank alone: no suit is modeled anywhere in this dict, matching
        # PR-002 ("suits are irrelevant"); there is no separate wild/joker
        # entry, matching PR-003 (no jokers in the basic game).
        return {rank: 4 for rank in range(3, 16)}
    raise ValueError(f"no deck defined for variant {variant!r}")


_PRESIDENT_FACES: dict[int, str] = {11: "J", 12: "Q", 13: "K", 14: "A", 15: "2"}
"""The five President ranks whose NUMBER is not their card name.

`build_deck` numbers President's thirteen ranks 3..15 so that the arithmetic of
"stronger" is a plain integer comparison (PR-023, and `rank_direction`'s
`strongest_rank=15`). That is an ENCODING, and nothing inverted it for display:
a hand of two Queens rendered `12 12` and the deuce — the most powerful card in
the game — rendered `15`. Reported from live play.

Great Dalmuti needs no entry at all: its ranks ARE its card names (1..12 plus
the Jester at 13), so its surfaces render digits and this table never applies.
Kept beside the encoding it inverts, so the two cannot drift."""

_PRESIDENT_RANKS: dict[str, int] = {
    **{label.lower(): rank for rank, label in _PRESIDENT_FACES.items()},
    **{str(rank): rank for rank in range(3, 16)},
}
"""What a player may TYPE for a President rank, lower-cased.

Both the faces and the internal numbers, because every DM printed before the
faces existed told players to type the numbers. `2` maps to internal 15 and is
unambiguous: internal rank 2 is not in this deck, so it can only mean the card
printed as `2`."""


def rank_label(variant: Variant, rank: int) -> str:
    """How `rank` is written on the card, in this variant.

    Display only. Every wire value, signed button context and parsed contract
    carries the INTERNAL rank; this is the one function that turns one into
    something a player reads.

    Postcondition: Great Dalmuti yields the number itself, byte-identical to
    what its surfaces have always printed.
    Postcondition: total. A rank the variant does not deal falls back to its
    number rather than raising — a renderer handed one should print something
    odd, not fail inside a turn prompt.
    """
    if variant is Variant.PRESIDENT:
        return _PRESIDENT_FACES.get(rank, str(rank))
    return str(rank)


def rank_from_label(variant: Variant, token: str) -> int | None:
    """The internal rank a typed `token` names, or None.

    The inverse of `rank_label`, for `/dalmuti play q 2` and `/dalmuti tax k`.
    Case-insensitive, because phone keyboards capitalize and no player thinks
    about it.

    Postcondition: None for anything this variant does not name — a face token
    in Great Dalmuti included, since GD has no J/Q/K/A in its vocabulary. The
    caller turns None into its existing unknown-rank refusal, which names the
    token back to the player rather than guessing at another card.
    """
    cleaned = token.strip().lower()
    if not cleaned:
        return None
    if variant is Variant.PRESIDENT:
        return _PRESIDENT_RANKS.get(cleaned)
    # isdecimal, not isdigit: the 128 Unicode digits that pass isdigit()
    # crash int() — the codebase's documented standard (engine/game.py). And
    # the length bound keeps the function TOTAL: past Python 3.11's 4300-digit
    # int-conversion cap, a decimal string still raises — no deck names a
    # rank past two digits, so a longer decimal answers None like any other
    # token this variant does not name.
    if (cleaned.isdecimal() and len(cleaned) <= 3
            and int(cleaned) in build_deck(variant)):
        return int(cleaned)
    return None


def deck_size(deck: dict[int, int]) -> int:
    """Total number of cards in a deck.

    Postcondition: equals the sum of all counts (the conservation law every
    later operation is checked against).
    """
    if any(count < 0 for count in deck.values()):
        raise ValueError(f"deck has negative card counts: {deck}")
    return sum(deck.values())


def rank_direction(variant: Variant) -> RankDirection:
    """The variant's rank power direction, read from its digest.

    Postcondition: Great Dalmuti yields low_is_strong=True with
    strongest_rank=1 (GD-028); President yields low_is_strong=False with the
    2 as strongest (PR-023).
    """
    if variant is Variant.GREAT_DALMUTI:
        # weakest_rank=JESTER_RANK: a lone Jester is the single weakest card
        # in the deck (GD-034).
        return RankDirection(low_is_strong=True, strongest_rank=1,
                              weakest_rank=JESTER_RANK)
    if variant is Variant.PRESIDENT:
        return RankDirection(low_is_strong=False, strongest_rank=15,
                              weakest_rank=3)
    raise ValueError(f"no rank direction defined for variant {variant!r}")


def beats(variant: Variant, challenger_rank: int, incumbent_rank: int) -> bool:
    """Whether `challenger_rank` out-ranks `incumbent_rank` in `variant`.

    Precondition: both ranks belong to `variant`'s deck; comparing ranks across
    variants raises ValueError rather than returning a meaningless answer.
    Postcondition (strict total order): for distinct ranks exactly one of
    beats(a, b) and beats(b, a) is True; beats(a, a) is False; the relation is
    transitive.
    Postcondition: the variant's strongest rank beats every other rank.
    Postcondition: no rank is special-cased — comparison is the same uniform
    rule for every rank in the deck, so an equal rank never beats (GD-031,
    PR-026) and, in particular, a President "2" has no automatic-beat power
    of its own; it beats exactly the ranks its position in the ordering says
    it beats, like any other card (PR-044).
    """
    deck = build_deck(variant)
    for rank in (challenger_rank, incumbent_rank):
        if rank not in deck:
            raise ValueError(
                f"rank {rank} does not belong to variant {variant.value}"
            )
    if challenger_rank == incumbent_rank:
        return False
    if rank_direction(variant).low_is_strong:
        return challenger_rank < incumbent_rank
    return challenger_rank > incumbent_rank
