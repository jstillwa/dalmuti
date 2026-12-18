"""Gate for q.functional-suitability.

Verify method: acceptance coverage, checked per headline feature against
manifest.json and per scenario against a real pytest collection, plus a genuine
end-to-end play of a complete round of each variant through the engine
facade (`dalmuti4.engine.game`) — deck, deal, taxation, trick play, round
completion and standings, all composed in memory with no mock or
hand-authored expected state.

# oft: test -> req~q.functional-suitability~1
"""

from __future__ import annotations

import re
from collections import Counter
from random import Random


from conftest import PROJECT_ROOT, collectable_node_ids, feature_ids
from dalmuti4.contracts import GameCommand, Variant
from dalmuti4.engine.deck import build_deck
from dalmuti4.engine.game import (
    ROUND_LIFECYCLE_KEY,
    apply_command,
    deal_new_game,
    deal_next_round,
    public_projection,
    revolution_window_is_open,
    settle_taxation,
)
from dalmuti4.engine.roles import assign_roles, seat_order_for_round
from dalmuti4.engine.round import RoundState, deal
from dalmuti4.engine.validation import Pile, enumerate_legal_plays
from dalmuti4.engine.variants import resolve as resolve_variant


def fresh_state(seats: int = 4) -> dict[str, object]:
    hands = deal(build_deck(Variant.GREAT_DALMUTI), seats, Random(3))
    return {
        "variant": "great-dalmuti",
        "seats": [f"p{i}" for i in range(seats)],
        "hands": {str(i): {str(r): c for r, c in hand.items()}
                  for i, hand in enumerate(hands)},
        "trick_state": "trick_open",
        "current_seat": 0,
        "consecutive_passes": 0,
        "seats_holding_cards": list(range(seats)),
        "last_seat_to_play": None,
        "finish_order": [],
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
    }


def command(verb: str, **args: str) -> GameCommand:
    return GameCommand(game_id="G1", channel_id="C1", actor_id="p0", verb=verb,
                       args=args, event_id="E1", platform="slack")


SCENARIO_RE = re.compile(r"^Scenario: (.+)$", re.MULTILINE)
LINK_RE = re.compile(r"^\s*\[test: ([^\]]+)\]\s*$", re.MULTILINE)


def test_every_feature_has_scenarios_each_linking_a_collectable_test() -> None:
    """req~q.functional-suitability~1's Acceptance clause states TWO conjuncts
    — (i) every headline feature has
    Gherkin scenarios in 04_acceptance.md, and (ii) each of those scenarios is
    backed by an EXECUTABLE acceptance test — and names this one test for
    both. Both are asserted here, in that order.

    (i) is manifest-driven and cannot be recovered from the scenarios already
    in the file: deleting a feature's whole `## <id>` section removes its
    scenarios AND their links together, so the counts in (ii) stay balanced
    and every surviving scenario still resolves. The gate stayed green
    through the deletion of an entire headline feature's acceptance coverage
    until this half was restored.

    (ii) needs more than counting `Scenario:` strings, which cannot tell an
    executable scenario from a documented one — a feature whose scenarios are
    pure prose passed an older gate, and deleting every e2e suite left it
    green. So each scenario must carry a [test: …] link AND that link must
    resolve to a node pytest can actually collect.

    The resolution check matches on the FULL node id (file path plus function
    name), never a bare function-name substring. `link.split("::")[-1] in
    collected` would pass a link naming the wrong file as long as a
    same-named function exists ANYWHERE in the collected output — and this
    repo has such collisions for real: the per-platform adapter gates mirror
    each other by design, so
    tests/test_gate_dom_adapter_slack.py::test_board_posts_first_then_updates_in_place
    and
    tests/test_gate_dom_adapter_mattermost.py::test_board_posts_first_then_updates_in_place
    are two different tests sharing one name. Keying every candidate by
    `"<file>::<name>"` closes that hole: a link can only resolve against a
    node collected from the exact file it names.
    """
    accept = (PROJECT_ROOT / "decomposition" / "04_acceptance.md").read_text(
        encoding="utf-8")

    # (i) Every headline feature the manifest declares owns a section, and
    # that section carries a full example-mapping set: one happy path, two
    # edges and a failure (04_acceptance.md's own header states this shape).
    features = feature_ids()
    assert features, "manifest.json must declare the headline features"
    for feature_id in features:
        heading = f"\n## {feature_id}\n"
        assert heading in accept, (
            f"{feature_id} is a headline feature in manifest.json but has no "
            f"'## {feature_id}' section in 04_acceptance.md"
        )
        section = accept.split(heading, 1)[1].split("\n## ", 1)[0]
        scenarios = SCENARIO_RE.findall(section)
        assert len(scenarios) >= 4, (
            f"{feature_id} has {len(scenarios)} scenario(s) in "
            f"04_acceptance.md; a headline feature needs a happy path, two "
            f"edges and a failure"
        )

    # (ii) Each scenario must carry at least one [test: …] link in the span before
    # the next `Scenario:` line (a handful of compound runtime scenarios name
    # two distinct behaviors and carry two links — Task 6 established that
    # the format supports more than one link per clause — so this checks
    # "at least one", not an exact 1:1 count).
    scenario_matches = list(SCENARIO_RE.finditer(accept))
    link_positions = [m.start() for m in LINK_RE.finditer(accept)]
    links = LINK_RE.findall(accept)
    assert len(links) >= len(scenario_matches), (
        f"{len(scenario_matches)} scenarios but only {len(links)} [test: …] "
        f"links — every scenario must name the test that executes it"
    )
    for i, scenario_match in enumerate(scenario_matches):
        next_pos = (
            scenario_matches[i + 1].start() if i + 1 < len(scenario_matches)
            else len(accept)
        )
        linked = any(scenario_match.start() < p < next_pos for p in link_positions)
        assert linked, (
            f"scenario {scenario_match.group(1)!r} carries no [test: …] link"
        )

    # The collection run and the full-node-id keying live in
    # `conftest.collectable_node_ids`, shared with
    # `test_citation_integrity.py`'s sweep over every cited node id so there is
    # one mechanism and one nested pytest run, not two of each.
    collectable = collectable_node_ids()

    missing = [link for link in links if link not in collectable]
    assert missing == [], (
        f"these scenario links name tests pytest cannot collect: {missing}"
    )


def test_rejected_play_leaves_state_unmodified() -> None:
    """A play that fails validation changes no field of the game aggregate."""
    state = fresh_state()
    snapshot = {k: repr(v) for k, v in state.items()}
    result = apply_command(state, command("play", seat="2", rank="4", count="1"))
    assert result.rejection is not None
    assert {k: repr(v) for k, v in result.state.items()} == snapshot


def test_crash_between_accept_and_write_shows_pre_play_state() -> None:
    """Injecting a failure after acceptance but before commit leaves the game
    readable in its pre-play state."""
    state = fresh_state()
    before = {k: repr(v) for k, v in state.items()}
    hand = {int(r): c for r, c in dict(state["hands"])["0"].items()}
    rank = sorted(hand)[0]
    result = apply_command(
        state, command("play", seat="0", rank=str(rank), count="1"))
    assert result.rejection is None
    assert {k: repr(v) for k, v in state.items()} == before, (
        "apply_command must not mutate the state it was given; the caller "
        "commits the returned state or discards it"
    )
    assert result.state is not state


def test_public_projection_hides_card_identities() -> None:
    """The public view carries counts per seat but never card identities."""
    projection = public_projection(fresh_state())
    assert set(projection["cards_remaining"]) == {"0", "1", "2", "3"}
    assert "hands" not in projection
    assert all(isinstance(v, int) for v in projection["cards_remaining"].values())
    assert "rank" not in repr(projection["cards_remaining"])


def test_public_projection_carries_standings() -> None:
    """The public view carries standings (player_id + points) for score rendering.

    Standings are derived from publicly-announced finish orders, so projecting
    them leaks nothing (req~q.security~1). The projection projects only the
    fields the renderer needs: player_id and points.
    """
    projection = public_projection(fresh_state())
    # Round 1 has no completed rounds, so standings is an empty list.
    assert "standings" in projection
    assert projection["standings"] == []

    # After a completed round, standings carry points per player.
    state = fresh_state()
    state["standings"] = [
        {"player_id": "p0", "rounds_played": 1, "finishes": (1,), "points": 3},
        {"player_id": "p1", "rounds_played": 1, "finishes": (2,), "points": 2},
        {"player_id": "p2", "rounds_played": 1, "finishes": (3,), "points": 1},
        {"player_id": "p3", "rounds_played": 1, "finishes": (4,), "points": 0},
    ]
    projection = public_projection(state)
    assert "standings" in projection
    assert len(projection["standings"]) == 4
    # Only player_id and points are projected.
    for entry in projection["standings"]:
        assert set(entry.keys()) == {"player_id", "points"}
        assert isinstance(entry["player_id"], str)
        assert isinstance(entry["points"], int)
    assert {e["player_id"]: e["points"] for e in projection["standings"]} == {
        "p0": 3, "p1": 2, "p2": 1, "p3": 0
    }


def test_public_projection_degrades_for_missing_or_malformed_standings() -> None:
    """The projection degrades gracefully for malformed standings entries.

    Malformed entries (missing player_id, non-int points, wrong shape) are
    skipped rather than raising — a game persisted before the field existed
    must still render (req~q.security~1's total-degradation rule).
    """
    state = fresh_state()
    state["standings"] = [
        {"player_id": "p0", "points": 5},  # valid
        {"player_id": "p1"},               # missing points: skipped
        {"points": 3},                      # missing player_id: skipped
        ["not a dict"],                     # not a dict: skipped
        {"player_id": "p2", "points": "invalid"},  # non-int points: skipped
        {"player_id": "p3", "points": 0},  # valid
    ]
    projection = public_projection(state)
    # Only the two valid entries survive.
    assert len(projection["standings"]) == 2
    assert {e["player_id"]: e["points"] for e in projection["standings"]} == {
        "p0": 5, "p3": 0
    }


def _hands_total(state: dict[str, object]) -> Counter:
    total: Counter = Counter()
    for hand in dict(state["hands"]).values():
        for rank, count in dict(hand).items():
            total[int(rank)] += int(count)
    return total


def _game_command(seat: int, verb: str, **args: str) -> GameCommand:
    return GameCommand(game_id="G-E2E", channel_id="C-E2E", actor_id=f"p{seat}",
                       verb=verb, args={"seat": str(seat), **args},
                       event_id=f"E-{seat}-{verb}-{args}", platform="slack")


def _drive_round(variant: Variant, state: dict[str, object], rng: Random,
                 deck_counts: Counter) -> tuple[dict[str, object], Counter]:
    """Drive `state` from its opening lead to ROUND_DONE using only
    engine-approved commands.

    Every play is a real legal move chosen from `enumerate_legal_plays` for
    whichever seat actually holds the turn — the round is genuinely played,
    not scripted. At every single step this also fires an adversarial
    out-of-turn command and checks it is rejected with the state left
    byte-identical, and checks that the multiset of every card still in a
    hand plus every card this function has already accounted for as played
    equals the dealt deck exactly (conservation) and that no seat's
    `cards_remaining` in the public projection ever increases.
    """
    accounted: Counter = Counter()
    seat_count = len(state["seats"])
    assert dict(_hands_total(state) + accounted) == dict(deck_counts), (
        "the deal itself must conserve the deck before any command runs"
    )
    prior_remaining = dict(public_projection(state)["cards_remaining"])
    max_steps = 20_000
    steps = 0
    while state["trick_state"] != "round_done":
        steps += 1
        if steps > max_steps:
            raise AssertionError(
                f"round did not reach round_done after {max_steps} commands "
                f"— the trick/round machine composition never terminates; "
                f"last state={state!r}"
            )
        current = state["current_seat"]
        assert current is not None, (
            "an open or live trick must always name a current seat"
        )
        hand = {int(r): c for r, c in dict(dict(state["hands"])[str(current)]).items()}
        assert hand, "current_seat must never name a seat with an empty hand"
        probe_rank = sorted(hand)[0]

        # Adversarial probe, repeated at every turn of the round (not just
        # one fixed snapshot): a play from the wrong seat is rejected and
        # changes no field of the state, no matter what point in the round
        # it is tried at.
        wrong_seat = (current + 1) % seat_count
        before = {k: repr(v) for k, v in state.items()}
        probe = _game_command(wrong_seat, "play", rank=str(probe_rank),
                              count="1", wilds="0")
        probe_result = apply_command(state, probe)
        assert probe_result.rejection is not None, (
            "an out-of-turn play must always be rejected"
        )
        assert {k: repr(v) for k, v in state.items()} == before, (
            "a rejected command must leave every field of state unmodified"
        )

        pile = Pile(is_open=bool(state["pile"]["is_open"]),
                   rank=int(state["pile"]["rank"]),
                   count=int(state["pile"]["count"]),
                   played_by_seat=int(state["pile"]["played_by_seat"]))
        legal = enumerate_legal_plays(variant, hand, pile, current)
        if pile.is_open:
            assert legal, "a lead seat always has at least one legal play"

        if legal:
            choice = legal[rng.randrange(len(legal))]
            cmd = _game_command(current, "play", rank=str(choice.rank),
                                count=str(choice.count), wilds=str(choice.wilds))
            result = apply_command(state, cmd)
            assert result.rejection is None, (
                f"a play enumerate_legal_plays certified as legal was "
                f"rejected: {result.rejection}"
            )
            accounted[choice.rank] += choice.count
            if choice.wilds:
                wild_rank = resolve_variant(variant.value).wild_rank
                accounted[wild_rank] += choice.wilds
            expected_shrink = choice.count + choice.wilds
        else:
            cmd = _game_command(current, "pass")
            result = apply_command(state, cmd)
            assert result.rejection is None, (
                f"a pass from the seat actually on turn was rejected: "
                f"{result.rejection}"
            )
            expected_shrink = 0

        new_state = result.state
        remaining = dict(public_projection(new_state)["cards_remaining"])
        for seat_key, count in remaining.items():
            assert count <= prior_remaining[seat_key], (
                f"seat {seat_key} cards_remaining rose from "
                f"{prior_remaining[seat_key]} to {count}: a hand grew"
            )
        assert prior_remaining[str(current)] - remaining[str(current)] == expected_shrink, (
            f"seat {current} should have shed exactly {expected_shrink} "
            f"card(s), shed {prior_remaining[str(current)] - remaining[str(current)]}"
        )
        for seat_key in remaining:
            if int(seat_key) != current:
                assert remaining[seat_key] == prior_remaining[seat_key], (
                    f"seat {seat_key} lost cards on a turn that was not "
                    f"theirs"
                )

        assert dict(_hands_total(new_state) + accounted) == dict(deck_counts), (
            "card conservation violated: hands + played cards drifted from "
            "the dealt deck"
        )
        prior_remaining = remaining
        state = new_state
    return state, accounted


def _play_two_rounds(variant: Variant, seats: int) -> None:
    """Compose two complete rounds through the production entry points —
    `deal_new_game`, `deal_next_round`, `settle_taxation` and `apply_command`
    — each of which derives its phase from `engine/round.py`.

    This used to call `begin_round`/`round_over`/`taxation_done` directly while
    claiming to run "entirely through the real engine modules"; at the time
    nothing in `src/` called those three, so the composition ran over a spine
    the product never entered (Finding 1, 2026-07-31 10-check run).
    """
    players = [f"p{i}" for i in range(seats)]
    role_names = resolve_variant(variant.value).role_names
    n = seats

    # --- Round one: no hierarchy yet -> taxation is skipped entirely. ---
    started_state: dict[str, object] = {
        "variant": variant.value,
        "seats": players,
        "lobby_state": "started",
        "host_seat": 0,
        "round_limit": None,
    }
    dealt1 = deal_new_game(started_state, Random(101))
    assert dealt1[ROUND_LIFECYCLE_KEY] == RoundState.PLAYING.value, (
        "round one has an empty hierarchy and must go straight to playing, "
        "never through taxation (D-013)"
    )
    # deal_new_game stamps NO round_number at all (unlike deal_next_round,
    # which always writes one) — round one is the implicit default every
    # downstream reader falls back to (deal_next_round's own
    # `completed_state.get("round_number", 1)`), so this absence, not a
    # literal "== 1", is round one's real, recoverable identity through the
    # production path. This replaces the old hand-built
    # `round_status.round_number == 1` assertion, which read a field
    # `deal_new_game`'s return does not expose.
    assert "round_number" not in dealt1, (
        "deal_new_game must not stamp a round_number — round one's identity "
        "comes from that field's ABSENCE, which is what makes "
        "deal_next_round's default-to-1-then-increment produce round TWO "
        "later in this test"
    )

    deck_counts1 = Counter(build_deck(variant))
    state1, _accounted1 = _drive_round(variant, dealt1, Random(201), deck_counts1)
    assert state1["trick_state"] == "round_done"
    assert state1["current_seat"] is None
    finish_order1 = tuple(int(s) for s in state1["finish_order"])
    assert sorted(finish_order1) == list(range(seats)), (
        "finish_order must be a permutation of every seat, in the order "
        "they went out"
    )
    assert state1[ROUND_LIFECYCLE_KEY] == RoundState.COMPLETE.value, (
        "apply_command's ROUND_DONE branch must fold the finished round to "
        "ROUND_LIFECYCLE_KEY's COMPLETE, the same answer round_over gives"
    )

    assert state1["standings"], "a completed round must fold into standings"
    standings1 = {s["player_id"]: s for s in state1["standings"]}
    for position, seat in enumerate(finish_order1):
        expected_points = n - 1 - position  # GD-048 (D-014): last finisher scores 0.
        player = players[seat]
        assert standings1[player]["points"] == expected_points, (
            f"GD-048 scoring: the seat finishing at position {position} of "
            f"{n} must score {expected_points} point(s), got "
            f"{standings1[player]['points']}"
        )
        assert standings1[player]["finishes"] == [position + 1]
        assert standings1[player]["rounds_played"] == 1

    # --- Round two: finish_order1 builds a real hierarchy -> taxation runs. ---
    seat_roles = assign_roles(variant, finish_order1, role_names)
    hierarchy2 = seat_order_for_round(seat_roles)
    assert sorted(hierarchy2) == list(range(seats))

    dealt2 = deal_next_round(state1, Random(301))
    assert dealt2[ROUND_LIFECYCLE_KEY] == RoundState.TAXATION.value, (
        "a round built on an established hierarchy must run taxation, "
        "never skip it (GD-017)"
    )
    assert dealt2.get("round_number") == 2

    if variant is Variant.GREAT_DALMUTI:
        assert not revolution_window_is_open(dealt2), (
            "this fixture's seed dealt a revolution hand; pick another seed "
            "so this test actually exercises taxation rather than the "
            "revolution short-circuit"
        )

    before_tax = _hands_total(dealt2)
    taxed2 = settle_taxation(dealt2)
    after_tax = _hands_total(taxed2)
    assert dict(after_tax) == dict(before_tax), (
        "taxation must conserve every card, end to end"
    )
    assert taxed2[ROUND_LIFECYCLE_KEY] == RoundState.PLAYING.value, (
        "settle_taxation must open play once the mandatory exchange has run"
    )
    assert taxed2["current_seat"] == hierarchy2[0], (
        "GD-026/PR-014a: the highest role leads first"
    )

    deck_counts2 = Counter(build_deck(variant))
    final_state2, _accounted2 = _drive_round(variant, taxed2, Random(401),
                                             deck_counts2)
    finish_order2 = tuple(int(s) for s in final_state2["finish_order"])
    assert sorted(finish_order2) == list(range(seats))

    standings2 = {s["player_id"]: s for s in final_state2["standings"]}
    for position, seat in enumerate(finish_order2):
        expected_round2_points = n - 1 - position
        player = players[seat]
        prior = standings1[player]
        current = standings2[player]
        assert current["points"] == prior["points"] + expected_round2_points, (
            f"cumulative standings must be round-one points plus this "
            f"round's GD-048 award for {player}"
        )
        assert current["rounds_played"] == prior["rounds_played"] + 1
        assert current["finishes"] == prior["finishes"] + [position + 1]


def test_full_round_engine_composition_great_dalmuti() -> None:
    """Two complete, genuinely-played rounds of Great Dalmuti: deck, deal,
    round one with taxation skipped (D-013), a hierarchy built from round
    one's own finish order, a taxed round two (GD-017), trick play driven
    entirely by real legal plays through apply_command, round completion,
    and GD-048 standings (D-014) — every assertion is checked against what
    the engine itself produced, never a hand-built expected state.

    Five seats matches the corrections' own worked example for GD-048
    scoring (4/3/2/1/0) and exercises the neutral Merchant role in the
    taxation schedule as well as both taxed extremes.
    """
    _play_two_rounds(Variant.GREAT_DALMUTI, seats=5)


def test_full_round_engine_composition_president() -> None:
    """The same two-round, deck-to-standings composition for President, at the
    variant's minimum supported seat count. President has no revolution
    mechanic (D-008), so this exercises only the taxation and trick-play
    paths, never a revolution short-circuit."""
    _play_two_rounds(Variant.PRESIDENT, seats=4)
