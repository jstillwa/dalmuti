"""Revolution: reachability through the command stack.

Revolution IS surfaced through the command stack, and this suite pins the
reachability half of that:

  * `commands.resolve_handler` serves both halves of GD-023's choice, and the
    engine facade dispatches them rather than refusing them as unsupported
    verbs. This file used to assert the exact opposite — that no revolution verb
    was routable and the facade refused one — because for a long time both were
    true: the primitives below were correct while nothing in `src/` called
    either of them, so no dealt-hand trigger (Great Dalmuti's two-Jester hand,
    GD-023) was ever acted on and the deal, taxation, and trick cycle ran
    identically whether or not a hand qualified. That suite documented the gap
    and said a later wiring should make its assertions fail loudly. It did, and
    they were replaced with the assertions below rather than deleted.
  * The revolution PRIMITIVES (`round.detect_revolution` /
    `round.apply_revolution`) keep their documented behavior pinned here,
    including GD-024's greater revolution (apply inverts the hierarchy when the
    declarer is specifically the Greater Peon; see decisions.md D-015, which
    reopened D-009 through its own stated door).

What a player can now DO with those verbs — the declaration window, the private
prompt, who leads after a reversal — is tests/test_dispatch_revolution.py's
subject, driven through `route()`. This file stays at the reachability and
primitive layer so the two do not overlap.

# oft: test -> req~dom.dalmuti4.revolution~1
# oft: test -> req~dom.dalmuti4.command-router~1
"""

from __future__ import annotations

from dalmuti4 import commands as c
from dalmuti4.contracts import GameCommand, Variant
from dalmuti4.engine import game as g
from dalmuti4.engine import round as rnd
from dalmuti4.engine.deck import JESTER_RANK


def _command(verb: str) -> GameCommand:
    return GameCommand(game_id="G1", channel_id="C1", actor_id="p0", verb=verb,
                       args={}, event_id="E1", platform="slack")


def test_revolution_is_reachable_through_the_command_surface() -> None:
    """GD-023's choice is reachable: both verbs resolve to a handler, and the
    engine facade DISPATCHES them instead of refusing them as unsupported.

    The refusal a closed window produces must be distinguishable from the
    refusal an unknown verb produces — one says the deal is settled, the other
    says the command does not exist — because "unsupported verb" is exactly what
    this file used to assert, and a dispatch branch quietly falling back to it
    would restore the gap while leaving the handler registered."""
    for verb in ("declare_revolution", "decline_revolution"):
        assert c.resolve_handler(verb) is not None, (
            f"{verb!r} must be a routable command")
        result = g.apply_command({"variant": "great-dalmuti", "seats": ["p0"]},
                                 _command(verb))
        assert result.rejection is not None, (
            "a state with no open window must refuse the declaration")
        assert "unsupported verb" not in result.rejection.reason, (
            f"{verb!r} reached the unsupported-verb fallback, so the dispatch "
            f"branch is not wired: {result.rejection.reason!r}")
        assert result.rejection.clause_id == "GD-025a", (
            "the refusal cites the window ruling, not the router requirement")

    # Verbs that were never wired are still unknown, so the registration is
    # specific rather than a wildcard that would accept any spelling.
    for absent in ("revolution", "declare", "great_revolution"):
        assert c.resolve_handler(absent) is None, (
            f"{absent!r} must not be a routable command")
    unknown = g.apply_command({"variant": "great-dalmuti"},
                              _command("revolution"))
    assert unknown.rejection is not None
    assert "unsupported verb" in unknown.rejection.reason
    assert unknown.rejection.clause_id == "req~dom.dalmuti4.command-router~1"


def test_revolution_detection_primitive_is_present_and_variant_scoped() -> None:
    """`detect_revolution` fires exactly on Great Dalmuti's two-Jester hand
    (GD-023) and never for President (D-008) — proving the primitive is present and
    does not leak across variants, even though route() never calls it."""
    assert rnd.detect_revolution(Variant.GREAT_DALMUTI, {JESTER_RANK: 2, 5: 3}) is True
    assert rnd.detect_revolution(Variant.GREAT_DALMUTI, {JESTER_RANK: 1, 5: 3}) is False
    # President has no revolution in this baseline — not even for a hand that would
    # trigger Great Dalmuti's own rule.
    assert rnd.detect_revolution(Variant.PRESIDENT, {JESTER_RANK: 2, 5: 3}) is False
    assert rnd.detect_revolution(Variant.PRESIDENT, {7: 4}) is False


def test_revolution_apply_primitive_cancels_taxation() -> None:
    """`apply_revolution` moves DEALING/TAXATION straight to PLAYING (cancelling
    the exchange, GD-023) and is a no-op elsewhere. A non-Greater-Peon declarer
    cancels taxation without touching the hierarchy at all."""
    hierarchy = ("Greater Dalmuti", "Lesser Dalmuti", "Greater Peon")
    taxation = rnd.RoundStatus(
        state=rnd.RoundState.TAXATION, round_number=2,
        variant=Variant.GREAT_DALMUTI,
        hierarchy=hierarchy, finish_order=())
    after = rnd.apply_revolution(taxation, declarer_id=hierarchy[0])
    assert after.state is rnd.RoundState.PLAYING, "taxation is cancelled into play"
    assert after.hierarchy == hierarchy, (
        "a non-Greater-Peon declarer must not trigger GD-024's inversion")

    dealing = rnd.RoundStatus(
        state=rnd.RoundState.DEALING, round_number=2,
        variant=Variant.GREAT_DALMUTI,
        hierarchy=hierarchy, finish_order=())
    assert rnd.apply_revolution(
        dealing, declarer_id=hierarchy[0]).state is rnd.RoundState.PLAYING

    # Any state outside DEALING/TAXATION is returned untouched.
    for inert in (rnd.RoundState.PLAYING, rnd.RoundState.COMPLETE,
                  rnd.RoundState.ABANDONED):
        untouched = rnd.RoundStatus(state=inert, round_number=2,
                                    variant=Variant.GREAT_DALMUTI,
                                    hierarchy=(), finish_order=(0, 1))
        assert rnd.apply_revolution(untouched, declarer_id="p0") == untouched


def test_revolution_apply_primitive_inverts_for_greater_peon() -> None:
    """GD-024: when the declarer is specifically the Greater Peon
    (`hierarchy[-1]`), `apply_revolution` reverses the hierarchy — the former
    Greater Peon becomes `hierarchy[0]`, the new Greater Dalmuti, who leads
    the first trick (no separate leader field exists on `RoundStatus`, so the
    reversed head IS the answer). This is GD-024 implemented for Great
    Dalmuti only (D-008 stands for President); see decisions.md D-015, which
    reopened D-009 through its own stated door — the revisit condition was
    exactly this signature widening."""
    hierarchy = ("Greater Dalmuti", "Lesser Dalmuti", "Greater Peon")
    taxation = rnd.RoundStatus(
        state=rnd.RoundState.TAXATION, round_number=2,
        variant=Variant.GREAT_DALMUTI,
        hierarchy=hierarchy, finish_order=())
    after = rnd.apply_revolution(taxation, declarer_id=hierarchy[-1])
    assert after.state is rnd.RoundState.PLAYING
    assert after.hierarchy == tuple(reversed(hierarchy))
    assert after.hierarchy[0] == hierarchy[-1]

    # D-013: round one's empty hierarchy can never satisfy the Greater-Peon
    # condition, so a greater revolution cannot fire there.
    round_one = rnd.RoundStatus(
        state=rnd.RoundState.DEALING, round_number=1,
        variant=Variant.GREAT_DALMUTI, hierarchy=(), finish_order=())
    after_round_one = rnd.apply_revolution(round_one, declarer_id="p0")
    assert after_round_one.state is rnd.RoundState.PLAYING
    assert after_round_one.hierarchy == ()
