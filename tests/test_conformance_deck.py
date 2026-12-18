"""Conformance tests for the deck and rank-ordering clauses implemented in
`dalmuti4.engine.deck`.

Verify method: digest-clause conformance. Each test calls the real engine
function the clause is implemented in — `build_deck`, `deck_size`,
`rank_direction`, `beats`, and the two callers that apply them,
`validation.beats_pile` and `validation.validate_play` — and asserts the
concrete value or the specific rejection the clause dictates. No test here
asserts mere truthiness and none mocks the code under test, so each one fails
if its rule is implemented wrongly rather than merely absent.

Clauses covered: GD-003, GD-031, GD-034, GD-035a (src/dalmuti4/rules/dalmuti.md);
PR-002, PR-003, PR-026, PR-044 (src/dalmuti4/rules/president.md).

Pure lane: no fixtures, no database, no clock, no RNG.

# oft: test -> req~q.rules-fidelity~1
# oft: test -> req~dom.dalmuti4.deck~1
# oft: test -> req~dom.dalmuti4.rank-ordering~1
"""

from __future__ import annotations

import dataclasses
import inspect

import pytest

from dalmuti4.contracts import PlayProposal, Variant
from dalmuti4.engine import deck as d
from dalmuti4.engine import hand as h
from dalmuti4.engine.validation import (Pile, beats_pile,
                                        enumerate_legal_plays, validate_play)
from dalmuti4.engine.variants import resolve

GD = Variant.GREAT_DALMUTI
AH = Variant.PRESIDENT

OPEN = Pile(is_open=True, rank=0, count=0, played_by_seat=-1)

PEASANT = 12
"""Great Dalmuti's worst numbered rank — the card GD-003 measures the Jester
against ("worse than even the Peasants (12)")."""

ACE = 14
TWO = 15
"""President ranks are encoded 3..15 for 3-10/J/Q/K/A/2 (see the comment in
`deck.build_deck`), so the Ace is 14 and the 2 — the strongest card — is 15."""


def proposal(v: Variant, rank: int, count: int, wilds: int = 0,
             seat: int = 0) -> PlayProposal:
    return PlayProposal(variant=v, seat_index=seat, rank=rank, count=count,
                        wilds=wilds)


@pytest.mark.conformance
def test_lone_jester_counts_as_rank_thirteen() -> None:
    """GD-003: "A Jester played alone counts as a card with rank 13 - worse
    than even the Peasants (12)." The Jester is not a rank of its own that
    sorts somewhere special: it enters the deck as rank 13 and is compared
    with the same ordering every other rank uses.
    """
    assert d.JESTER_RANK == 13, "GD-003 fixes the lone Jester's rank at 13"
    deck = d.build_deck(GD)
    assert deck[d.JESTER_RANK] == 2, "the deck holds exactly the two Jesters"

    # Worse than a Peasant, in both directions of the comparison.
    assert d.beats(GD, PEASANT, d.JESTER_RANK) is True, (
        "a Peasant (12) must beat a lone Jester (13)")
    assert d.beats(GD, d.JESTER_RANK, PEASANT) is False, (
        "a lone Jester (13) must never beat a Peasant (12)")

    # The lone Jester a player actually holds is offered as a rank-13 set,
    # not as a set of some other rank.
    only_lead = enumerate_legal_plays(GD, {d.JESTER_RANK: 1}, OPEN, 0)
    assert only_lead == (proposal(GD, d.JESTER_RANK, 1),), (
        f"a hand of one Jester leads exactly one rank-13 single, got "
        f"{only_lead}")

    # And it cannot be passed off as the Peasant it is nominally worse than:
    # a Jester alone is rank 13, never rank 12.
    as_a_peasant = validate_play(proposal(GD, PEASANT, 1), {d.JESTER_RANK: 1},
                                 OPEN, 0)
    assert as_a_peasant is not None, (
        "a lone Jester declared as a rank-12 single must be refused")
    assert as_a_peasant.reason == "you do not hold those cards"
    assert h.holds({d.JESTER_RANK: 1}, PEASANT, 1, 0, d.JESTER_RANK) is False


@pytest.mark.conformance
def test_lone_jester_is_the_weakest_single() -> None:
    """GD-034: a single Jester "is a one-card set of rank 13, which loses to
    every other single card in the deck and can beat nothing", and leading it
    is legal ("no rule forbids leading any set").

    Note on the clause's final sentence ("nothing can be played on it except a
    pass"): that reads the ordering backwards and contradicts the clause's own
    second sentence — under GD-029 a following play needs a *better* rank, and
    every numbered rank is better than 13, so a lone Jester on the table is
    beaten by any matching-count set. The engine implements the second
    sentence, which is what this test pins.
    """
    direction = d.rank_direction(GD)
    assert direction.weakest_rank == d.JESTER_RANK, (
        "GD-034 makes the Jester the weakest rank in the deck")

    numbered = [rank for rank in d.build_deck(GD) if rank != d.JESTER_RANK]
    assert numbered == list(range(1, 13))
    for rank in numbered:
        assert d.beats(GD, rank, d.JESTER_RANK) is True, (
            f"single rank {rank} must beat a lone Jester")
        assert d.beats(GD, d.JESTER_RANK, rank) is False, (
            f"a lone Jester must not beat single rank {rank}")
        # "can beat nothing": a hand holding only the Jester has no legal
        # play against any standing single, whatever its rank.
        standing = Pile(is_open=False, rank=rank, count=1, played_by_seat=1)
        assert enumerate_legal_plays(GD, {d.JESTER_RANK: 1}, standing, 0) == (), (
            f"a lone Jester must have no legal play onto a single {rank}")
        refused = validate_play(proposal(GD, d.JESTER_RANK, 1),
                                {d.JESTER_RANK: 1}, standing, 0)
        assert refused is not None and refused.reason == (
            "that does not beat the current pile"), (
            f"playing a lone Jester onto a single {rank} must be refused")

    # Legal to lead, though: nothing forbids opening a trick with it.
    assert validate_play(proposal(GD, d.JESTER_RANK, 1), {d.JESTER_RANK: 1},
                         OPEN, 0) is None, "leading a lone Jester is legal"


@pytest.mark.conformance
def test_two_jesters_form_the_weakest_pair() -> None:
    """GD-035a (derived, D-004): "Two Jesters may be played together as a
    two-card set at nominal rank 13, consistent with GD-034's lone-Jester
    rank-13 rule. Such a set is therefore the weakest playable two-card set
    and is beaten by any two-card set of a numbered rank." Resolves the
    `[SOURCE SILENT]` gap it derives from, where the digest names
    Jester-only sets but never rules on their rank. (The bare gap id is
    deliberately not named here: per D-004 it is exempted in
    test_gate_q_rules_fidelity.py precisely because the derived clause,
    not the gap, is what a test can assert.)
    """
    hand = {d.JESTER_RANK: 2}

    # The pair leads legally, as a rank-13 set - not refused as an invented
    # set with no rank of its own.
    leads = enumerate_legal_plays(GD, hand, OPEN, 0)
    assert proposal(GD, d.JESTER_RANK, 2) in leads, (
        f"a hand of two Jesters must offer a rank-13 pair lead, got {leads}")
    assert validate_play(proposal(GD, d.JESTER_RANK, 2), hand, OPEN, 0) is None, (
        "leading a Jester pair is legal")

    # The two-card counterpart of GD-034's singles rule: every numbered
    # rank's pair beats it, and it beats none of them.
    numbered = [rank for rank in d.build_deck(GD) if rank != d.JESTER_RANK]
    for rank in numbered:
        assert d.beats(GD, rank, d.JESTER_RANK) is True, (
            f"a pair of rank {rank} must beat a Jester pair")
        assert d.beats(GD, d.JESTER_RANK, rank) is False, (
            f"a Jester pair must never beat a pair of rank {rank}")
        standing = Pile(is_open=False, rank=rank, count=2, played_by_seat=1)
        assert enumerate_legal_plays(GD, hand, standing, 0) == (), (
            f"a Jester pair has no legal play onto a pair of {rank}")
        refused = validate_play(proposal(GD, d.JESTER_RANK, 2), hand,
                                standing, 0)
        assert refused is not None and refused.reason == (
            "that does not beat the current pile"), (
            f"playing a Jester pair onto a pair of {rank} must be refused")


@pytest.mark.conformance
def test_ties_do_not_beat_in_great_dalmuti() -> None:
    """GD-031: "A set of equal rank and equal size does not beat the set on
    the table... Equal-rank plays are illegal, not merely ineffective."
    """
    for rank in d.build_deck(GD):
        assert d.beats(GD, rank, rank) is False, (
            f"rank {rank} must not beat itself")
        for count in (1, 2, 3):
            tie = Pile(is_open=False, rank=rank, count=count, played_by_seat=1)
            assert beats_pile(GD, rank, count, tie) is False, (
                f"{count}x rank {rank} must not beat {count}x rank {rank}")

    # Illegal, not merely ineffective: the play is refused outright, with the
    # follow-a-lead clause cited back to the player.
    standing = Pile(is_open=False, rank=8, count=3, played_by_seat=1)
    tie = validate_play(proposal(GD, 8, 3), {8: 3, 7: 3}, standing, 0)
    assert tie is not None, "three 8s onto three 8s must be refused"
    assert tie.reason == "that does not beat the current pile"
    assert tie.clause_id == "GD-029", (
        f"the refusal must cite GD-029, got {tie.clause_id!r}")

    # The solver agrees: from a hand that can tie or beat, only the strictly
    # better set is offered.
    assert enumerate_legal_plays(GD, {8: 3, 7: 3}, standing, 0) == (
        proposal(GD, 7, 3),), "only the strictly better rank is playable"


@pytest.mark.conformance
def test_ties_do_not_beat_in_president() -> None:
    """PR-026: "The beating set must be strictly higher, so an equal-rank set
    does not win the trick." Beating by equal rank is a recorded variation,
    not the base rule this engine implements.
    """
    for rank in d.build_deck(AH):
        assert d.beats(AH, rank, rank) is False, (
            f"rank {rank} must not beat itself")
        for count in (1, 2, 3):
            tie = Pile(is_open=False, rank=rank, count=count, played_by_seat=1)
            assert beats_pile(AH, rank, count, tie) is False, (
                f"{count}x rank {rank} must not beat {count}x rank {rank}")

    standing = Pile(is_open=False, rank=11, count=2, played_by_seat=1)
    tie = validate_play(proposal(AH, 11, 2), {11: 2, 12: 2}, standing, 0)
    assert tie is not None, "two 11s onto two 11s must be refused"
    assert tie.reason == "that does not beat the current pile"
    assert tie.clause_id == "PR-024", (
        f"the refusal must cite PR-024, got {tie.clause_id!r}")

    assert enumerate_legal_plays(AH, {11: 2, 12: 2}, standing, 0) == (
        proposal(AH, 12, 2),), "only the strictly higher rank is playable"


@pytest.mark.conformance
def test_suits_are_irrelevant() -> None:
    """PR-002: "The suits are irrelevant... Cards are compared on rank alone,
    and there is no suit-based tiebreak anywhere in the game."

    Two observable consequences, both asserted here: the four copies of a rank
    are pooled into a count (so they are interchangeable, and enumerating the
    plays of a four-of-a-kind yields one play per *count*, not one per subset
    of suits), and no card-handling entry point takes or exposes a suit.
    """
    deck = d.build_deck(AH)
    assert sorted(deck) == list(range(3, 16)), (
        "the deck is keyed by rank alone, with no suit dimension")
    assert set(deck.values()) == {4}, (
        "each rank is four interchangeable copies, not four named suits")

    # Suit-blind pooling, observable: a hand of four 9s offers exactly four
    # leads - one per count. A suit-aware model would offer 2**4 - 1 = 15
    # distinct subsets (four singles, six pairs, four triples, one quad).
    leads = enumerate_legal_plays(AH, {9: 4}, OPEN, 0)
    assert leads == (proposal(AH, 9, 1), proposal(AH, 9, 2),
                     proposal(AH, 9, 3), proposal(AH, 9, 4)), (
        f"four 9s must offer one lead per count, got {leads}")

    # No suit-based tiebreak: equal ranks never resolve to a winner, in
    # either direction, for any rank in the deck.
    for rank in deck:
        assert beats_pile(AH, rank, 1, Pile(False, rank, 1, 1)) is False, (
            f"no suit may break the tie between two rank-{rank} cards")

    # There is nowhere to put a suit even if someone wanted one.
    for record in (PlayProposal, Pile):
        names = [f.name for f in dataclasses.fields(record)]
        assert not any("suit" in name for name in names), (
            f"{record.__name__} exposes a suit field: {names}")
    for func in (d.build_deck, d.beats, beats_pile, validate_play, h.holds):
        params = list(inspect.signature(func).parameters)
        assert not any("suit" in name for name in params), (
            f"{func.__name__} takes a suit argument: {params}")


@pytest.mark.conformance
def test_no_jokers_in_the_basic_game() -> None:
    """PR-003: "Jokers are not used in the basic game." The canonical deck is
    pagat's plain 52-card pack (Wikipedia's "54 (2 jokers)" is the rejected
    reading), so President has no wild card of any kind and a play that
    declares one is refused.
    """
    deck = d.build_deck(AH)
    assert len(deck) == 13, f"13 ranks and no joker entry, got {sorted(deck)}"
    assert d.deck_size(deck) == 52, (
        "52 cards exactly - a joker pair would make it 54")
    # A wild/joker entry is representable in this model, and Great Dalmuti
    # actually carries one: a short-count rank outside the regular pattern.
    # President has no such entry - every rank is a full four copies.
    assert d.build_deck(GD)[d.JESTER_RANK] == 2, (
        "Great Dalmuti's deck does carry a two-copy wild entry")
    assert set(deck.values()) == {4}, (
        f"no President rank is a joker-style short-count entry: {deck}")

    assert resolve(AH.value).wild_rank is None, (
        "President registers no wild rank")

    declared_wild = validate_play(proposal(AH, 9, 1, wilds=1), {9: 1, 10: 1},
                                  OPEN, 0)
    assert declared_wild is not None, "a wild card must be refused outright"
    assert declared_wild.reason == "this variant has no wild cards"
    assert declared_wild.clause_id == "PR-027", (
        f"the refusal must cite PR-027, got {declared_wild.clause_id!r}")

    # And no enumerated play ever spends one.
    plays = enumerate_legal_plays(AH, {9: 4, 5: 1, TWO: 2}, OPEN, 0)
    assert plays, "the hand has legal leads"
    assert all(play.wilds == 0 for play in plays), (
        f"no legal President play may use a wild: {plays}")


@pytest.mark.conformance
def test_a_two_is_not_automatically_unbeatable() -> None:
    """PR-044: "a 2 obeys PR-025 like any other card, and a single 2 cannot
    beat a set" - pagat's "(in the basic game you would need three twos to
    beat three aces)". The 2 is the strongest rank, and that is all it is:
    it carries no bomb, no trick-clearing power, no count exemption.
    """
    assert d.rank_direction(AH).strongest_rank == TWO
    three_aces = Pile(is_open=False, rank=ACE, count=3, played_by_seat=1)

    assert beats_pile(AH, TWO, 1, three_aces) is False, (
        "a single 2 must not beat three aces")
    assert beats_pile(AH, TWO, 2, three_aces) is False, (
        "two 2s must not beat three aces either")
    assert beats_pile(AH, TWO, 3, three_aces) is True, (
        "three 2s must beat three aces")

    single_two = validate_play(proposal(AH, TWO, 1), {TWO: 3}, three_aces, 0)
    assert single_two is not None, "a single 2 onto three aces must be refused"
    assert single_two.reason == "you must play exactly 3 cards"
    assert single_two.clause_id == "PR-025", (
        f"the refusal must cite the count rule PR-025, got "
        f"{single_two.clause_id!r}")
    assert validate_play(proposal(AH, TWO, 3), {TWO: 3}, three_aces, 0) is None, (
        "three 2s onto three aces is the play the digest names")

    # A player holding a single 2 has nothing legal against three aces - the
    # 2 does not clear the trick, and the hand offers no play at all.
    assert enumerate_legal_plays(AH, {TWO: 1}, three_aces, 0) == (), (
        "a lone 2 is not a bomb: it beats nothing of a different size")

    # The 2 is still an ordinary strongest card at matching counts.
    single_ace = Pile(is_open=False, rank=ACE, count=1, played_by_seat=1)
    assert validate_play(proposal(AH, TWO, 1), {TWO: 1}, single_ace, 0) is None, (
        "a single 2 does beat a single ace - matching counts, higher rank")
