"""Gate for dom.dalmuti4.play-validation.

Verify method: digest-driven legal/illegal tables, plus a runtime sweep
confirming every clause id `validate_play` can emit for a variant is a real
clause id in *that variant's own* digest — never the other variant's — and
that the three rejections neither digest states as a game rule cite a
requirement token (a "req"-prefixed id) instead of a clause id.

The runtime-sweep tests below absorb the former
`tests/test_validation_clause_ids.py`, a Task 16 stopgap regression net that
sat outside the `test_gate_*` set the trace tooling tracks; it has been
deleted now that its guarantees live here, in this requirement's real gate.

# oft: test -> req~dom.dalmuti4.play-validation~1
"""

from __future__ import annotations

import re

import pytest

from conftest import DECOMP, VARIANTS, digest_clause_ids
from dalmuti4.contracts import PlayProposal, Variant
from dalmuti4.engine.deck import rank_direction
from dalmuti4.engine.validation import (REJECTION_CLAUSES, Pile, Rejection,
                                        validate_play)

OPEN = Pile(is_open=True, rank=0, count=0, played_by_seat=-1)

DIGEST_FILE = {
    Variant.GREAT_DALMUTI: "dalmuti.md",
    Variant.PRESIDENT: "president.md",
}

REQUIREMENT_TOKEN = re.compile(r"^req~[a-z][a-z0-9.-]*~\d+$")

SPEC_REQUIREMENT_HEADING = re.compile(r"^#{3}\s+(req~[a-z][a-z0-9.-]*~\d+)",
                                      re.M)


def proposal(v: Variant, rank: int, count: int, wilds: int = 0,
             seat: int = 1) -> PlayProposal:
    return PlayProposal(variant=v, seat_index=seat, rank=rank, count=count,
                        wilds=wilds)


@pytest.mark.parametrize("variant", VARIANTS)
def test_legal_and_illegal_plays_per_digest(variant: object) -> None:
    """Each digest case for legal and illegal plays resolves as the clause
    says, and every rejection cites its clause id."""
    v = Variant(variant)
    if v is Variant.GREAT_DALMUTI:
        hand = {4: 1, 7: 2, 8: 3, 13: 1}
        standing = Pile(False, 9, 3, 0)
        assert validate_play(proposal(v, 8, 3), hand, standing, 1) is None
        assert validate_play(proposal(v, 7, 2, wilds=1), hand, standing, 1) is None
        weaker = validate_play(proposal(v, 12, 3), hand, standing, 1)
        assert weaker is not None and weaker.clause_id
    else:
        hand = {5: 1, 9: 2, 11: 3}
        standing = Pile(False, 8, 3, 0)
        assert validate_play(proposal(v, 11, 3), hand, standing, 1) is None
        weaker = validate_play(proposal(v, 5, 3), hand, standing, 1)
        assert weaker is not None and weaker.clause_id
    assert validate_play(proposal(v, list(hand)[0], 1), hand, OPEN, 1) is None


def test_acceptance_implies_the_hand_holds_the_cards() -> None:
    """No accepted play names cards absent from the server-held hand."""
    v = Variant.GREAT_DALMUTI
    hand = {8: 2}
    assert validate_play(proposal(v, 8, 2), hand, OPEN, 1) is None
    too_many = validate_play(proposal(v, 8, 3), hand, OPEN, 1)
    assert too_many is not None
    absent = validate_play(proposal(v, 4, 1), hand, OPEN, 1)
    assert absent is not None


def test_a_rejection_names_the_condition_and_its_clause() -> None:
    """`04_acceptance.md`'s "a play naming cards not held is rejected
    (failure)" scenario ends "Then the play is rejected naming the
    condition". The linked test asserted only that a rejection was
    returned."""
    from dalmuti4 import commands

    v = Variant.GREAT_DALMUTI
    hand = {5: 3}
    absent = validate_play(proposal(v, 4, 2), hand, OPEN, 1)
    assert absent is not None
    assert absent.clause_id, "every rejection cites a digest clause"
    rendered = commands.rejection_text(absent)
    assert absent.clause_id in rendered
    assert "4" in rendered or "hold" in rendered.lower(), (
        f"the refusal must name the failing condition; got {rendered!r}")


@pytest.mark.parametrize("variant", VARIANTS)
def test_count_mismatch_is_rejected(variant: object) -> None:
    """A play whose card count differs from the pile's is refused where the
    digest requires matching counts (GD-030, PR-025)."""
    v = Variant(variant)
    if v is Variant.GREAT_DALMUTI:
        hand, standing = {8: 3}, Pile(False, 9, 2, 0)
    else:
        hand, standing = {11: 3}, Pile(False, 9, 2, 0)
    mismatch = validate_play(proposal(v, list(hand)[0], 3), hand, standing, 1)
    assert mismatch is not None
    assert validate_play(proposal(v, list(hand)[0], 2), hand, standing, 1) is None


def test_out_of_turn_play_is_rejected() -> None:
    """A play from a seat the turn pointer does not name is refused."""
    v = Variant.GREAT_DALMUTI
    rejected = validate_play(proposal(v, 8, 1, seat=2), {8: 1}, OPEN,
                             current_seat=1)
    assert rejected is not None
    assert rejected.clause_id


def _is_requirement_token(clause_id: str) -> bool:
    """Whether `clause_id` cites a spec requirement rather than a vendored
    digest clause — see REJECTION_CLAUSES's docstring in validation.py.
    """
    return bool(REQUIREMENT_TOKEN.match(clause_id))


def _spec_requirement_ids() -> frozenset[str]:
    """Every requirement id headed in decomposition/01_spec.md.

    Mirrors `digest_clause_ids` so a typo'd requirement token is caught the
    same way a typo'd `GD-`/`PR-` clause id would be.
    """
    text = (DECOMP / "01_spec.md").read_text(encoding="utf-8")
    return frozenset(SPEC_REQUIREMENT_HEADING.findall(text))


def _rejection_cases(variant: Variant) -> dict[str, Rejection]:
    """One illegal proposal per rejection branch of `validate_play`, keyed
    by the same names REJECTION_CLAUSES uses (plus the two branches that
    cite a clause id directly, bypassing the table entirely).

    Absorbed from the former tests/test_validation_clause_ids.py, whose
    case construction this mirrors, so any future branch added to
    validate_play only needs its case added in one place.
    """
    direction = rank_direction(variant)
    strong, weak = direction.strongest_rank, direction.weakest_rank
    # For Great Dalmuti, weakest_rank is the Jester (wild) — use a plain
    # numbered second rank instead so these cases exercise ordinary-card
    # comparison, not the wild-card path.
    if variant is Variant.GREAT_DALMUTI:
        weak = 12
    wild_rank = 13 if variant is Variant.GREAT_DALMUTI else None

    hand = {strong: 2, weak: 2}
    standing = Pile(is_open=False, rank=strong, count=2, played_by_seat=1)

    cases = {
        "out_of_turn": validate_play(
            PlayProposal(variant, seat_index=1, rank=strong, count=1, wilds=0),
            hand, OPEN, current_seat=0),
        "min_count": validate_play(
            PlayProposal(variant, seat_index=0, rank=strong, count=0, wilds=0),
            hand, OPEN, current_seat=0),
        # a play cannot contain a negative number of wilds (for a variant
        # with a wild rank; for a variant with none, precedence hands this
        # to the "no wild cards" branch instead — see validate_play).
        "negative_wilds": validate_play(
            PlayProposal(variant, seat_index=0, rank=strong, count=1, wilds=-1),
            hand, OPEN, current_seat=0),
        "rank_not_in_deck": validate_play(
            PlayProposal(variant, seat_index=0, rank=999, count=1, wilds=0),
            hand, OPEN, current_seat=0),
        "cards_not_held": validate_play(
            PlayProposal(variant, seat_index=0, rank=strong, count=99, wilds=0),
            hand, OPEN, current_seat=0),
        # count mismatch against a standing pile (pile.count=2, played=1)
        "count_mismatch": validate_play(
            PlayProposal(variant, seat_index=0, rank=weak, count=1, wilds=0),
            hand, standing, current_seat=0),
        # does not beat the standing pile: matching count, weaker rank
        "does_not_beat": validate_play(
            PlayProposal(variant, seat_index=0, rank=weak, count=2, wilds=0),
            hand, standing, current_seat=0),
    }
    if wild_rank is None:
        # "this variant has no wild cards" is only reachable when the
        # variant has no wild rank at all.
        cases["no_wild_cards"] = validate_play(
            PlayProposal(variant, seat_index=0, rank=strong, count=1, wilds=1),
            hand, OPEN, current_seat=0)

    for name, rejection in cases.items():
        assert rejection is not None, f"expected {name!r} case to be illegal"
    return cases


@pytest.mark.parametrize("variant", VARIANTS)
def test_rejection_clause_ids_are_scoped_to_their_own_variant(
        variant: object) -> None:
    """Every clause id `validate_play` can emit for a variant — both what
    REJECTION_CLAUSES declares and what actually comes back at runtime — is
    a real clause id in *that variant's own* digest, never the other
    variant's. The runtime half is what catches a call site that cites a
    clause id directly, bypassing the table entirely (the mechanism behind
    a past defect: a hardcoded Great-Dalmuti-only id reaching President
    players). Requirement-token citations (the "req"-prefixed ids) are a
    distinct, allowed category checked separately below.
    """
    v = Variant(variant)
    own_ids = set(digest_clause_ids(DIGEST_FILE[v]))

    for key, clause_id in REJECTION_CLAUSES[v].items():
        if _is_requirement_token(clause_id):
            continue
        assert clause_id in own_ids, (
            f"{variant}: REJECTION_CLAUSES[{key!r}] cites {clause_id}, "
            f"not found in {DIGEST_FILE[v]}"
        )

    for name, rejection in _rejection_cases(v).items():
        if _is_requirement_token(rejection.clause_id):
            continue
        assert rejection.clause_id in own_ids, (
            f"{variant}: {name} emitted {rejection.clause_id!r} "
            f"({rejection.reason!r}), not found in {DIGEST_FILE[v]}"
        )


@pytest.mark.parametrize("variant", VARIANTS)
def test_non_rule_rejections_cite_requirement_tokens_not_clause_ids(
        variant: object) -> None:
    """Out-of-turn, negative-wilds, and unheld-cards are engine invariants
    that no digest clause states as a game rule in either rulebook —
    validate_play cites a "req"-prefixed requirement token for each instead of
    a `GD-`/`PR-` clause id (REJECTION_CLAUSES's docstring in validation.py;
    rfi.md R-002), and that token names a real requirement in the spec.

    President has no wild rank at all (PR-027), so a negative-wilds proposal
    there hits the "no wild cards" branch — a real digest clause — before
    the negative-wilds guard is ever reached; that branch is checked
    elsewhere. This test's negative-wilds case is exercised only for Great
    Dalmuti, the variant where the branch is actually reachable.
    """
    requirement_ids = _spec_requirement_ids()
    v = Variant(variant)
    cases = _rejection_cases(v)
    names = ["out_of_turn", "cards_not_held"]
    if v is Variant.GREAT_DALMUTI:
        names.append("negative_wilds")
    for name in names:
        clause_id = cases[name].clause_id
        assert _is_requirement_token(clause_id), (
            f"{variant}: {name} cites {clause_id!r}, expected a "
            f'"req"-prefixed requirement token'
        )
        assert clause_id in requirement_ids, (
            f"{variant}: {name} cites {clause_id!r}, which is not a real "
            f"requirement id in decomposition/01_spec.md"
        )


@pytest.mark.parametrize("variant", VARIANTS)
def test_every_rejection_clause_table_entry_is_exercised(
        variant: object) -> None:
    """Every clause id REJECTION_CLAUSES declares for a variant is actually
    produced by some rejection, so a table entry cannot drift stale — cite
    a clause validate_play no longer emits — unnoticed.
    """
    v = Variant(variant)
    seen_ids = {rejection.clause_id for rejection in _rejection_cases(v).values()}
    table_ids = set(REJECTION_CLAUSES[v].values())
    assert table_ids <= seen_ids, (
        f"{variant}: REJECTION_CLAUSES ids not exercised by any "
        f"constructed case: {table_ids - seen_ids}"
    )
