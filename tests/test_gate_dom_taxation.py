"""Gate for dom.dalmuti4.taxation.

Verify method: saga: happy path, injected failure, replay.

# oft: test -> req~dom.dalmuti4.taxation~1
"""

from __future__ import annotations

import pytest

from conftest import VARIANTS
from dalmuti4.contracts import Variant
from dalmuti4.engine import taxation as tx
from dalmuti4.engine import variants


def build_run(variant: Variant) -> tuple[tx.ExchangeRun, dict[int, dict[int, int]]]:
    rs = variants.resolve(variant.value)
    hierarchy = (0, 1, 2, 3)
    transfers = tx.resolve_schedule(hierarchy, rs.taxation_schedule)
    run = tx.ExchangeRun(game_id="G1", round_number=2, variant=variant,
                         transfers=transfers, completed_steps=())
    hands = {0: {4: 2, 9: 2}, 1: {5: 2, 9: 2}, 2: {6: 2, 9: 2}, 3: {7: 2, 9: 2}}
    return run, hands


def total(hands: dict[int, dict[int, int]]) -> dict[int, int]:
    out: dict[int, int] = {}
    for hand in hands.values():
        for rank, count in hand.items():
            out[rank] = out.get(rank, 0) + count
    return out


def hand_size(hand: dict[int, int]) -> int:
    return sum(hand.values())


def hands_plus_escrow_total(hands: dict[int, dict[int, int]],
                            escrow: dict[int, dict[int, int]]) -> dict[int, int]:
    """The saga's core invariant, computed directly: the multiset union of
    every hand plus every escrowed card."""
    out = total(hands)
    for cards in escrow.values():
        for rank, count in cards.items():
            out[rank] = out.get(rank, 0) + count
    return out


@pytest.mark.parametrize("variant", VARIANTS)
def test_exchange_is_atomic_and_conserves_cards(variant: object) -> None:
    """A completed exchange transfers exactly the required counts and
    conserves every card."""
    v = Variant(variant)
    run, hands = build_run(v)
    before = total(hands)
    before_sizes = {seat: hand_size(hand) for seat, hand in hands.items()}

    run = tx.collect_required(run, hands)
    run = tx.await_returns(run, {0: {9: 2}, 1: {9: 1}}, stalled_seats=(),
                           hands=hands)
    pre_apply = {seat: dict(hand) for seat, hand in hands.items()}
    after, run = tx.apply_transfers(run, hands)

    assert total(after) == before
    assert sum(len(h) for h in after.values()) > 0
    for _seat, hand in after.items():
        assert all(count > 0 for count in hand.values())

    after_sizes = {seat: hand_size(hand) for seat, hand in after.items()}
    assert after_sizes == before_sizes, \
        "a completed exchange must leave every seat's hand size unchanged"

    # Built from the schedule (`run.transfers`), not from what was actually
    # escrowed - so this checks "the right amount was escrowed and
    # delivered" against the requirement itself, not merely "everything that
    # happened to be escrowed reached the right seat" (which a mutant that
    # under-escrows by one card per transfer would still pass).
    incoming: dict[int, int] = {}
    for t in run.transfers:
        incoming[t.to_seat] = incoming.get(t.to_seat, 0) + t.card_count
    for target, moved in incoming.items():
        delivered = hand_size(after[target]) - hand_size(pre_apply[target])
        assert delivered == moved, \
            (f"seat {target} must receive exactly the {moved} required "
             f"card(s) at its required destination")


def test_failure_at_each_step_compensates_to_the_pre_exchange_state() -> None:
    """Simulating a failure at every reversible checkpoint of the exchange
    pipeline - right after collect, right after returns, and right after
    apply_transfers delivers the escrow - and compensating from each one
    restores all hands exactly: the compensation is a true inverse, not an
    approximation, at any point before commit. (Previously this stopped
    short of the apply_transfers checkpoint despite the docstring's "every
    step" claim; the "a taxation transfer fails midway (failure)" scenario's
    "apply-transfers compensation" clause needs that third checkpoint, not just
    the first two.)"""
    run, hands = build_run(Variant.GREAT_DALMUTI)
    pristine = {seat: dict(hand) for seat, hand in hands.items()}

    after_collect = tx.collect_required(run, hands)
    assert tx.compensate(after_collect, hands) == pristine

    after_returns = tx.await_returns(after_collect, {0: {9: 2}, 1: {9: 1}},
                                     stalled_seats=(), hands=hands)
    assert tx.compensate(after_returns, hands) == pristine

    applied, after_apply = tx.apply_transfers(after_returns, hands)
    assert tx.compensate(after_apply, applied) == pristine


def test_unresponsive_participant_gets_the_digest_default() -> None:
    """Past the stall threshold the default selection is applied and
    announced rather than blocking the round."""
    run, hands = build_run(Variant.GREAT_DALMUTI)
    run = tx.collect_required(run, hands)
    stalled = tx.await_returns(run, chosen={}, stalled_seats=(0, 1),
                               hands=hands)
    assert set(stalled.defaulted_seats) == {0, 1}, \
        "a stalled seat's defaulted return must be recorded for announcement"
    escrowed = sum(sum(cards.values()) for cards in stalled.escrow.values())
    assert escrowed > 0, "a stalled seat must still contribute its returns"
    before = total(hands)
    for cards in stalled.escrow.values():
        for rank, count in cards.items():
            before[rank] = before.get(rank, 0) + count
    after, _ = tx.apply_transfers(stalled, hands)
    assert total(after) == before, "escrowed cards must all be delivered"
    assert all(all(c > 0 for c in h.values()) for h in after.values())


def test_revolution_cancels_taxation_before_any_transfer() -> None:
    """A declared revolution cancels the exchange with no transfer applied."""
    run, hands = build_run(Variant.GREAT_DALMUTI)
    pristine = {seat: dict(hand) for seat, hand in hands.items()}
    cancelled = tx.compensate(run, hands)
    assert cancelled == pristine


def test_scum_surrenders_strongest_card_per_variant_rank_direction() -> None:
    """Correction 1 (CRITICAL): "best" cards are variant data (rank_direction,
    Task 5), never a hardcoded ascending sort. PR-017a/GD-018 both require the
    low-role seat to surrender its best (strongest) card automatically.
    President's strongest rank is 15 (PR-023, low_is_strong=False); Great
    Dalmuti's is 1 (GD-028, low_is_strong=True). A bare ascending sorted()
    would pick President's *weakest* card (rank 3) instead - this test pins
    that it does not.
    """
    hierarchy = (0, 1)
    schedule = ((0, 1),)

    gd_run = tx.ExchangeRun(game_id="GD", round_number=1,
                            variant=Variant.GREAT_DALMUTI,
                            transfers=tx.resolve_schedule(hierarchy, schedule),
                            completed_steps=())
    gd_hands = {0: {6: 1}, 1: {1: 1, 12: 1}}
    gd_after = tx.collect_required(gd_run, gd_hands)
    assert gd_after.escrow[1] == {1: 1}, \
        "Great Dalmuti's Greater Peon must surrender rank 1, not rank 12"

    pr_run = tx.ExchangeRun(game_id="PR", round_number=1,
                            variant=Variant.PRESIDENT,
                            transfers=tx.resolve_schedule(hierarchy, schedule),
                            completed_steps=())
    pr_hands = {0: {6: 1}, 1: {3: 1, 15: 1}}
    pr_after = tx.collect_required(pr_run, pr_hands)
    assert pr_after.escrow[1] == {15: 1}, \
        "President's Scum must surrender rank 15, not rank 3"


def test_commit_makes_the_replay_guard_fire_after_a_real_run() -> None:
    """Correction 3: the replay guard must be reachable by walking the saga
    itself, not only by a hand-constructed fixture. `commit` is the step
    that appends "commit" to `completed_steps` (decomposition/02_logic.md
    step 5) and clears the now-redundant escrow.

    Also a regression test for the `apply_transfers` mutation defect: it
    used to record its step by calling `object.__setattr__` on the frozen
    `run` it was handed, mutating the caller's record in place. `run` is
    frozen precisely so that cannot happen; `apply_transfers` must instead
    return a new, updated run and leave the one it was given untouched."""
    run, hands = build_run(Variant.GREAT_DALMUTI)

    run = tx.collect_required(run, hands)
    run = tx.await_returns(run, {0: {9: 2}, 1: {9: 1}}, stalled_seats=(),
                           hands=hands)
    steps_before_apply = run.completed_steps
    _, applied_run = tx.apply_transfers(run, hands)
    assert run.completed_steps == steps_before_apply, \
        "apply_transfers must not mutate the run it was given"
    assert applied_run.completed_steps == \
        steps_before_apply + ("apply-transfers",), \
        "the returned run must carry the new marker"
    assert "commit" not in applied_run.completed_steps, \
        "apply_transfers alone must not mark the exchange committed"

    run = tx.commit(applied_run)
    assert "commit" in run.completed_steps
    assert run.escrow == {}, "commit clears escrow now that it is redundant"
    assert tx.commit(run) is run, \
        "a second commit is the recorded outcome replayed, applying nothing"


def test_collect_required_raising_leaves_hands_exactly_as_found() -> None:
    """CRITICAL 1 reproduction: seat 2 owes 1 card but holds none, so
    `collect_required` raises partway through the schedule. Before the fix,
    seat 3's already-escrowed cards were destroyed - removed from `hands` in
    place, with no `ExchangeRun` ever returned to record where they went.
    The step must be all-or-nothing: either every seat's cards escrow, or
    none do."""
    hierarchy = (0, 1, 2, 3)
    schedule = ((0, 2), (1, 1))
    run = tx.ExchangeRun(game_id="G1", round_number=1,
                         variant=Variant.GREAT_DALMUTI,
                         transfers=tx.resolve_schedule(hierarchy, schedule),
                         completed_steps=())
    hands = {0: {9: 2}, 1: {9: 1}, 2: {}, 3: {7: 2}}
    pristine = {seat: dict(hand) for seat, hand in hands.items()}
    before = total(hands)

    with pytest.raises(ValueError):
        tx.collect_required(run, hands)

    assert hands == pristine, \
        "a mid-run failure must not destroy any seat's cards - the whole " \
        "step is atomic"
    assert total(hands) == before
    assert run.escrow == {}, \
        "the original run must be untouched too - nothing was recorded"


def test_await_returns_raising_leaves_hands_exactly_as_found() -> None:
    """CRITICAL 1 reproduction: a `chosen` dict naming cards the player does
    not hold (rank 4 removable, rank 9 is not) used to remove rank 4 in
    place and then raise on rank 9, permanently losing seat 0's rank-4
    cards. The whole seat's removal must be all-or-nothing."""
    run, hands = build_run(Variant.GREAT_DALMUTI)
    run = tx.collect_required(run, hands)
    pristine = {seat: dict(hand) for seat, hand in hands.items()}
    before = total(hands)
    escrow_before = {seat: dict(cards) for seat, cards in run.escrow.items()}

    with pytest.raises(ValueError):
        tx.await_returns(run, {0: {4: 2, 9: 5}}, stalled_seats=(),
                         hands=hands)

    assert hands == pristine, \
        "a mid-run failure must not partially remove any of the named ranks"
    assert total(hands) == before
    assert run.escrow == escrow_before, \
        "the run handed to the failing call must be untouched too"


def test_hands_plus_escrow_conserves_cards_through_every_step_and_failure() -> None:
    """The saga's headline invariant, checked directly: `hands + escrow`
    equals the starting total after every successful step, after
    `apply_transfers`, and after a mid-step failure that raises."""
    run, hands = build_run(Variant.GREAT_DALMUTI)
    before = total(hands)
    assert hands_plus_escrow_total(hands, {}) == before

    run = tx.collect_required(run, hands)
    assert hands_plus_escrow_total(hands, run.escrow) == before

    run = tx.await_returns(run, {0: {9: 2}, 1: {9: 1}}, stalled_seats=(),
                           hands=hands)
    assert hands_plus_escrow_total(hands, run.escrow) == before

    applied, _ = tx.apply_transfers(run, hands)
    # apply_transfers delivers escrow into `applied` but does not clear
    # `run.escrow` (that is commit's job) - so from here the correct
    # invariant is `total(applied) == before` directly, not
    # `hands + escrow`, which would double-count the delivered cards.
    assert total(applied) == before

    hierarchy = (0, 1, 2, 3)
    schedule = ((0, 2), (1, 1))
    broken_run = tx.ExchangeRun(game_id="G2", round_number=1,
                                variant=Variant.GREAT_DALMUTI,
                                transfers=tx.resolve_schedule(hierarchy, schedule),
                                completed_steps=())
    broken_hands = {0: {9: 2}, 1: {9: 1}, 2: {}, 3: {7: 2}}
    before_broken = total(broken_hands)
    with pytest.raises(ValueError):
        tx.collect_required(broken_run, broken_hands)
    assert hands_plus_escrow_total(broken_hands, broken_run.escrow) == \
        before_broken


def test_compensate_restores_pristine_hands_after_apply_transfers() -> None:
    """CRITICAL 2 reproduction: `compensate` must be an exact inverse even
    once `apply_transfers` has delivered the escrowed cards to their
    destinations - it must not re-credit cards that are already sitting in
    their destination hand, which used to create six cards from nothing."""
    run, hands = build_run(Variant.GREAT_DALMUTI)
    pristine = {seat: dict(hand) for seat, hand in hands.items()}
    before = total(pristine)

    run = tx.collect_required(run, hands)
    run = tx.await_returns(run, {0: {9: 2}, 1: {9: 1}}, stalled_seats=(),
                           hands=hands)
    applied, run = tx.apply_transfers(run, hands)
    assert total(applied) == before, "apply_transfers alone must conserve"

    restored = tx.compensate(run, applied)
    assert restored == pristine
    assert total(restored) == before, \
        "compensate after apply_transfers must not create or destroy cards"


def test_compensate_detects_a_stale_run_and_refuses_to_duplicate_cards() -> None:
    """Important 3: a caller that discards `apply_transfers`'s returned run
    - exactly the pattern `after, _ = tx.apply_transfers(stalled, hands)`
    used elsewhere in this file - must not be able to hand the stale,
    pre-apply `run` to `compensate` alongside the post-transfer hands and get
    a silently card-duplicating result (16 -> 22 for this fixture). Every
    escrowed card already sitting in its destination must be detected and
    rejected, not blindly re-credited to its source."""
    run, hands = build_run(Variant.GREAT_DALMUTI)
    before = total(hands)

    stalled = tx.collect_required(run, hands)
    stalled = tx.await_returns(stalled, {0: {9: 2}, 1: {9: 1}},
                               stalled_seats=(), hands=hands)
    after, _ = tx.apply_transfers(stalled, hands)
    assert total(after) == before, "apply_transfers alone must conserve"

    with pytest.raises(ValueError):
        tx.compensate(stalled, after)


def test_compensate_after_commit_raises_rather_than_corrupting_totals() -> None:
    """Once `commit` has cleared escrow there is nothing left to reverse;
    `compensate` must say so rather than silently returning a wrong
    (card-duplicating) result."""
    run, hands = build_run(Variant.GREAT_DALMUTI)
    run = tx.collect_required(run, hands)
    run = tx.await_returns(run, {0: {9: 2}, 1: {9: 1}}, stalled_seats=(),
                           hands=hands)
    applied, run = tx.apply_transfers(run, hands)
    run = tx.commit(run)

    with pytest.raises(ValueError):
        tx.compensate(run, applied)


def test_chosen_return_must_sum_to_the_required_count() -> None:
    """Important 4: a chosen return that does not sum to exactly the
    required count is rejected - GD-018/GD-019 fix the count, so
    `chosen={1: {}}` (a seat owing 1 card returning none) must raise, not
    silently complete the exchange with the wrong hand sizes."""
    run, hands = build_run(Variant.GREAT_DALMUTI)
    run = tx.collect_required(run, hands)

    with pytest.raises(ValueError):
        tx.await_returns(run, {0: {9: 2}, 1: {}}, stalled_seats=(),
                         hands=hands)


def test_seat_absent_from_chosen_is_recorded_as_defaulted_even_unstalled() -> None:
    """Important 6: the code defaults - and records as defaulted - any seat
    merely absent from `chosen`, not only a seat named in `stalled_seats`.
    This pins that behavior directly, independent of the stall path."""
    run, hands = build_run(Variant.GREAT_DALMUTI)
    run = tx.collect_required(run, hands)

    updated = tx.await_returns(run, chosen={0: {9: 2}}, stalled_seats=(),
                               hands=hands)
    assert updated.defaulted_seats == (1,), \
        "seat 1 is absent from chosen (not stalled) and must still default"


def test_the_lowest_role_surrenders_its_best_cards() -> None:
    """Taxation takes the giver's BEST cards, not arbitrary ones.

    04_acceptance.md's "taxation exchanges cards between the ends of the
    hierarchy (edge)" scenario names this clause; conservation and atomicity
    (the assertions already here) hold equally for an exchange that moved the
    wrong cards, so the clause needs its own assertion."""
    hierarchy = (0, 1, 2, 3)
    hands = {0: {1: 1, 12: 3}, 1: {2: 1, 11: 2}, 2: {6: 2, 7: 1},
             3: {3: 1, 10: 2, 12: 1}}
    # `collect_required` mutates `hands` in place, so the giver's original
    # holdings must be captured before the call, not read back afterward.
    lowest_seat = hierarchy[-1]
    original_hand = dict(hands[lowest_seat])

    rs = variants.resolve(Variant.GREAT_DALMUTI.value)
    run = tx.ExchangeRun(game_id="G1", round_number=2,
                         variant=Variant.GREAT_DALMUTI,
                         transfers=tx.resolve_schedule(hierarchy,
                                                       rs.taxation_schedule),
                         completed_steps=())
    run = tx.collect_required(run, hands)

    # In great-dalmuti a LOWER rank number is more powerful, so the lowest
    # role's best cards are its numerically smallest ranks. Escrowed cards
    # for a step are recorded in `run.escrow[seat]` (a rank -> count dict),
    # not on `completed_steps`, which holds only the plain step-name markers
    # ("collect-required", "await-returns", ...) used for re-entry guards.
    surrendered = run.escrow.get(lowest_seat, {})
    assert surrendered, (
        "the lowest role surrendered nothing; escrow has no entry for seat "
        f"{lowest_seat}: {run.escrow!r}")
    assert min(surrendered) == min(original_hand), (
        f"seat {lowest_seat} surrendered ranks {sorted(surrendered)}, whose "
        f"best card is rank {min(surrendered)}, but it held rank "
        f"{min(original_hand)} — GD-018 requires the giver's best")


def test_settle_taxation_records_what_each_seat_gave_and_got() -> None:
    """The exchange leaves a record a player can be shown.

    Reported from a live playtest: as Greater Dalmuti the player never saw
    which cards they sent down or which came back. Their hand simply changed
    between rounds with no explanation, which is information they need to play.

    Recorded in committed state rather than derived at render time, because the
    hands it describes are gone by then -- settle_taxation replaces them, so the
    before/after difference is unrecoverable afterwards.
    """
    from random import Random

    from dalmuti4.engine import game as eg

    started = {"variant": "great-dalmuti", "seats": ["u0", "u1", "u2", "u3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": None}
    one = eg.deal_new_game(started, Random(7))
    completed = dict(one, finish_order=[2, 0, 3, 1], current_seat=None)
    dealt = eg.deal_next_round(completed, Random(11))
    settled = eg.settle_taxation(dealt)

    result = settled.get("taxation_result")
    assert result, "the exchange must leave a record"

    hierarchy = [r["seat_index"] for r in sorted(
        settled["roles"], key=lambda r: r["rank_in_hierarchy"])]
    top, bottom = str(hierarchy[0]), str(hierarchy[-1])
    assert top in result and bottom in result

    gave, got = result[top]["gave"], result[top]["got"]
    assert sum(gave.values()) == 2, f"the Greater Dalmuti sends 2: {gave}"
    assert sum(got.values()) == 2, f"and receives 2: {got}"

    # What the top gave is exactly what the bottom got, and vice versa. This is
    # the conservation the whole exchange rests on, stated where a reader of the
    # ANNOUNCEMENT can see it: if these disagree, two players are shown
    # contradictory accounts of the same trade.
    assert result[bottom]["got"] == gave
    assert result[bottom]["gave"] == got

    # A neutral middle seat exchanges nothing and must not appear at all,
    # rather than appearing with two empty maps.
    middles = [str(s) for s in hierarchy[1:-1]]
    for seat in middles:
        assert seat not in result or (result[seat]["gave"] or result[seat]["got"]), (
            f"seat {seat} exchanged nothing and must not be announced")


def test_the_settled_exchange_is_announced_privately_to_each_trader() -> None:
    """Each seat is told what it gave and got -- and only its own.

    PRIVATE per seat: which cards a player holds is hidden information, so a
    public post naming them would publish it to the channel. A seat that
    exchanged nothing gets no view at all.
    """
    from dalmuti4 import pacing, presentation
    from dalmuti4.contracts import Audience, GameRecord, Variant

    state = {"variant": "great-dalmuti", "seats": ["u0", "u1", "u2", "u3"],
             "taxation_result": {
                 "0": {"gave": {"12": 2}, "got": {"1": 1, "2": 1}},
                 "3": {"gave": {"1": 1, "2": 1}, "got": {"12": 2}}}}
    record = GameRecord("G1", 5, Variant.GREAT_DALMUTI, "active", state)

    views = pacing.notify_taxation_settled(record)
    assert len(views) == 2, f"one view per trading seat; got {len(views)}"
    assert {v.audience_id for v in views} == {"u0", "u3"}
    assert all(presentation.audience_of(v) is Audience.PRIVATE for v in views), (
        "an exchange view names cards and is never public")

    bare = GameRecord("G1", 5, Variant.GREAT_DALMUTI, "active",
                      {"variant": "great-dalmuti", "seats": ["u0"]})
    assert pacing.notify_taxation_settled(bare) == (), (
        "no record means nothing announced, not an empty view")


def _paused_taxation_state() -> dict:
    """A round dealt and paused awaiting taxation returns.

    Built by the production dealer rather than by hand so it cannot drift from
    what `advance_to_next_round` really produces.
    """
    from random import Random

    from dalmuti4.engine import game as eg

    started = {"variant": "great-dalmuti", "seats": ["u0", "u1", "u2", "u3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": None,
               "taxation_choice": True, "lesser_roles": True}
    one = eg.deal_new_game(started, Random(7))
    completed = dict(one, finish_order=[2, 0, 3, 1], current_seat=None)
    return eg.advance_to_next_round(completed, Random(11))


def test_a_high_seat_chooses_its_returns_one_card_at_a_time() -> None:
    """`tax` picks one card per press until the owed count is met.

    One card per press rather than a combination picker: the Greater Dalmuti
    owes 2 from a 13-card hand, and offering every legal PAIR is a
    combinatorial explosion of buttons where offering each distinct rank is at
    most twelve. It also reuses the rank-picker interaction players already
    know from the turn prompt.

    When the last owed card arrives the window empties and the exchange settles
    in that same commit, so the round never rests in a half-chosen state.
    """
    from dalmuti4.contracts import GameCommand
    from dalmuti4.engine import game as eg

    state = _paused_taxation_state()
    top = int(next(iter(state["taxation_window"])))
    seats = state["seats"]
    held = sorted(int(r) for r in state["hands"][str(top)])
    first_rank, second_rank = held[0], held[1]

    first = eg.apply_command(state, GameCommand(
        game_id="G1", channel_id="C1", actor_id=seats[top], verb="tax",
        args={"seat": str(top), "rank": str(first_rank)},
        event_id="e1", platform="test"))
    assert first.rejection is None, first.rejection
    assert first.state["taxation_window"][str(top)] == 1, (
        "one card chosen leaves one owed")
    assert eg.taxation_window_is_open(first.state), "still paused"
    # Until the last card lands, no hand has moved.
    assert first.state["hands"] == state["hands"], (
        "a half-made choice must not be a half-applied exchange")

    second = eg.apply_command(first.state, GameCommand(
        game_id="G1", channel_id="C1", actor_id=seats[top], verb="tax",
        args={"seat": str(top), "rank": str(second_rank)},
        event_id="e2", platform="test"))
    assert second.rejection is None, second.rejection
    assert str(top) not in second.state["taxation_window"], (
        "a seat that has met its owed count drops out of the window")

    # The schedule owes returns from the top TWO seats, so the window is still
    # open until the second one answers as well. This is the case a test that
    # assumed a single high seat would miss entirely.
    assert eg.taxation_window_is_open(second.state), (
        "the other high seat still owes its return")
    other = int(next(iter(second.state["taxation_window"])))
    other_rank = sorted(int(r) for r in second.state["hands"][str(other)])[0]
    second = eg.apply_command(second.state, GameCommand(
        game_id="G1", channel_id="C1", actor_id=seats[other], verb="tax",
        args={"seat": str(other), "rank": str(other_rank)},
        event_id="e2b", platform="test"))
    assert second.rejection is None, second.rejection
    assert eg.taxation_window_is_open(second.state) is False, (
        "the last owed card from the last owing seat closes the window")
    assert second.state.get("current_seat") is not None, (
        "the exchange settled and play opened in the same commit")
    assert second.state["taxation_result"], "the settled exchange is recorded"

    # The cards the seat CHOSE are the ones that left it.
    gave = second.state["taxation_result"][str(top)]["gave"]
    assert sorted(int(r) for r in gave) == sorted({first_rank, second_rank}), (
        f"the seat must send the cards it picked, not the digest default; "
        f"picked {first_rank},{second_rank} but gave {gave}")


def test_a_seat_cannot_tax_a_card_it_does_not_hold_or_that_it_does_not_owe() -> None:
    """The two refusals that keep the exchange conserved.

    A seat giving a card it does not hold would create cards; a seat that owes
    nothing giving any would destroy them.
    """
    from dalmuti4.contracts import GameCommand
    from dalmuti4.engine import game as eg

    state = _paused_taxation_state()
    top = int(next(iter(state["taxation_window"])))
    seats = state["seats"]
    owing_none = next(i for i in range(len(seats))
                      if str(i) not in state["taxation_window"])
    held = {int(r) for r in state["hands"][str(top)]}
    absent = next(r for r in range(1, 14) if r not in held)

    missing = eg.apply_command(state, GameCommand(
        game_id="G1", channel_id="C1", actor_id=seats[top], verb="tax",
        args={"seat": str(top), "rank": str(absent)},
        event_id="e3", platform="test"))
    assert missing.rejection is not None, (
        "a seat cannot send down a card it does not hold")

    uninvited = eg.apply_command(state, GameCommand(
        game_id="G1", channel_id="C1", actor_id=seats[owing_none],
        verb="tax", args={"seat": str(owing_none), "rank": "5"},
        event_id="e4", platform="test"))
    assert uninvited.rejection is not None, (
        "a seat that owes no return cannot send one")

    closed = eg.apply_command(dict(state, taxation_window={}), GameCommand(
        game_id="G1", channel_id="C1", actor_id=seats[top], verb="tax",
        args={"seat": str(top), "rank": "5"},
        event_id="e5", platform="test"))
    assert closed.rejection is not None, (
        "no window open means there is nothing to answer")


def test_the_whole_taxation_choice_loop_closes_through_route() -> None:
    """Create with the opt-in, pause, prompt, pick, settle -- end to end.

    Every layer of this feature can be green while the loop stays broken: the
    flag can parse and persist, the window can open, the verb can work, and the
    prompt can still never be emitted -- leaving a table paused with nothing to
    click and no way to finish the round. This drives the real router and
    asserts the prompt actually reaches the seats that owe a return.
    """
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameCommand, GameRecord, Surface, Variant

    # A round paused for the choice, as advance_to_next_round really produces.
    paused = _paused_taxation_state()
    owing = sorted(int(s) for s in paused["taxation_window"])
    assert owing, "premise: seats owe a return"

    from dalmuti4.contracts import AppConfig

    def _cfg() -> AppConfig:
        """A minimal AppConfig so a fake repo can answer route()'s config read;
        this lane touches no database."""
        return AppConfig(
            database_url="postgresql://unused/none", port=8123,
            enabled_platforms=("mattermost",), reminder_interval_hours=24,
            stall_threshold_hours=48, lobby_expiry_days=7,
            scheduler_tick_seconds=300)

    class _Repo:
        def __init__(self) -> None:
            self.config = _cfg()
            self.record = GameRecord("G1", 4, Variant.GREAT_DALMUTI,
                                     "active", paused)
            self.deadlines: list = []

        def find_event_receipt(self, platform, event_id): return None
        def load_by_channel(self, channel_id): return self.record
        def write_audit(self, event):
            # sink: this gate asserts on committed state, not the audit trail
            pass
        def clear_deadline(self, game_id):
            # sink: deadline bookkeeping is not what this gate exercises
            pass
        def delete_board_message(self, game_id):
            # sink: board-store hygiene has its own gate
            pass
        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            self.deadlines.append(deadline)
            self.record = GameRecord("G1", expected_version + 1,
                                     record.variant, record.status,
                                     record.state)
            return self.record

    repo = _Repo()
    seat = owing[0]
    hand = {int(r): int(n) for r, n in paused["hands"][str(seat)].items()}
    rank = max(hand)

    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        dispatch = c.route(GameCommand(
            game_id="", channel_id="C1", actor_id=paused["seats"][seat],
            verb="tax", args={"seat": str(seat), "rank": str(rank)},
            event_id="E-tax", platform="mattermost"))
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is None, dispatch.denial

    # A pick re-prompts the seat whose count CHANGED, and only that seat.
    # Every other chooser's picker is still live and still correct, so
    # re-issuing to them replaced a message they were part-way through reading
    # with an identical one, once per pick, in every DM.
    #
    # The anti-hang guarantee this assertion used to carry lives where it
    # belongs: the commit that OPENS the window prompts every owing seat
    # (tests/test_typed_taxation.py::
    # test_the_window_opening_still_prompts_every_owing_seat), and the
    # scheduler's window reminder re-issues to all of them.
    acting = paused["seats"][seat]
    prompted = {v.audience_id for v in dispatch.views
                if v.surface is Surface.TURN_PROMPT}
    still_owing = {paused["seats"][int(s)]
                   for s in repo.record.state.get("taxation_window", {})}
    expected = {acting} if acting in still_owing else set()
    assert prompted == expected, (
        f"only the seat that just picked is re-prompted; acting {acting!r}, "
        f"still owing {still_owing}, prompted {prompted}")

    # And a deadline is written, or nothing would ever rescue an unanswered
    # window -- the paused round has no current_seat to hang one off.
    assert any(d is not None for d in repo.deadlines), (
        "a paused exchange must carry a deadline or it can never be defaulted")


def test_a_tax_button_carries_only_a_rank_and_still_works() -> None:
    """The command shape the ADAPTER actually produces, which had no test.

    A taxation button carries `{"rank": "12"}` and nothing else -- the adapter
    cannot know a seat, because seats are game state. Every other test in this
    file supplies `seat` explicitly, so every one of them passed while the real
    button path died with "malformed tax arguments" in production.

    That is the same defect shape as the auto-pass one: a command constructed
    in a test is not the command a player sends, and the difference is exactly
    where the bug lives. Driven through `commands.route` because that is where
    the seat is derived -- calling the engine directly would still need a seat
    and would still not exercise this.
    """
    from dalmuti4 import commands as c
    from dalmuti4.contracts import AppConfig, GameCommand, GameRecord, Variant

    state = _paused_taxation_state()
    seat = int(next(iter(state["taxation_window"])))
    rank = max(int(r) for r in state["hands"][str(seat)])

    class _Repo:
        def __init__(self) -> None:
            self.config = AppConfig(
                database_url="postgresql://unused/none", port=8123,
                enabled_platforms=("mattermost",), reminder_interval_hours=24,
                stall_threshold_hours=48, lobby_expiry_days=7,
                scheduler_tick_seconds=300)
            self.record = GameRecord("G1", 4, Variant.GREAT_DALMUTI,
                                     "active", state)

        def find_event_receipt(self, platform, event_id): return None
        def load_by_channel(self, channel_id): return self.record
        def write_audit(self, event):
            # sink: this gate asserts on committed state, not the audit trail
            pass
        def clear_deadline(self, game_id):
            # sink: deadline bookkeeping is not what this gate exercises
            pass
        def delete_board_message(self, game_id):
            # sink: board-store hygiene has its own gate
            pass
        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            self.record = GameRecord("G1", expected_version + 1,
                                     record.variant, record.status,
                                     record.state)
            return self.record

    repo = _Repo()
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        dispatch = c.route(GameCommand(
            game_id="", channel_id="C1", actor_id=state["seats"][seat],
            verb="tax", args={"rank": str(rank)},   # NO seat -- as the button sends
            event_id="E-btn-tax", platform="mattermost"))
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is None, dispatch.denial
    owed_after = repo.record.state.get("taxation_window", {}).get(str(seat))
    assert owed_after is not None and int(owed_after) >= 0, (
        "the pick must have been applied to the acting seat")
    picked = repo.record.state.get("taxation_chosen", {}).get(str(seat), {})
    assert picked.get(str(rank)) == 1, (
        f"the chosen card must be recorded against the seat derived from the "
        f"actor; got {picked!r}")


def test_the_taxation_prompt_never_offers_a_card_already_chosen() -> None:
    """A re-issued prompt must not offer cards the seat has already committed.

    Taxation picks accumulate in `taxation_chosen` and deliberately do NOT
    leave the hand until the exchange settles -- that is what keeps a half-made
    choice from being a half-applied exchange. But it means a prompt rendered
    from the raw hand still offers a card the player has already sent, and
    pressing it is refused with "you do not hold another rank N to send down".

    Observed in production: the Greater Dalmuti spent its only Jester, was
    re-prompted with the Jester still on offer, pressed it, and was refused.
    Offering a control that cannot succeed is the same defect class as the
    off-turn prompt with live play buttons.
    """
    from dalmuti4 import http_api, presentation
    from dalmuti4.contracts import GameRecord, Surface, Variant

    state = dict(_paused_taxation_state())
    seat = int(next(iter(state["taxation_window"])))
    hand = {int(r): int(n) for r, n in state["hands"][str(seat)].items()}
    spent = max(hand)                       # a rank the seat holds exactly once
    assert hand[spent] == 1, "fixture wants a singleton rank"

    state["taxation_chosen"] = {str(seat): {str(spent): 1}}
    record = GameRecord("G1", 5, Variant.GREAT_DALMUTI, "active", state)

    from dalmuti4.contracts import GameView
    view = GameView(game_id="G1", game_version=5,
                    audience_id=state["seats"][seat],
                    surface=Surface.TURN_PROMPT)
    intent = http_api.render_view(view, "C1", record)

    offered = {int(presentation.action_parts(a)[1]) for a in intent.actions}
    assert spent not in offered, (
        f"rank {spent} is already committed and cannot be sent again, so the "
        f"prompt must not offer it; offered {sorted(offered)}")
    assert offered, "the prompt must still offer the cards that ARE available"


def test_settling_pick_delivers_the_exchange_notices_immediately() -> None:
    """The commit that SETTLES a chosen exchange must carry the traders'
    settle notices. They were emitted only at `round_over`, where the next
    deal has already cleared `taxation_result` -- so a mid-game chosen
    exchange was never announced at all (confirmed on the live server:
    a 4-round taxation-choice game delivered zero notices for its middle
    windows). The engine marks the settling commit with its own
    announcement string; route() must read it back the way it reads the
    auto-pass marker."""
    from dalmuti4 import commands as c
    from dalmuti4.contracts import (AppConfig, GameCommand, GameRecord,
                                     Surface, Variant)
    from dalmuti4.engine import game as eg
    from dalmuti4.engine import round as round_module

    # Mirror _paused_taxation_state(), then shrink the window to exactly one
    # seat owing exactly one card -- the LAST pick of the exchange, the one
    # whose commit both empties the window and settles it. The other owing
    # seat is left out of the window entirely, so it takes the digest's
    # default (worst-card) return when the exchange settles -- a legal path
    # `settle_taxation` already runs headless for any seat absent from
    # `taxation_chosen`.
    state = dict(_paused_taxation_state())
    window = {int(s): int(n) for s, n in state["taxation_window"].items()}
    seat = min(window, key=lambda s: window[s])
    assert window[seat] == 1, "fixture wants a seat owing exactly one more card"
    state["taxation_window"] = {str(seat): 1}
    rank = max(int(r) for r in state["hands"][str(seat)])

    class _Repo:
        def __init__(self) -> None:
            self.config = AppConfig(
                database_url="postgresql://unused/none", port=8123,
                enabled_platforms=("mattermost",), reminder_interval_hours=24,
                stall_threshold_hours=48, lobby_expiry_days=7,
                scheduler_tick_seconds=300)
            self.record = GameRecord("G1", 4, Variant.GREAT_DALMUTI,
                                     "active", state)

        def find_event_receipt(self, platform, event_id): return None
        def load_by_channel(self, channel_id): return self.record
        def write_audit(self, event):
            # sink: this gate asserts on views, not the audit trail
            pass
        def clear_deadline(self, game_id):
            # sink: deadline bookkeeping is not what this gate exercises
            pass
        def delete_board_message(self, game_id):
            # sink: board-store hygiene has its own gate
            pass
        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            self.record = GameRecord("G1", expected_version + 1,
                                     record.variant, record.status,
                                     record.state)
            return self.record

    repo = _Repo()
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        dispatch = c.route(GameCommand(
            game_id="", channel_id="C1", actor_id=state["seats"][seat],
            verb="tax", args={"seat": str(seat), "rank": str(rank)},
            event_id="E-settle-tax", platform="mattermost"))
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is None, dispatch.denial

    committed = repo.record
    assert committed.state.get(eg.ROUND_LIFECYCLE_KEY) != (
        round_module.RoundState.COMPLETE.value), (
        "this is the mid-round settle commit, not a round boundary")

    trading_seats = {
        state["seats"][int(s)] for s, moved in
        (committed.state.get("taxation_result") or {}).items()
        if moved.get("gave") and moved.get("got")}
    assert trading_seats, "premise: the exchange moved cards both ways"

    hand_views = {v.audience_id for v in dispatch.views
                 if v.surface is Surface.HAND}
    assert trading_seats <= hand_views, (
        f"every seat the settled exchange moved cards for must see its "
        f"settle notice on THIS commit; trading {trading_seats}, notified "
        f"{hand_views}")


def _revolution_paused_state(taxation_choice: bool = False) -> dict:
    """A round dealt and paused at GD-025a's DECLARATION window.

    The sibling of `_paused_taxation_state` above for the other pause, and
    built by the production dealer for the same reason: a hand-built window is
    exactly how a wiring gap stays invisible. Seed 3 is pinned by inspection --
    it deals both Jesters to seat 2 for this exact round setup, the same seed
    and premise tests/test_gate_dom_round_lifecycle.py already relies on.

    `taxation_choice` is carried through `deal_new_game` and `deal_next_round`
    untouched by either deal, so both variants of the fixture pause on the same
    deal and differ only in what the DECLINE then owes.
    """
    from random import Random

    from dalmuti4.engine import game as eg

    started = {"variant": "great-dalmuti", "seats": ["u0", "u1", "u2", "u3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": None,
               "taxation_choice": taxation_choice}
    one = eg.deal_new_game(started, Random(7))
    completed = dict(one, finish_order=[2, 0, 3, 1], current_seat=None)
    dealt = eg.deal_next_round(completed, Random(3))
    assert eg.revolution_window_is_open(dealt), (
        "seed 3 must open the declaration window both tests below depend on")
    return dealt


def test_declining_a_revolution_announces_the_settled_exchange() -> None:
    """I1. A decline runs the mandatory exchange (GD-017) -- and must SAY so.

    The announcement marker is the only channel that survives the engine's
    state -> dict round trip, and `commands.route` reads it back to deliver
    each trader's settle notice. Returning the settled state silently meant a
    declined deal moved cards between four hands and told nobody -- exactly the
    defect the CHOSEN exchange had (see
    test_settling_pick_delivers_the_exchange_notices_immediately), on the one
    path that was never wired to the same marker.
    """
    from dalmuti4 import commands as c
    from dalmuti4.contracts import (AppConfig, GameCommand, GameRecord,
                                     Surface, Variant)
    from dalmuti4.engine import game as eg

    state = _revolution_paused_state()
    holder = int(eg.revolution_window(state)["seat"])

    declined = eg.apply_command(state, GameCommand(
        game_id="G1", channel_id="C1", actor_id=state["seats"][holder],
        verb="decline_revolution", args={}, event_id="e-decline",
        platform="test"))
    assert declined.rejection is None, declined.rejection
    assert declined.state.get("taxation_result"), (
        "GD-017: declining hands the deal to the mandatory exchange")
    assert eg.revolution_window(declined.state).get("window") == "declined", (
        "declining must be recorded EXPLICITLY, not inferred from absence")
    assert any("exchange is settled" in a for a in declined.announcements), (
        f"the settling commit must carry the marker route() reads back; "
        f"got {declined.announcements!r}")

    class _Repo:
        def __init__(self) -> None:
            self.config = AppConfig(
                database_url="postgresql://unused/none", port=8123,
                enabled_platforms=("mattermost",), reminder_interval_hours=24,
                stall_threshold_hours=48, lobby_expiry_days=7,
                scheduler_tick_seconds=300)
            self.record = GameRecord("G1", 4, Variant.GREAT_DALMUTI,
                                     "active", state)

        def find_event_receipt(self, platform, event_id): return None
        def load_by_channel(self, channel_id): return self.record
        def write_audit(self, event):
            # sink: this gate asserts on views, not the audit trail
            pass
        def clear_deadline(self, game_id):
            # sink: deadline bookkeeping is not what this gate exercises
            pass
        def delete_board_message(self, game_id):
            # sink: board-store hygiene has its own gate
            pass
        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            self.record = GameRecord("G1", expected_version + 1,
                                     record.variant, record.status,
                                     record.state)
            return self.record

    repo = _Repo()
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        dispatch = c.route(GameCommand(
            game_id="", channel_id="C1", actor_id=state["seats"][holder],
            verb="decline_revolution", args={}, event_id="E-decline",
            platform="mattermost"))
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is None, dispatch.denial
    trading_seats = {
        state["seats"][int(s)] for s, moved in
        (repo.record.state.get("taxation_result") or {}).items()
        if moved.get("gave") and moved.get("got")}
    assert trading_seats, "premise: the declined deal's exchange moved cards"

    hand_views = {v.audience_id for v in dispatch.views
                  if v.surface is Surface.HAND}
    assert trading_seats <= hand_views, (
        f"every seat the declined deal's exchange moved cards for must see "
        f"its settle notice on THIS commit; trading {trading_seats}, notified "
        f"{hand_views}")


def test_declining_in_a_taxation_choice_game_opens_the_choice_window() -> None:
    """I2/I3. A decline in a choice game owes the high roles their choice.

    `advance_to_next_round` opens the choice window only on the path where no
    declaration window paused the deal -- it returns EARLY on an open one. So
    the choice window for a paused deal has exactly one place left to open: the
    decline. Settling headlessly there would apply the digest's default to the
    high roles behind their backs, which is GD-018's free choice silently
    skipped -- "the difference between a rule and a simplification".

    Nothing settles on this commit: the picks settle and announce later,
    through the ordinary `tax` path, so a declined deal holds no half-applied
    exchange either.
    """
    from dalmuti4.contracts import GameCommand
    from dalmuti4.engine import game as eg
    from dalmuti4.engine import round as round_module

    state = _revolution_paused_state(taxation_choice=True)
    holder = int(eg.revolution_window(state)["seat"])
    owed = eg._taxation_returns_owed(state)
    assert owed, "premise: this variant's schedule owes returns"

    declined = eg.apply_command(state, GameCommand(
        game_id="G1", channel_id="C1", actor_id=state["seats"][holder],
        verb="decline_revolution", args={}, event_id="e-decline-choice",
        platform="test"))
    assert declined.rejection is None, declined.rejection
    assert declined.state.get(eg.TAXATION_WINDOW_KEY) == owed, (
        f"the high roles must be asked which cards to send down; window is "
        f"{declined.state.get(eg.TAXATION_WINDOW_KEY)!r}, owed {owed!r}")
    assert not declined.state.get("taxation_result"), (
        "nothing may settle before the choice is made")
    assert declined.state.get("current_seat") is None, "the round is still paused"
    assert declined.announcements == (), (
        "nothing settled, so nothing is announced settled")
    assert declined.state[eg.ROUND_LIFECYCLE_KEY] == (
        round_module.RoundState.TAXATION.value), (
        "a round paused for the choice is in TAXATION, the same stamp "
        "advance_to_next_round's choice pause carries")

    # I3: declining stays final even when the deal has not settled yet. Without
    # the explicit stamp the window would still read "open" here and the holder
    # could declare after being shown the choice prompt.
    assert eg.revolution_window(declined.state).get("window") == "declined", (
        "GD-025a: declining is final for the deal, settled or not")
    again = eg.apply_command(declined.state, GameCommand(
        game_id="G1", channel_id="C1", actor_id=state["seats"][holder],
        verb="declare_revolution", args={}, event_id="e-again",
        platform="test"))
    assert again.rejection is not None, "GD-025a: declining is FINAL"

    # The picks then settle through the ordinary path, announcement and all.
    settling = declined.state
    for seat_key, count in sorted(owed.items()):
        for pick in range(int(count)):
            hand = {int(r): int(n) for r, n
                    in settling["hands"][seat_key].items()}
            picked = {int(r): int(n) for r, n in
                      (settling.get(eg.TAXATION_CHOSEN_KEY) or {})
                      .get(seat_key, {}).items()}
            rank = max(r for r in hand if hand[r] - picked.get(r, 0) > 0)
            result = eg.apply_command(settling, GameCommand(
                game_id="G1", channel_id="C1",
                actor_id=state["seats"][int(seat_key)], verb="tax",
                args={"seat": seat_key, "rank": str(rank)},
                event_id=f"e-tax-{seat_key}-{pick}", platform="test"))
            assert result.rejection is None, result.rejection
            settling = result.state
    assert settling.get("taxation_result"), "the chosen exchange settles"
    assert any("exchange is settled" in a for a in result.announcements), (
        "and the existing path announces it")
    assert eg.revolution_window(settling).get("window") == "declined", (
        "settling a declined deal leaves the window declined, not reopened")
