"""Play validation and legal-play enumeration.

# oft: impl -> req~dom.dalmuti4.play-validation~1
# oft: impl -> req~dom.dalmuti4.legal-plays~1

Shapes: rules-engine (validation — the rules are digest data, and every
rejection carries the clause id it failed) and search-solver (enumeration —
whose results are checked by the independent validator in this same module).
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType

from ..contracts import PlayProposal, Variant

REJECTION_CLAUSES: MappingProxyType[Variant, MappingProxyType[str, str]] = (
    MappingProxyType({
        Variant.GREAT_DALMUTI: MappingProxyType({
            # Neither digest states out-of-turn illegality as a game rule —
            # it is a turn-order invariant the engine enforces, not a
            # citable clause. See REJECTION_CLAUSES's docstring and
            # rfi.md R-002.
            "out_of_turn": "req~dom.dalmuti4.play-validation~1",
            "min_count": "GD-027",
            "rank_not_in_deck": "GD-001",
            # GD-030 ("card count MUST match the number led") is the count
            # rule; GD-029 ("following a lead") is the rank rule. President
            # splits the same two concerns the same way — see PR-025/PR-024
            # below.
            "count_mismatch": "GD-030",
            "does_not_beat": "GD-029",
        }),
        Variant.PRESIDENT: MappingProxyType({
            "out_of_turn": "req~dom.dalmuti4.play-validation~1",
            # PR-021 and GD-027 are both headed "what constitutes a legal
            # lead" and both establish the one-or-more-cards minimum.
            "min_count": "PR-021",
            # PR-001 and GD-001 are both headed "deck composition".
            "rank_not_in_deck": "PR-001",
            # GD-030's heading ("card count MUST match the number led") is
            # character-identical to PR-025's; both state the same-size
            # requirement, with pagat's worked example ("not with a single
            # king, and not with three sevens"). PR-025 is the count-rule
            # counterpart, not PR-024.
            "count_mismatch": "PR-025",
            # GD-029 ("following a lead") and PR-024 ("following a play")
            # are genuine counterparts: both state the strictly-better-rank
            # requirement. President splits count and rank into PR-025 and
            # PR-024 exactly as Great Dalmuti splits them into GD-030 and
            # GD-029 — they are not the same clause.
            "does_not_beat": "PR-024",
        }),
    })
)
"""Per-variant citations for `validate_play`'s rejections that have a
digest clause on both sides (req~q.rules-fidelity~1). `out_of_turn` cites a
requirement token rather than a digest clause on *either* side — see the
comment above and rfi.md R-002. Two further rejections have no clean digest
counterpart on either side and are cited directly rather than through this
table — see the comments at their call sites in `validate_play`: negative-
wilds is a genuine input-shape invariant with no domain-rule owner
(req~sec.input-validation~1's crafted-play obstacle), not a stated game
rule. "You do not hold those cards" cites req~dom.dalmuti4.play-validation~1
instead, because that requirement's own "cards not held" obstacle is the
owner of this exact check, not the security requirement it discharges. The
"no wild cards" rejection is a real digest clause (PR-027) cited directly
because the Great Dalmuti's basic game has wild Jesters, so no GD clause
states this and the branch is unreachable there.
"""


@dataclass(frozen=True)
class Pile:
    """The current winning play a challenger must beat.

    `is_open` is True when no play stands — a fresh trick, where any legal set
    may be led (GD-027, PR-021).
    """

    is_open: bool
    rank: int
    count: int
    played_by_seat: int


@dataclass(frozen=True)
class Rejection:
    """Why a play was refused.

    `clause_id` cites the digest clause the play violated, so a disputing
    player can be shown the exact rule (req~q.rules-fidelity~1).
    """

    reason: str
    clause_id: str


def validate_play(proposal: PlayProposal, hand: dict[int, int], pile: Pile,
                  current_seat: int) -> Rejection | None:
    """Validate a proposed play; return None when it is legal.

    Precondition: `hand` is the server-held hand for `proposal.seat_index`.
    Postcondition: returns a Rejection unless all hold — the proposal's seat is
    `current_seat`; the hand holds the named cards; the play is a set of one
    rank optionally completed by wilds — `proposal.rank` names the set's rank
    directly and a wild only ever adds to `count`, so a wild can make a set
    larger but never changes, and therefore never improves, its rank
    (GD-033); and either the pile is open or the play beats it per the
    variant digest, matching its card count (GD-030, PR-025).
    Postcondition: this function never mutates `hand` and never writes state.
    """
    from .deck import build_deck
    from .hand import holds
    from .variants import resolve

    rules = resolve(proposal.variant.value)
    clauses = REJECTION_CLAUSES[proposal.variant]
    if proposal.seat_index != current_seat:
        # No digest clause on either side states out-of-turn illegality — it
        # is a turn-order invariant the engine enforces (see
        # REJECTION_CLAUSES's docstring and rfi.md R-002).
        return Rejection("it is not your turn", clauses["out_of_turn"])
    if proposal.count < 1:
        return Rejection("a play must contain at least one card",
                         clauses["min_count"])
    if rules.wild_rank is None and proposal.wilds != 0:
        # Checked ahead of the negative-wilds guard below so a variant with
        # no wild rank at all (today: President) tells the player about the
        # actual operative rule (PR-027) even when wilds is negative,
        # instead of the input-shape complaint. Great Dalmuti's basic game
        # has wild Jesters, so no GD clause states "no wild cards" and this
        # branch never fires for it.
        return Rejection("this variant has no wild cards", "PR-027")
    if proposal.wilds < 0:
        # No digest clause on either side states this — it is a proposal
        # shape check, not a game rule (req~sec.input-validation~1; see
        # REJECTION_CLAUSES's docstring).
        return Rejection("a play cannot contain a negative number of wilds",
                         "req~sec.input-validation~1")
    if proposal.rank not in build_deck(proposal.variant):
        return Rejection(f"rank {proposal.rank} is not in this deck",
                         clauses["rank_not_in_deck"])
    if not holds(hand, proposal.rank, proposal.count, proposal.wilds,
                 rules.wild_rank if rules.wild_rank is not None else -1):
        # No digest clause on either side states this — it is a server-side
        # hand-integrity check, not a stated game rule. It cites
        # req~dom.dalmuti4.play-validation~1, whose "cards not held" obstacle
        # names this exact check and is the owner; that obstacle text itself
        # discharges req~sec.input-validation~1's crafted-play obstacle, so
        # the domain requirement is cited here, not the security delegate.
        return Rejection("you do not hold those cards",
                         "req~dom.dalmuti4.play-validation~1")
    total = proposal.count + proposal.wilds
    if pile.is_open:
        return None
    if not beats_pile(proposal.variant, proposal.rank, total, pile):
        if rules.counts_must_match and total != pile.count:
            return Rejection(
                f"you must play exactly {pile.count} cards",
                clauses["count_mismatch"])
        return Rejection("that does not beat the current pile",
                         clauses["does_not_beat"])
    return None


def beats_pile(variant: Variant, rank: int, count: int, pile: Pile) -> bool:
    """Whether a set of `count` cards at `rank` beats `pile`.

    Postcondition: False whenever the counts differ, because both variants
    require the played count to match the count led (GD-030, PR-025).
    Postcondition: rank comparison is delegated to req~dom.dalmuti4.rank-ordering~1
    so the variant's direction is applied in exactly one place.
    """
    from .deck import beats
    from .variants import resolve

    if pile.is_open:
        return count >= 1
    if resolve(variant.value).counts_must_match and count != pile.count:
        return False
    return beats(variant, rank, pile.rank)


def enumerate_legal_plays(variant: Variant, hand: dict[int, int],
                          pile: Pile, seat_index: int) -> tuple[PlayProposal, ...]:
    """Every distinct legal play available to `seat_index`, grouped by rank.

    Postcondition (solver/validator agreement): every returned proposal is
    accepted by validate_play against the same hand and pile, and no legal play
    is omitted — the enumeration is complete as well as sound.
    Postcondition: results are distinct by (rank, count, wilds).
    """
    from .variants import resolve

    rules = resolve(variant.value)
    wild_rank = rules.wild_rank
    wilds_held = hand.get(wild_rank, 0) if wild_rank is not None else 0
    plays: list[PlayProposal] = []
    for rank, held in sorted(hand.items()):
        if wild_rank is not None and rank == wild_rank:
            continue
        for natural in range(1, held + 1):
            for wilds in range(0, wilds_held + 1):
                proposal = PlayProposal(variant=variant, seat_index=seat_index,
                                        rank=rank, count=natural, wilds=wilds)
                if validate_play(proposal, hand, pile, seat_index) is None:
                    plays.append(proposal)
    if wild_rank is not None and wilds_held:
        for wilds_only in range(1, wilds_held + 1):
            proposal = PlayProposal(variant=variant, seat_index=seat_index,
                                    rank=wild_rank, count=wilds_only, wilds=0)
            if validate_play(proposal, hand, pile, seat_index) is None:
                plays.append(proposal)
    return tuple(plays)


def prompt_needs_picker(plays: tuple[PlayProposal, ...],
                        control_budget: int) -> bool:
    """Whether the legal-play set exceeds what one message can show as buttons.

    Postcondition: True when len(plays) > control_budget, which makes the
    caller present a rank-then-count picker rather than truncate the options
    (req~q.usability~1).
    """
    return len(plays) > control_budget
