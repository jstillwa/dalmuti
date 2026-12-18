"""Conformance tests for the digest clauses the play validator implements.

Verify method: one test per rules-digest clause, each calling the real engine
— `dalmuti4.engine.validation.validate_play` and `dalmuti4.engine.hand.holds`
— and asserting the behaviour the clause states: a concrete acceptance, or a
concrete refusal whose reason and cited clause id are both checked. No
fixtures and no mocks: every assertion below is about what the shipped
validator actually returns.

Clauses covered: GD-027, GD-029, GD-032 and GD-033 from
src/dalmuti4/rules/dalmuti.md, and PR-021 and PR-024 from
src/dalmuti4/rules/president.md. Each is implemented in the engine but was
exercised by no test before this file — the gate for req~q.rules-fidelity~1
counts a clause covered only when a test names it, and a test that named one
without calling the engine would recreate exactly the gap this file closes.

The two rank sweeps (GD-029, PR-024) are deliberately written as
accepted-iff-the-digest-says-so equivalences over every rank in the deck,
because the highest-consequence defect available here is a single comparator
shared between the two variants without inverting it: Great Dalmuti's
strictly-better rank is a LOWER number, President's is a HIGHER one.

# oft: test -> req~dom.dalmuti4.play-validation~1
# oft: test -> req~dom.dalmuti4.hand~1
"""

from __future__ import annotations

import pytest

from dalmuti4.contracts import PlayProposal, Variant
from dalmuti4.engine.deck import JESTER_RANK, build_deck
from dalmuti4.engine.hand import holds
from dalmuti4.engine.validation import Pile, validate_play

pytestmark = pytest.mark.conformance

OPEN = Pile(is_open=True, rank=0, count=0, played_by_seat=-1)


def proposal(v: Variant, rank: int, count: int, wilds: int = 0,
             seat: int = 1) -> PlayProposal:
    return PlayProposal(variant=v, seat_index=seat, rank=rank, count=count,
                        wilds=wilds)


def standing(rank: int, count: int) -> Pile:
    return Pile(is_open=False, rank=rank, count=count, played_by_seat=0)


def test_a_great_dalmuti_lead_is_one_or_more_cards_of_any_rank() -> None:
    """GD-027: a lead is a set of one or more cards of the same rank, with no
    restriction on which rank may be led and no upper bound on set size other
    than the number of same-rank cards the leader holds.

    The one thing GD-027 excludes is a set of no cards, and that is the
    refusal validate_play cites GD-027 for. The rest of the clause is
    asserted positively: every rank the deck defines leads onto an open pile,
    and a twelve-card lead of rank 12 (the deck's largest same-rank holding)
    is accepted — a thirteenth card is refused for not being held, not for
    the set's size.
    """
    v = Variant.GREAT_DALMUTI
    empty = validate_play(proposal(v, 8, 0), {8: 3}, OPEN, 1)
    assert empty is not None, "a zero-card lead must be refused"
    assert empty.reason == "a play must contain at least one card"
    assert empty.clause_id == "GD-027", (
        f"a zero-card lead must cite GD-027, got {empty.clause_id!r}"
    )
    negative = validate_play(proposal(v, 8, -1), {8: 3}, OPEN, 1)
    assert negative is not None, "a negative-card lead must be refused"
    assert negative.clause_id == "GD-027"

    for rank in sorted(build_deck(v)):
        led = validate_play(proposal(v, rank, 1), {rank: 1}, OPEN, 1)
        assert led is None, (
            f"GD-027 puts no restriction on which rank may be led, but "
            f"leading one card of rank {rank} was refused: {led!r}"
        )

    assert validate_play(proposal(v, 12, 12), {12: 12}, OPEN, 1) is None, (
        "twelve rank-12 cards are a legal lead — GD-027 caps a set only by "
        "the same-rank cards the leader holds"
    )
    over = validate_play(proposal(v, 12, 13), {12: 12}, OPEN, 1)
    assert over is not None
    assert over.reason == "you do not hold those cards", (
        f"a thirteenth rank-12 card is unheld, not oversized: {over!r}"
    )


def test_following_a_great_dalmuti_lead_needs_a_strictly_lower_rank() -> None:
    """GD-029: on their turn a player must play a set containing the same
    number of cards as the set on the table at a strictly better rank, or
    pass — and in Great Dalmuti a strictly better rank is a strictly LOWER
    number.

    Swept over every numbered rank against a standing 8, as singles and as
    pairs: exactly the ranks below 8 are accepted, rank 8 itself is refused
    (the rank must be strictly better, so a tie loses), every rank above 8 is
    refused, and each refusal cites GD-029. The counts always match the pile,
    so no refusal here can be the count rule standing in for the rank rule.
    """
    v = Variant.GREAT_DALMUTI
    singles = {rank: 1 for rank in range(1, 13)}
    for rank in range(1, 13):
        result = validate_play(proposal(v, rank, 1), singles, standing(8, 1), 1)
        assert (result is None) == (rank < 8), (
            f"one card of rank {rank} onto a single 8: expected "
            f"{'accepted' if rank < 8 else 'refused'} per GD-029, got "
            f"{result!r}"
        )
        if result is not None:
            assert result.reason == "that does not beat the current pile"
            assert result.clause_id == "GD-029", (
                f"rank {rank} losing to an 8 must cite GD-029, got "
                f"{result.clause_id!r}"
            )

    # Rank 1 has a single copy in the deck, so the pair sweep starts at 2.
    pairs = {rank: 2 for rank in range(2, 13)}
    for rank in range(2, 13):
        result = validate_play(proposal(v, rank, 2), pairs, standing(8, 2), 1)
        assert (result is None) == (rank < 8), (
            f"two cards of rank {rank} onto two 8s: expected "
            f"{'accepted' if rank < 8 else 'refused'} per GD-029, got "
            f"{result!r}"
        )
        if result is not None:
            assert result.clause_id == "GD-029"


def test_a_jester_is_wild_when_played_with_natural_cards() -> None:
    """GD-032: "when played along with one or more other cards, Jesters take
    on the rank of the other cards" — a Jester counts as an additional card
    of its companions' rank, making the set one larger without changing its
    rank. The digest's own example: two natural 5s plus one Jester is a legal
    three-card set of rank 5.

    That example is asserted directly against a three-card pile of 6s. The
    Jester really is counted as the set's third card, not as an alternative
    spelling of a two-card set: the identical proposal against a two-card
    pile is refused for playing three cards. The Jester must also be held,
    and — per the GD-032 postcondition on hand.holds — it only ever pads the
    set: it never substitutes for a natural card of the set's own rank.
    """
    v = Variant.GREAT_DALMUTI
    hand = {5: 2, JESTER_RANK: 1}
    accepted = validate_play(proposal(v, 5, 2, wilds=1), hand, standing(6, 3), 1)
    assert accepted is None, (
        f"two 5s plus a Jester is a three-card set of rank 5 and beats three "
        f"6s (GD-032), but was refused: {accepted!r}"
    )

    counted = validate_play(proposal(v, 5, 2, wilds=1), hand, standing(6, 2), 1)
    assert counted is not None, (
        "the Jester makes the set three cards, so it cannot answer a two-card "
        "pile"
    )
    assert counted.reason == "you must play exactly 2 cards", (
        f"the Jester must be counted as a third card, got {counted!r}"
    )
    assert counted.clause_id == "GD-030"

    without = validate_play(proposal(v, 5, 2, wilds=1), {5: 2},
                            standing(6, 3), 1)
    assert without is not None
    assert without.reason == "you do not hold those cards", (
        f"a Jester that is not in hand cannot pad a set: {without!r}"
    )

    assert holds({5: 2, JESTER_RANK: 1}, rank=5, count=2, wilds=1,
                 wild_rank=JESTER_RANK) is True
    assert holds({5: 1, JESTER_RANK: 2}, rank=5, count=2, wilds=0,
                 wild_rank=JESTER_RANK) is False, (
        "a Jester adds to a set of rank 5 (GD-032); it is never itself one of "
        "the natural 5s the set is built from"
    )


def test_a_jester_never_improves_the_rank_of_the_set_it_joins() -> None:
    """GD-033: because a Jester adopts the rank of its companions it can only
    make a set larger, never stronger — there is no way to play a Jester as a
    rank better than the cards it accompanies.

    Asserted as an equivalence over every pile rank: a three-card set of two
    5s plus a Jester beats exactly the piles a three-card set of natural 5s
    beats — the ranks worse than 5, and nothing better — so the wild card
    buys no rank at all. The other half of the clause is that a Jester cannot
    simply be declared at a better rank: naming a rank the hand holds no
    natural cards of is refused as unheld, whatever the Jester is doing.
    """
    v = Variant.GREAT_DALMUTI
    padded = {5: 2, JESTER_RANK: 1}
    all_natural = {5: 3}
    for pile_rank in range(1, 13):
        pile = standing(pile_rank, 3)
        with_jester = validate_play(proposal(v, 5, 2, wilds=1), padded, pile, 1)
        natural = validate_play(proposal(v, 5, 3), all_natural, pile, 1)
        assert (with_jester is None) == (pile_rank > 5), (
            f"two 5s plus a Jester onto three {pile_rank}s: expected "
            f"{'accepted' if pile_rank > 5 else 'refused'} — a Jester cannot "
            f"improve the set's rank of 5 (GD-033), got {with_jester!r}"
        )
        assert (natural is None) == (pile_rank > 5), (
            f"three natural 5s onto three {pile_rank}s: expected "
            f"{'accepted' if pile_rank > 5 else 'refused'}, got {natural!r}"
        )
        if with_jester is not None:
            assert with_jester.reason == "that does not beat the current pile"

    declared_better = validate_play(proposal(v, 4, 2, wilds=1), padded,
                                    standing(5, 3), 1)
    assert declared_better is not None
    assert declared_better.reason == "you do not hold those cards", (
        f"a Jester cannot be declared at rank 4 to out-rank the 5s it joins "
        f"(GD-033), got {declared_better!r}"
    )


def test_a_president_lead_is_any_single_card_or_any_set_of_equal_rank() -> None:
    """PR-021: a lead is any single card, or any set of cards of equal rank,
    with no restriction on which rank may be led in the basic game; with a
    52-card deck the maximum natural set is four of a kind.

    Every rank in the deck — including rank 15, the "2", which the basic game
    lets a player lead like any other card — is asserted legal both as a
    single and as a four-card set. A fifth card is refused for not being
    held, since the deck holds only four of each rank. The one lead PR-021
    excludes, a set of no cards, is the refusal validate_play cites PR-021
    for.
    """
    v = Variant.PRESIDENT
    empty = validate_play(proposal(v, 9, 0), {9: 4}, OPEN, 1)
    assert empty is not None, "a zero-card lead must be refused"
    assert empty.reason == "a play must contain at least one card"
    assert empty.clause_id == "PR-021", (
        f"a zero-card lead must cite PR-021, got {empty.clause_id!r}"
    )

    for rank in sorted(build_deck(v)):
        single = validate_play(proposal(v, rank, 1), {rank: 4}, OPEN, 1)
        assert single is None, (
            f"PR-021 lets any single card be led, but rank {rank} was "
            f"refused: {single!r}"
        )
        four = validate_play(proposal(v, rank, 4), {rank: 4}, OPEN, 1)
        assert four is None, (
            f"four of a kind is a legal lead (PR-021), but rank {rank} was "
            f"refused: {four!r}"
        )

    over = validate_play(proposal(v, 15, 5), {15: 4}, OPEN, 1)
    assert over is not None
    assert over.reason == "you do not hold those cards", (
        f"a fifth card of a rank is unheld in a 52-card deck: {over!r}"
    )


def test_following_a_president_play_needs_a_strictly_higher_rank() -> None:
    """PR-024: "a single card is beaten by any higher single card. A set of
    cards can only be beaten by a higher set containing the same number of
    cards." On their turn a player either plays a strictly higher set of the
    same size, or passes.

    Swept over every rank in the deck against a standing 9, as singles and as
    pairs: exactly the ranks above 9 are accepted — the opposite direction to
    Great Dalmuti's GD-029 sweep above, which is the point of running both —
    rank 9 itself is refused because the beating set must be strictly higher,
    and every refusal cites PR-024. Counts always match the pile, so the
    count rule can never be what is doing the refusing.
    """
    v = Variant.PRESIDENT
    ranks = sorted(build_deck(v))
    hand = {rank: 4 for rank in ranks}
    for count in (1, 2):
        pile = standing(9, count)
        for rank in ranks:
            result = validate_play(proposal(v, rank, count), hand, pile, 1)
            assert (result is None) == (rank > 9), (
                f"{count} card(s) of rank {rank} onto {count} 9(s): expected "
                f"{'accepted' if rank > 9 else 'refused'} per PR-024, got "
                f"{result!r}"
            )
            if result is not None:
                assert result.reason == "that does not beat the current pile"
                assert result.clause_id == "PR-024", (
                    f"rank {rank} losing to a 9 must cite PR-024, got "
                    f"{result.clause_id!r}"
                )
