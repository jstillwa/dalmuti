"""Gate for dom.dalmuti4.round-lifecycle.

Verify method: transition table.

# oft: test -> req~dom.dalmuti4.round-lifecycle~1
"""

from __future__ import annotations

from random import Random

from dalmuti4.contracts import GameCommand, Variant
from dalmuti4.engine import round as rnd
from dalmuti4.engine.deck import build_deck


def fresh(hierarchy: tuple[str, ...] = ()) -> rnd.RoundStatus:
    return rnd.RoundStatus(state=rnd.RoundState.DEALING, round_number=0,
                           variant=Variant.GREAT_DALMUTI,
                           hierarchy=hierarchy, finish_order=())


def test_round_transitions() -> None:
    """Every state/event/guard row transitions as tabled, including the
    absorbing terminal states.
    """
    with_hierarchy = rnd.begin_round(fresh(("Greater Dalmuti",)), 4, Random(1))
    assert with_hierarchy.state is rnd.RoundState.TAXATION
    assert with_hierarchy.round_number == 1

    playing = rnd.taxation_done(with_hierarchy)
    assert playing.state is rnd.RoundState.PLAYING

    done = rnd.round_over(playing, (2, 0, 3, 1))
    assert done.state is rnd.RoundState.COMPLETE
    assert done.finish_order == (2, 0, 3, 1)

    # COMPLETE is absorbing for round_over: a duplicate completion is
    # ignored, not re-recorded.
    assert rnd.round_over(done, (0, 1, 2, 3)).finish_order == (2, 0, 3, 1)

    # abandon_round's `reason` argument is accepted but discarded: RoundStatus
    # carries no field to hold it (Task 16 review, carried forward, plan-
    # mandated). This test pins only the state transition it does guarantee,
    # not a record of the reason it does not.
    abandoned = rnd.abandon_round(playing, "too few players")
    assert abandoned.state is rnd.RoundState.ABANDONED
    # ABANDONED is absorbing for begin_round too: an abandoned round is never
    # silently resumed.
    assert rnd.begin_round(abandoned, 4, Random(1)).state is rnd.RoundState.ABANDONED


def test_first_round_skips_taxation() -> None:
    """GD-015 says the first deal is "not special" and taxation still runs,
    specifically *because* the digest's pre-game seating draw already
    established a full hierarchy before any card is dealt. This engine does
    not implement that draw (decisions.md D-013), so its first round starts
    from an empty hierarchy instead - the documented deviation from GD-015
    this test pins: with no prior hierarchy, `begin_round` skips straight to
    PLAYING (never TAXATION) in join order."""
    first = rnd.begin_round(fresh(), 4, Random(1))
    assert first.state is rnd.RoundState.PLAYING
    assert first.round_number == 1


def test_round_below_minimum_players_is_abandoned_not_continued() -> None:
    """Falling below the variant minimum terminates the round explicitly."""
    playing = rnd.taxation_done(rnd.begin_round(fresh(("x",)), 4, Random(2)))
    abandoned = rnd.abandon_round(playing, "seats fell below the minimum")
    assert abandoned.state is rnd.RoundState.ABANDONED
    assert rnd.taxation_done(abandoned).state is rnd.RoundState.ABANDONED


def test_round_number_increments_once_per_round_across_a_full_cycle() -> None:
    """`round_number` advances by exactly one per round across a realistic
    dealing -> taxation -> playing -> complete -> next-round sequence.

    Known discrepancy (carried forward from Task 16, plan-mandated, not this
    gate's to fix): decomposition/02_logic.md's transition table lists row 52
    as `complete --begin_round--> dealing`, a transition *distinct* from rows
    44-45's `dealing --begin_round--> taxation/playing`. Read literally that
    is a two-step shape -- a completed round first returns to DEALING, and a
    later, separate begin_round call is what actually advances it to
    TAXATION/PLAYING. The shipped `begin_round`
    (src/dalmuti4/engine/round.py) does not implement two steps: it treats
    DEALING and COMPLETE as equivalent entry points and goes straight to
    TAXATION/PLAYING from either one in a single call, incrementing
    round_number once per call either way. Under row 52's two-step reading,
    a caller driving the table literally would invoke begin_round twice per
    round (once to leave COMPLETE, once to leave DEALING) and the shipped
    body would then increment round_number twice per round -- the two
    designs are not reconcilable by a caller. This test pins the *shipped*
    one-hop behavior deliberately: round_number must increment exactly once
    per begin_round-to-round_over cycle, and a body that double-increments
    (e.g. by treating COMPLETE and DEALING as two separate hops) must fail
    it.
    """
    status = fresh(("Greater Dalmuti",))
    round_numbers = [status.round_number]
    for _ in range(3):
        status = rnd.begin_round(status, 4, Random(3))
        assert status.state is rnd.RoundState.TAXATION
        status = rnd.taxation_done(status)
        assert status.state is rnd.RoundState.PLAYING
        status = rnd.round_over(status, (0, 1, 2, 3))
        assert status.state is rnd.RoundState.COMPLETE
        round_numbers.append(status.round_number)
    assert round_numbers == [0, 1, 2, 3]


def test_deal_partitions_deck_and_balances_hands() -> None:
    """The multiset union of dealt hands equals the deck exactly, and hand
    sizes differ by at most one.

    This is `deal`'s real, checkable contract: every card dealt, no card
    created or destroyed, hands as even as possible. `deal` cannot check
    digest conformance -- `deck_size` takes no `variant` argument, so a deck
    like {4: 80} passes its only checks (non-negative counts, non-empty
    total) without complaint -- so this test does not assert a conformance
    check that does not exist; it only pins card conservation and balance.
    """
    deck = build_deck(Variant.GREAT_DALMUTI)
    for seat_count in range(4, 9):
        hands = rnd.deal(deck, seat_count, Random(7))
        assert len(hands) == seat_count
        union: dict[int, int] = {}
        for hand in hands:
            for rank, count in hand.items():
                union[rank] = union.get(rank, 0) + count
        assert union == deck
        sizes = [sum(h.values()) for h in hands]
        assert max(sizes) - min(sizes) <= 1


def test_deal_is_deterministic_given_a_seeded_random() -> None:
    """The same deck, seat count, and seed produce identical hands: `deal`
    draws only from the injected `Random`, not from ambient/module-level
    randomness."""
    deck = build_deck(Variant.GREAT_DALMUTI)
    first = rnd.deal(deck, 4, Random(99))
    second = rnd.deal(deck, 4, Random(99))
    assert first == second


def test_deal_new_game_derives_round_one_phase_from_begin_round() -> None:
    """Round one's taxation skip is `round.begin_round`'s answer, not a
    hardcoded empty roles list (req~dom.dalmuti4.round-lifecycle~1,
    decisions.md D-013)."""
    from random import Random
    from dalmuti4.engine import game, round as round_module

    started = {"variant": "great-dalmuti", "seats": ["u0", "u1", "u2", "u3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": None}
    state = game.deal_new_game(started, Random(7))
    assert state[game.ROUND_LIFECYCLE_KEY] == round_module.RoundState.PLAYING.value
    assert state["roles"] == []
    assert state["current_seat"] in range(4)


def test_settle_taxation_opens_play_through_taxation_done() -> None:
    """`settle_taxation` asks `round.taxation_done` to open play rather than
    writing `current_seat` on its own authority."""
    from random import Random
    from dalmuti4.engine import game, round as round_module

    started = {"variant": "great-dalmuti", "seats": ["u0", "u1", "u2", "u3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": None}
    one = game.deal_new_game(started, Random(7))
    completed = dict(one, finish_order=[2, 0, 3, 1], current_seat=None)
    dealt = game.deal_next_round(completed, Random(11))
    assert dealt[game.ROUND_LIFECYCLE_KEY] == round_module.RoundState.TAXATION.value
    assert dealt["current_seat"] is None, "the round pauses at GD-025a's seam"

    settled = game.settle_taxation(dealt)
    assert settled[game.ROUND_LIFECYCLE_KEY] == round_module.RoundState.PLAYING.value
    assert settled["current_seat"] is not None


def test_revolution_declared_or_declined_both_land_on_playing() -> None:
    """GD-023: a revolution CANCELS taxation and opens play, exactly like a
    decline settles it — so `ROUND_LIFECYCLE_KEY` must read "playing" after
    EITHER answer to the declaration window, never left stranded at
    "taxation". `_apply_revolution_command`'s declare branch and
    `settle_taxation`'s decline branch are two different writers of the same
    key; this pins them together so one drifting from the other fails loudly.
    """
    from random import Random
    from dalmuti4.engine import game, round as round_module

    started = {"variant": "great-dalmuti", "seats": ["u0", "u1", "u2", "u3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": None}
    one = game.deal_new_game(started, Random(7))
    completed = dict(one, finish_order=[2, 0, 3, 1], current_seat=None)
    # Seed 3 is pinned by inspection: it deals both Jesters to seat 2 for this
    # exact round setup, opening GD-025a's declaration window naming that seat.
    dealt = game.deal_next_round(completed, Random(3))
    assert game.revolution_window_is_open(dealt), (
        "seed 3 must open the window this test depends on")
    assert game.revolution_window(dealt)["seat"] == "2"
    # `dealing`, not `taxation`: 02_logic.md gives a qualifying deal as the
    # self-transition `dealing -> dealing`, because GD-025a puts the choice
    # after the deal and BEFORE taxation begins. All five
    # declare/decline_revolution rows key on `dealing`, so the earlier
    # `taxation` stamp matched no row for the only two verbs that can leave
    # this state.
    assert dealt[game.ROUND_LIFECYCLE_KEY] == round_module.RoundState.DEALING.value

    declared = game.apply_command(dealt, GameCommand(
        game_id="G1", channel_id="C1", actor_id="u2",
        verb="declare_revolution", args={}, event_id="e1", platform="test"))
    assert declared.rejection is None
    assert (declared.state[game.ROUND_LIFECYCLE_KEY]
            == round_module.RoundState.PLAYING.value), (
        "a declared revolution cancels taxation and opens play (GD-023); the "
        "lifecycle key must say so, not linger at the pre-declaration phase")

    declined = game.apply_command(dealt, GameCommand(
        game_id="G1", channel_id="C1", actor_id="u2",
        verb="decline_revolution", args={}, event_id="e2", platform="test"))
    assert declined.rejection is None
    assert (declined.state[game.ROUND_LIFECYCLE_KEY]
            == round_module.RoundState.PLAYING.value), (
        "declining hands the deal to settle_taxation, which must open play "
        "the same as any other mandatory exchange (GD-017)")


def test_every_named_transition_has_a_production_call_site() -> None:
    """`begin_round`, `taxation_done` and `round_over` are reachable from
    production code, not only from this gate.

    Finding 1 of the 2026-07-31 10-check run: `grep -rn` over `src/` for these
    three names returned an unrelated bool field, a local parsed from
    announcement text, and a docstring — zero callers. The requirement
    (req~dom.dalmuti4.round-lifecycle~1, must) named this file's gate as its
    acceptance test, so the gate certified a module the product could not
    reach."""
    import pathlib

    src = pathlib.Path(__file__).resolve().parents[1] / "src" / "dalmuti4"
    game_src = (src / "engine" / "game.py").read_text(encoding="utf-8")
    missing = [name for name in ("begin_round", "taxation_done", "round_over")
               if f"round_module.{name}(" not in game_src]
    assert missing == [], (
        "engine/game.py calls none of: " + ", ".join(missing)
        + " — the round machine is a parallel spine production never enters")


def test_a_dealt_round_pauses_for_the_high_roles_taxation_choice() -> None:
    """The round stops after dealing, awaiting the choices GD-018 grants.

    GD-018 is explicit that the asymmetry is deliberate: the Peon must give
    their BEST cards, the Dalmuti gives ANY. The Peon's surrender is forced and
    stays automatic; the high roles' return is a free choice and must be asked
    for rather than defaulted.

    The pause reuses GD-025a's shape exactly -- advance_to_next_round already
    deals, checks the revolution window, and returns WITHOUT settling when a
    choice is owed. This is the second such window, not a new mechanism.
    """
    from random import Random

    from dalmuti4.engine import game as eg

    # OPT-IN. The pause is off by default: GD-018 grants the choice, so
    # default-on is the higher-fidelity reading, but a pausing state machine
    # that hangs a round when it goes wrong is not a risk worth taking for
    # every game at once. A table asks for it; the default is proven later.
    started = {"variant": "great-dalmuti", "seats": ["u0", "u1", "u2", "u3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": None,
               "taxation_choice": True, "lesser_roles": True}
    one = eg.deal_new_game(started, Random(7))
    completed = dict(one, finish_order=[2, 0, 3, 1], current_seat=None)

    advanced = eg.advance_to_next_round(completed, Random(11))

    assert eg.taxation_window_is_open(advanced), (
        "a dealt round owing returns must pause for them")
    assert advanced.get("current_seat") is None, (
        "nobody holds the turn while the exchange is unresolved")

    hierarchy = [r["seat_index"] for r in sorted(
        advanced["roles"], key=lambda r: r["rank_in_hierarchy"])]
    assert advanced["taxation_window"] == {str(hierarchy[0]): 2,
                                           str(hierarchy[1]): 1}, (
        f"the top two seats owe 2 and 1 per the taxation schedule; got "
        f"{advanced['taxation_window']}")

    # Round one has no hierarchy and therefore no exchange at all.
    assert eg.taxation_window_is_open(one) is False

    # And a table that did NOT opt in still gets a fully playable round, which
    # is what keeps this change off every existing game.
    plain = dict(completed, taxation_choice=False)
    settled = eg.advance_to_next_round(plain, Random(11))
    assert eg.taxation_window_is_open(settled) is False
    assert settled.get("current_seat") is not None, (
        "without the opt-in the round settles automatically, as it always has")

    # And the paused round is NOT yet taxed: the exchange must not half-apply
    # while the choice is outstanding, or a player could be shown cards that a
    # later default would take back.
    assert "taxation_result" not in advanced, (
        "nothing is escrowed or announced while the window is open")
