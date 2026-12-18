"""The taxation exchange: an all-or-nothing card transfer saga.

# oft: impl -> req~dom.dalmuti4.taxation~1

Shape: workflow-saga. Step list with compensations in decomposition/02_logic.md.
Idempotency key: (game_id, round_number, "taxation").
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from ..contracts import Variant
from .deck import rank_direction
from .hand import add_cards, remove_cards
from .variants import schedule_pairs


@dataclass(frozen=True)
class Transfer:
    """One required card movement between two seats.

    `giver_chooses` is False for the low-role side, which must surrender its
    best cards, and True for the high-role side, which returns cards freely
    (GD-018, PR-016). This asymmetry — the low side has no discretion, the
    high side has total discretion — is the exchange's defining feature and
    is stated with deliberate emphasis in both digests (GD-052, PR-043).
    """

    from_seat: int
    to_seat: int
    card_count: int
    giver_chooses: bool


@dataclass(frozen=True)
class ExchangeRun:
    """Persisted saga state for one taxation exchange.

    `escrow` holds cards removed from hands but not yet delivered; the
    invariant every step preserves is that the union of all hands plus escrow
    equals the dealt deck.
    `variant` fixes which rank direction (Task 5) governs "best"/"worst" card
    selection for this run: rank direction is variant data, never a hardcoded
    comparison, so every step that orders cards reads it from here rather
    than guessing.
    `defaulted_seats` records which seats had the stall-handling default
    applied to their return (`await_returns`), so a caller can announce the
    default without needing the `stalled_seats` value that produced it.
    """

    game_id: str
    round_number: int
    variant: Variant
    transfers: tuple[Transfer, ...]
    completed_steps: tuple[str, ...]
    escrow: dict[int, dict[int, int]] = field(default_factory=dict)
    defaulted_seats: tuple[int, ...] = ()


def resolve_schedule(hierarchy: tuple[int, ...],
                     schedule: tuple[tuple[int, int], ...]) -> tuple[Transfer, ...]:
    """Step 1 (forward): produce the ordered transfer list.

    Postcondition: pure read — no compensation needed.
    Postcondition: seats holding a neutral middle role appear in no transfer
    (GD-019, PR-009a).
    Postcondition: `hierarchy[i]` is the seat index at hierarchy rank `i`
    (matching `roles.seat_order_for_round`); every `Transfer.from_seat` and
    `to_seat` names an actual seat index, resolved via `schedule_pairs`
    rather than the raw hierarchy rank itself.
    """
    transfers: list[Transfer] = []
    for top_seat, bottom_seat, cards in schedule_pairs(hierarchy, schedule):
        transfers.append(Transfer(from_seat=bottom_seat, to_seat=top_seat,
                                  card_count=cards, giver_chooses=False))
        transfers.append(Transfer(from_seat=top_seat, to_seat=bottom_seat,
                                  card_count=cards, giver_chooses=True))
    return tuple(transfers)


def _select_cards(hand: dict[int, int], count: int, variant: Variant,
                  strongest: bool) -> dict[int, int]:
    """The `count` most extreme cards in `hand` under `variant`'s rank order.

    `strongest=True` selects the best cards a low-role seat must surrender
    without choice (GD-018, PR-016). `strongest=False` selects the worst
    cards used as the stall-handling default for a high-role seat's return.
    Rank direction is read from `rank_direction` (Task 5) rather than
    hardcoded, so this one function is correct for both variants: Great
    Dalmuti's low_is_strong=True makes ascending rank strongest-first
    (GD-028); President's low_is_strong=False makes descending rank
    strongest-first (PR-023).

    Precondition: `hand` holds at least `count` cards, else ValueError.
    """
    ascending = rank_direction(variant).low_is_strong == strongest
    chosen: dict[int, int] = {}
    remaining = count
    for rank in sorted(hand, reverse=not ascending):
        if remaining <= 0:
            break
        take = min(hand[rank], remaining)
        chosen[rank] = take
        remaining -= take
    if remaining > 0:
        raise ValueError(f"hand holds fewer than {count} cards")
    return chosen


def _validate_chosen_count(cards: dict[int, int], required: int,
                           seat: int) -> None:
    """Reject a chosen return whose cards do not sum to exactly `required`,
    or that names a zero-or-negative count for any rank.

    Precondition: none — `cards` is client-supplied input; GD-018/GD-019
    require a high-role seat's return to be exactly its required count,
    never more or fewer.
    Postcondition: raises ValueError naming the seat and rank when any entry
    in `cards` is <= 0 — a zero-valued entry sums correctly (so the total
    check alone would accept it) but is malformed: it is not a valid hand
    entry (hands never carry zero-valued entries) and, worse, `remove_cards`
    with `count == 0` for a rank the giver's hand does not hold is defined
    as a no-op, so a zero entry would ride through escrow untouched and
    silently break `compensate`'s later bookkeeping for that rank. Checked
    before the sum check so the more specific, more informative error wins
    when both would fire.
    Postcondition: raises ValueError naming the seat, the required count,
    and the supplied count when the sum differs from `required`; returns
    None when every entry is positive and the sum matches.
    Postcondition: runs, and raises, before any mutation of `hands` — this
    validation must complete before `_escrow_all` is ever called, so a
    rejection here never leaves a partial escrow behind.
    This is the same client-input posture `hand.holds`'s docstring documents
    (discharged by req~sec.input-validation~1).
    """
    for rank, count in cards.items():
        if count <= 0:
            raise ValueError(
                f"seat {seat} chose {count} card(s) of rank {rank}, which "
                f"is not a valid positive count"
            )
    supplied = sum(cards.values())
    if supplied != required:
        raise ValueError(
            f"seat {seat} chose {supplied} card(s) but must return exactly "
            f"{required}"
        )


def _escrow_all(run: ExchangeRun, hands: dict[int, dict[int, int]],
                picks: list[tuple[int, dict[int, int]]],
                step: str) -> ExchangeRun:
    """Remove every (seat, cards) pick in `picks` from `hands`, atomically.

    Every removal is proven against a private working copy — seeded from
    `hands` and updated pick by pick, so a seat that recurs across picks is
    validated against the cumulative effect of its own earlier picks in this
    same call — before any of it is written back.
    Postcondition: either every pick in the batch succeeds and `hands` is
    updated exactly once with the full result, with `run`'s escrow and
    `completed_steps` recording it, or an exception propagates and `hands`
    is left byte-identical to how this call found it — no partial removal
    is ever visible to a caller that catches the exception.
    """
    escrow = {s: dict(c) for s, c in run.escrow.items()}
    working: dict[int, dict[int, int]] = {}
    for seat, cards in picks:
        hand = working.get(seat, hands[seat])
        for rank, count in cards.items():
            hand = remove_cards(hand, rank, count)
        working[seat] = hand
        bucket = escrow.setdefault(seat, {})
        for rank, count in cards.items():
            bucket[rank] = bucket.get(rank, 0) + count
    hands.update(working)
    steps = run.completed_steps if step in run.completed_steps \
        else run.completed_steps + (step,)
    return replace(run, completed_steps=steps, escrow=escrow)


def collect_required(run: ExchangeRun,
                     hands: dict[int, dict[int, int]]) -> ExchangeRun:
    """Step 2 (forward): escrow each low-role player's required best cards.

    Postcondition: the cards are chosen automatically because the digest gives
    the giver no choice; hands lose exactly the escrowed cards.
    Postcondition: every seat's removal is validated before any of them is
    applied to `hands` — a seat that cannot supply its required count raises
    and leaves `hands` exactly as it found it, rather than destroying cards
    already removed from an earlier seat in the same call.
    Postcondition: a genuine re-entry guard, not just a marker one — when
    "collect-required" is already in `run.completed_steps`, this is a no-op:
    `hands` is left untouched and `run` is returned unchanged (same object).
    A crash-recovery caller that retries this step against an already-marked
    run must not have its escrow re-delivered or its hands re-debited; a
    marker that dedupes only its own label while the underlying removal
    repeats is not idempotent, it only looks idempotent.
    Compensation: `compensate` returns every escrowed card to its source hand.
    """
    if "collect-required" in run.completed_steps:
        return run
    picks: list[tuple[int, dict[int, int]]] = []
    for transfer in run.transfers:
        if transfer.giver_chooses:
            continue
        cards = _select_cards(hands[transfer.from_seat], transfer.card_count,
                              run.variant, strongest=True)
        picks.append((transfer.from_seat, cards))
    return _escrow_all(run, hands, picks, "collect-required")


def default_selection(hand: dict[int, int], count: int,
                      variant: Variant) -> dict[int, int]:
    """The digest's default return for a high seat: its `count` WORST cards.

    The same selection `await_returns` applies to a seat absent from
    `chosen`, exposed on its own for the settle's partial-pick completion: a
    seat that chose some of its owed cards and went silent keeps its picks,
    and only the REMAINDER takes this default — so the caller needs the bare
    selection over the hand net of what was already chosen, outside the
    escrow steps.
    """
    return _select_cards(hand, count, variant, strongest=False)


def await_returns(run: ExchangeRun, chosen: dict[int, dict[int, int]],
                  stalled_seats: tuple[int, ...],
                  hands: dict[int, dict[int, int]]) -> ExchangeRun:
    """Step 3 (forward): escrow the high-role players' freely chosen returns.

    Postcondition: a seat in `stalled_seats`, or a seat simply absent from
    `chosen`, has the digest's default selection applied on its behalf and
    its index recorded in the returned run's `defaulted_seats` (delegated to req~dom.dalmuti4.stall-handling~1), so a caller can announce the default
    without blocking the round.
    Precondition: `hands` is the live hand mapping the other steps mutate.
    Precondition: a seat present in `chosen` must supply cards summing to
    exactly its transfer's required count, else ValueError — an under- or
    over-sized chosen return is rejected rather than silently completing the
    exchange with the wrong hand sizes (GD-018/GD-019).
    Postcondition: every seat's removal is validated before any of them is
    applied to `hands` — a chosen return naming cards the seat does not hold
    raises and leaves `hands` exactly as it found it, rather than partially
    removing some of the named ranks.
    Postcondition: a genuine re-entry guard, not just a marker one — when
    "await-returns" is already in `run.completed_steps`, this is a no-op:
    `hands` is left untouched and `run` is returned unchanged (same object),
    regardless of what `chosen`/`stalled_seats` say on the retry. Escrow must
    not be re-delivered and every low seat must not be taxed twice just
    because a crash-recovery caller replayed an already-completed step.
    """
    if "await-returns" in run.completed_steps:
        return run
    picks: list[tuple[int, dict[int, int]]] = []
    defaulted: list[int] = []
    for transfer in run.transfers:
        if not transfer.giver_chooses:
            continue
        seat = transfer.from_seat
        if seat in stalled_seats or seat not in chosen:
            cards = _select_cards(hands[seat], transfer.card_count,
                                  run.variant, strongest=False)
            defaulted.append(seat)
        else:
            cards = chosen[seat]
            _validate_chosen_count(cards, transfer.card_count, seat)
        picks.append((seat, cards))
    updated = _escrow_all(run, hands, picks, "await-returns")
    if defaulted:
        merged = tuple(sorted(set(updated.defaulted_seats) | set(defaulted)))
        updated = replace(updated, defaulted_seats=merged)
    return updated


def apply_transfers(run: ExchangeRun,
                    hands: dict[int, dict[int, int]]
                    ) -> tuple[dict[int, dict[int, int]], ExchangeRun]:
    """Step 4 (forward): move all escrowed cards to their destinations.

    Postcondition: all-or-nothing — either every transfer lands or the caller
    compensates and no hand is changed. Every escrowed transfer of this
    exchange lands together in this one step, matching both digests'
    "exchanges are simultaneous" rule (GD-020, PR-017a) rather than
    delivering one pair before the next is even chosen.
    Postcondition: returns `(delivered_hands, updated_run)`. `delivered_hands`
    is a new mapping; the caller's `hands` argument is never mutated, so a
    caller still holding the pre-call `hands` can call `compensate` against
    it and get an exact inverse.
    Postcondition: `updated_run` is a new `ExchangeRun` built with `replace`,
    exactly like every other step in this saga — the `run` argument itself
    is never mutated, honoring its frozen-dataclass contract. `updated_run`
    carries "apply-transfers" appended to `completed_steps`.
    Postcondition: a genuine re-entry guard, not just a marker one — when
    "apply-transfers" is already in `run.completed_steps`, this call is a
    no-op: it returns `(dict(hand) for each seat in hands, run)` — a plain
    copy of `hands` with escrow *not* re-added, and `run` itself unchanged
    (same object) — rather than delivering the same escrow to its
    destinations a second time. Per `compensate`'s documented precondition,
    a caller retrying against an already-marked run is expected to pass the
    post-transfer `hands` `apply_transfers` returned the first time, so
    returning it untouched is the correct no-op, not merely a safe-looking
    one; passing pre-transfer `hands` against an already-marked `run` is a
    caller error this function cannot detect (it has no way to tell the two
    mappings apart from shape alone), the same limitation `compensate`'s
    docstring already calls out. Clearing `run.escrow` remains `commit`'s
    job (step 5) once the exchange is marked terminal, not this step's.
    """
    if "apply-transfers" in run.completed_steps:
        return {seat: dict(hand) for seat, hand in hands.items()}, run
    updated_run = replace(run, completed_steps=
                          run.completed_steps + ("apply-transfers",))
    destination = {t.from_seat: t.to_seat for t in run.transfers}
    updated = {seat: dict(hand) for seat, hand in hands.items()}
    for seat, cards in run.escrow.items():
        target = destination[seat]
        for rank, count in cards.items():
            updated[target] = add_cards(updated[target], rank, count)
    return updated, updated_run


def compensate(run: ExchangeRun,
               hands: dict[int, dict[int, int]]) -> dict[int, dict[int, int]]:
    """Reverse this run's escrowed cards against the hands the caller holds.

    Reversible states, distinguished by `run.completed_steps`:
    - nothing escrowed yet: returns `hands` unchanged.
    - "collect-required" and/or "await-returns" have run but
      "apply-transfers" has not: `hands` must be the pre-transfer mapping
      those steps mutated; every escrowed card is credited back to the
      source hand it was removed from.
    - "apply-transfers" has run but "commit" has not: `hands` must be the
      post-transfer mapping `apply_transfers` returned (the first element of
      its `(hands, run)` result); every escrowed card is first debited from
      the destination hand it was delivered to, then credited back to its
      source hand — undoing the same multiset move in the opposite order.
    Precondition: when "apply-transfers" is in `run.completed_steps`, `hands`
    is the hands mapping `apply_transfers` returned, not the one it was
    given.
    Postcondition: `run.completed_steps` is no longer trusted blindly — before
    choosing a branch, every escrowed entry's destination hand is checked
    against what that branch's `run.completed_steps` claims, and a
    disagreement raises ValueError naming the mismatch rather than silently
    duplicating or under-reversing cards:
    - when "apply-transfers" is claimed but a destination does not actually
      hold its escrowed cards, the branch is impossible — this is an
      unambiguous, certain signal (a hand cannot hold more than it has), so
      it always raises.
    - when "apply-transfers" is *not* claimed (a caller passing a stale,
      pre-`apply_transfers` `run` — e.g. via the discarding
      `after, _ = apply_transfers(stalled, hands)` pattern) but *every*
      escrowed entry's destination already holds its escrowed cards, `hands`
      is evidently the post-transfer mapping even though `run` does not say
      so; crediting escrow back to source without first debiting the
      destination would duplicate every escrowed card, so this raises too.
      Requiring *every* entry to agree (not merely one) avoids a false
      positive from a hand that coincidentally already holds enough of some
      rank for reasons unrelated to this run's escrow (ranks are fungible —
      one card of rank 9 looks identical to any other), which the mandated
      `test_failure_at_each_step_compensates_to_the_pre_exchange_state`
      exercises directly (some but not all of its destinations coincidentally
      already hold enough of a returned rank).
    Postcondition: not reversible once "commit" has run — `commit` clears
    `run.escrow` because the terminal step has no compensation, so the
    record needed to reverse anything is gone; raises ValueError naming that
    reason rather than silently returning a card-duplicating result.
    """
    if "commit" in run.completed_steps:
        raise ValueError(
            "cannot compensate: commit already cleared this run's escrow "
            "(the terminal step has no compensation)"
        )
    destination = {t.from_seat: t.to_seat for t in run.transfers}
    claims_applied = "apply-transfers" in run.completed_steps

    def destination_already_has(seat: int, cards: dict[int, int]) -> bool:
        dest_hand = hands.get(destination[seat], {})
        return all(dest_hand.get(rank, 0) >= count
                  for rank, count in cards.items())

    if claims_applied:
        for seat, cards in run.escrow.items():
            if not destination_already_has(seat, cards):
                raise ValueError(
                    f"cannot compensate: run claims 'apply-transfers' "
                    f"completed but seat {destination[seat]} does not hold "
                    f"the {cards} card(s) escrowed from seat {seat} - pass "
                    f"the hands mapping apply_transfers returned, not a "
                    f"pre-transfer mapping"
                )
    elif run.escrow and all(destination_already_has(seat, cards)
                            for seat, cards in run.escrow.items()):
        raise ValueError(
            "cannot compensate: 'run' has no 'apply-transfers' marker, but "
            "every escrowed card is already sitting in its destination hand "
            "- this looks like a stale, pre-apply_transfers run passed "
            "alongside post-transfer hands; pass the run apply_transfers "
            "returned instead"
        )

    restored = {seat: dict(hand) for seat, hand in hands.items()}
    if claims_applied:
        for seat, cards in run.escrow.items():
            target = destination[seat]
            for rank, count in cards.items():
                restored[target] = remove_cards(restored[target], rank, count)
    for seat, cards in run.escrow.items():
        for rank, count in cards.items():
            restored[seat] = add_cards(restored[seat], rank, count)
    return restored


def commit(run: ExchangeRun) -> ExchangeRun:
    """Step 5 (forward): mark the exchange committed and clear its escrow.

    Called by the round-lifecycle caller once `apply_transfers` has
    succeeded (decomposition/02_logic.md step 5). No earlier step records
    "commit", so the marker is what makes the terminal state observable.

    Postcondition: idempotent — a second `commit` of the same run returns it
    unchanged, replaying the recorded outcome rather than re-applying.
    Postcondition: `escrow` is empty — every card it held has already been
    delivered by `apply_transfers`, and the terminal step has no
    compensation to preserve it for ("Compensating: none (terminal)",
    decomposition/02_logic.md).
    """
    if "commit" in run.completed_steps:
        return run
    return replace(run, completed_steps=run.completed_steps + ("commit",),
                   escrow={})
