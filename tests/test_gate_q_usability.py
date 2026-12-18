"""Gate for q.usability.

Verify method: two-interaction play.

# oft: test -> req~q.usability~1
"""

from __future__ import annotations

import pytest

from conftest import VARIANTS
from dalmuti4.contracts import GameView, Surface, Variant
from dalmuti4.engine.validation import Pile, enumerate_legal_plays, prompt_needs_picker
from dalmuti4.presentation import MAX_PROMPT_ACTIONS, action_parts, render_turn_prompt

OPEN = Pile(is_open=True, rank=0, count=0, played_by_seat=-1)

# One hand per variant, hand-picked to sit at or under MAX_PROMPT_ACTIONS
# legal plays against an open pile, so render_turn_prompt emits one token
# per play rather than degrading to a picker. The Great Dalmuti hand holds
# one Jester so at least one emitted token exercises the optional
# ":{wilds}" tail (`presentation._play_token`), not just the
# 2-field "play {rank}:{count}" form.
_HANDS_UNDER_BUDGET: dict[str, dict[int, int]] = {
    "great-dalmuti": {4: 1, 13: 1},
    "president": {4: 1, 7: 2},
}


@pytest.mark.parametrize("variant", VARIANTS)
def test_turn_playable_in_two_interactions(variant: object) -> None:
    """Every legal play is reachable in at most two interactions: the prompt
    (interaction 1) carries a distinct machine token per legal play, and each
    token decodes back to exactly that play's (rank, count, wilds) so tapping
    it (interaction 2) is the whole exchange -- no follow-up prompt needed.

    This calls the real `render_turn_prompt` and decodes its actually-emitted
    tokens with the real `action_parts` (the same function the platform
    adapters use); it does not reconstruct tokens by hand and parse them back,
    so it fails if the renderer's token format changes or drops a play.
    """
    v = Variant(variant)
    hand = _HANDS_UNDER_BUDGET[variant]
    plays = enumerate_legal_plays(v, hand, OPEN, seat_index=0)
    assert plays, "fixture must yield at least one legal play"
    assert len(plays) <= MAX_PROMPT_ACTIONS, (
        "fixture must stay within the action budget so every play gets its "
        "own token instead of degrading to a picker (see "
        "test_oversized_option_set_becomes_a_picker for that case)"
    )

    view = GameView(game_id="g", game_version=1, audience_id="p0",
                    surface=Surface.TURN_PROMPT)
    intent = render_turn_prompt(view, hand, plays)

    assert len(intent.actions) == len(plays)
    decoded: set[tuple[int, int, int]] = set()
    for token in intent.actions:
        verb, value = action_parts(token)
        assert verb == "play"
        fields = value.split(":")
        rank, count = int(fields[0]), int(fields[1])
        wilds = int(fields[2]) if len(fields) > 2 else 0
        decoded.add((rank, count, wilds))
    expected = {(p.rank, p.count, p.wilds) for p in plays}
    assert decoded == expected


def test_oversized_option_set_becomes_a_picker() -> None:
    """Past the action budget the prompt degrades to a rank-then-count
    picker ("pick {rank}" tokens) rather than silently truncating to a
    shorter list of "play" tokens.

    NOTE on "loses no option": the gate's own module docstring and the plan
    this test was drafted from both describe the picker as losing no option.
    That is true only at the *system* level -- every rank stays reachable
    via the text `play <rank> <count>` command past the button budget, per
    render_turn_prompt's own postcondition. It is
    NOT true at the *button* level: render_turn_prompt slices to at most
    MAX_PROMPT_ACTIONS rank buttons (the `ranks[:MAX_PROMPT_ACTIONS]` slice in
    `presentation.render_turn_prompt`), so ranks beyond
    the budget are genuinely absent from `intent.actions`. Asserting "no
    rank is missing from intent.actions" would therefore fail against
    correct, working code -- that would be this test's bug, not a
    production defect. What is asserted below is the honest, falsifiable
    property: the oversized set degrades to a picker shape (bounded count of
    "pick" tokens, no "play" tokens) rather than a truncated play list.
    """
    hand = {r: 1 for r in range(1, MAX_PROMPT_ACTIONS + 4)}
    plays = enumerate_legal_plays(Variant.GREAT_DALMUTI, hand, OPEN, seat_index=0)
    assert len(plays) > MAX_PROMPT_ACTIONS, (
        "fixture must exceed the picker threshold, or this test silently "
        "stops exercising the interesting case"
    )
    assert prompt_needs_picker(plays, control_budget=MAX_PROMPT_ACTIONS) is True

    view = GameView(game_id="g", game_version=1, audience_id="p0",
                    surface=Surface.TURN_PROMPT)
    intent = render_turn_prompt(view, hand, plays)

    assert len(intent.actions) == MAX_PROMPT_ACTIONS
    assert all(a.startswith("pick ") for a in intent.actions)
    assert not any(a.startswith("play ") for a in intent.actions), (
        "an oversized set must degrade to a rank picker, not a truncated "
        "play list"
    )
    picked_ranks = [int(action_parts(a)[1]) for a in intent.actions]
    assert len(picked_ranks) == len(set(picked_ranks)), "no rank picked twice"
    assert set(picked_ranks) <= {p.rank for p in plays}, (
        "every offered pick must name a rank that is actually legal to play"
    )
    assert "pick a rank" in intent.text.lower()


def test_a_play_completes_in_at_most_two_interactions() -> None:
    """req~q.usability~1: every legal-play class is reachable in two clicks.
    Interaction 1 is a pick (or a direct play); interaction 2 is a play
    button whose token parses to a registered verb."""
    from dalmuti4 import commands, presentation
    from dalmuti4.contracts import GameView, Surface, Variant
    from dalmuti4.engine.validation import Pile, enumerate_legal_plays

    view = GameView(game_id="G1", game_version=1, audience_id="p0",
                    surface=Surface.TURN_PROMPT)
    hand = {12: 4, 11: 3, 10: 2, 9: 2, 8: 1, 7: 1, 5: 1}
    legal = enumerate_legal_plays(
        Variant.GREAT_DALMUTI, hand,
        Pile(is_open=True, rank=0, count=0, played_by_seat=-1), 0)

    first = presentation.render_turn_prompt(view, hand, legal, pile={})
    verb, value = presentation.action_parts(first.actions[0])
    assert verb == "pick", "this hand is over the budget, so step one is a pick"
    assert commands.resolve_handler("pick") is not None

    second = presentation.render_turn_prompt(view, hand, legal, pile={},
                                             picked_rank=int(value))
    assert second.actions
    for token in second.actions:
        v, _ = presentation.action_parts(token)
        assert v == "play", "step two must be directly playable"


def test_help_documents_every_typeable_verb_and_its_arguments() -> None:
    """`/dalmuti help` lists every verb a player can type, with its arguments.

    Derived from `HANDLERS` rather than compared against a hand-copied list, so
    a verb added later cannot be silently undocumented — the failure this test
    exists to prevent is a help text that slowly stops describing the game.

    `_INTERNAL_VERBS` are excluded on purpose and asserted absent: `pick`
    arrives only from a rendered button and `auto_pass` is the scheduler acting
    for a stalled seat, so listing either would tell a player to type something
    that is not theirs to type.
    """
    from dalmuti4 import commands

    text = commands.help_text()
    for spec in commands.HANDLERS:
        if spec.verb in commands._INTERNAL_VERBS:
            assert f"`/dalmuti {spec.verb}" not in text, (
                f"{spec.verb} is internal and must not be offered to players")
            continue
        assert f"`/dalmuti {spec.verb}" in text, (
            f"{spec.verb} is typeable but undocumented in help; every verb in "
            f"HANDLERS must appear")
        assert spec.help_text in text, (
            f"{spec.verb}'s description must reach the player, not just its name")

    # The verbs that take arguments must show them, or help does not actually
    # answer "how do I use this". `create`'s optional round limit is named
    # explicitly: it is parsed by route() and was silently dropped by both
    # adapters, so a player had no way to learn the argument existed (D-019).
    #
    # `[manual-pass]` joined it for the same reason. The flag turns off
    # auto-pass for one table, and a table that wants passing to stay a
    # deliberate click has no other way to discover it exists. Still an exact
    # match on the whole usage line, so a silently dropped argument still fails.
    assert ("`/dalmuti create [great-dalmuti|president] [rounds] [manual-pass] "
            "[taxation-choice] [lesser-roles]`" in text)
    # `play`'s optional `[game_id]` is named for the same reason: it is the one
    # form that works in the private DM a turn prompt is delivered to, where an
    # unqualified command resolves against a channel holding no game at all.
    assert "`/dalmuti play <rank> <count> [wilds] [game]`" in text


def test_help_answers_in_a_channel_that_has_no_game() -> None:
    """Help works where it is needed: before anything exists.

    A player types help precisely when they do not know what to do, which is
    usually in a channel with no game in it. Routing help through the normal
    record-loading path would answer "no game in this channel" — technically
    true and useless. It also emits no view, so it arrives even where private
    delivery is misconfigured, which is the state that prompted it.
    """
    from dalmuti4 import commands, http_api
    from dalmuti4.contracts import GameCommand

    command = GameCommand(game_id="", channel_id="C_EMPTY", actor_id="U_LOST",
                          verb="help", args={"workspace_id": "T"},
                          event_id="help-1", platform="mattermost")
    dispatch = commands.route(command)

    assert dispatch.denial is None, (
        f"help must never be denied; got {dispatch.denial!r}")
    assert dispatch.views == (), (
        "help emits no view — its whole answer rides the acknowledgement, so "
        "it cannot be lost to a private-delivery failure")
    assert "`/dalmuti create" in http_api._confirmation(command), (
        "the acknowledgement itself must carry the help text")
