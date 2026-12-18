"""Gate for q.compatibility.

Verify method: contract tests per platform; engine SDK-free.

`test_redelivered_event_is_idempotent` is filled for real: `GameCommand`'s
`event_id` is documented as "the platform's event identifier, used as the
idempotency key" (contracts.py), and `apply_command` today enforces
idempotency for a redelivered *round-ending* command entirely through
`trick.py`'s ROUND_DONE-is-absorbing state guard - there is no separate
event-id ledger (that would be a persistence-layer concern, not this pure
engine facade's). `test_engine_imports_no_platform_sdk` and
`test_platform_fixtures_round_trip` are filled too: the Slack/Mattermost
adapters now exist, so the engine-package source scan and the
generator-to-parser round trip are both checkable in-process, with no real
platform SDK or recorded payload fixture required.

# oft: test -> req~q.compatibility~1
"""

from __future__ import annotations

import importlib
import pkgutil
import re

import pytest

from conftest import PLATFORMS
from dalmuti4 import presentation
from dalmuti4.adapters import mattermost as mm
from dalmuti4.adapters import slack as sl
from dalmuti4.contracts import Audience, GameCommand, Variant, ViewIntent
from dalmuti4.engine import game as g

_MM_SECRET = "compat-round-trip-secret"
"""Any value serves here. These round trips drive the renderer into the PARSER
(`_parse_context`), which reads only `action` and `value` and never inspects the
signature the renderer embeds; authentication is `test_gate_dom_adapter_
mattermost`'s subject, not this gate's."""

_MM_PUBLIC_BASE_URL = "https://dalmuti.example.test"
"""This service's own public host, which every rendered button's
`integration.url` is built from. Likewise incidental to a render->parse round
trip — the callback URL is where a click is SENT, not part of what the parser
reads back — but the renderer requires it, so it is stated rather than left to
a default that would hide a missing one."""


def command(platform: str, verb: str, **args: str) -> GameCommand:
    return GameCommand(game_id="G1", channel_id="C1", actor_id="pX", verb=verb,
                       args=args, event_id="E1", platform=platform)


def two_seat_state() -> dict[str, object]:
    """Two seats, one card each - seat 0's only card empties its hand and,
    with only seat 1 left holding cards, ends the round in the same step."""
    return {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1"],
        "hands": {"0": {"5": 1}, "1": {"9": 1}},
        "trick_state": "trick_open",
        "current_seat": 0,
        "consecutive_passes": 0,
        "seats_holding_cards": [0, 1],
        "last_seat_to_play": None,
        "finish_order": [],
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
    }


def _imports_name(text: str, name: str) -> bool:
    """True if `text` has a top-level `import name` or `from name import ...`
    line, allowing leading whitespace and matching `name` at a word/dot
    boundary (so "psycopg" doesn't false-positive on "psycopg_pool" and vice
    versa)."""
    pattern = rf"^\s*(?:import|from)\s+{re.escape(name)}(?:\.|\s|$)"
    return re.search(pattern, text, re.MULTILINE) is not None


def test_engine_imports_no_platform_sdk() -> None:
    """No module under dalmuti4.engine imports a platform SDK or the store —
    the seam is checked, not assumed (req~q.compatibility~1, req~q.maintainability~1)."""
    import dalmuti4.engine as engine_pkg

    # Negative control: prove the matcher catches the common `from X import
    # Y` form (and a bare `import X`), not just today's clean tree - a
    # substring check like `f"import {name}" in text` would miss both of
    # these because of the `from ... import ...` phrasing.
    assert _imports_name("from psycopg import connect", "psycopg")
    assert _imports_name("import slack_sdk", "slack_sdk")

    banned = ("slack", "slack_sdk", "mattermostdriver", "psycopg", "psycopg_pool")
    offenders: list[str] = []
    for mod in pkgutil.iter_modules(engine_pkg.__path__):
        module = importlib.import_module(f"dalmuti4.engine.{mod.name}")
        source = getattr(module, "__file__", None)
        text = open(source, encoding="utf-8").read() if source else ""
        for name in banned:
            if _imports_name(text, name):
                offenders.append(f"{mod.name}: imports {name}")
    assert offenders == [], f"engine leaked a platform/store dependency: {offenders}"


@pytest.mark.parametrize("platform", PLATFORMS)
def test_platform_fixtures_round_trip(platform: object) -> None:
    """EVERY button the prompt actually renders parses back to a verb the
    router registers — driven from render_turn_prompt's real output across
    all four token shapes it can produce (a plain "play {rank}:{count}", a
    wild-tailed "play {rank}:{count}:{wilds}", a picker's "pick {rank}", and
    the bare "pass"), never a hand-built token. A generator/parser
    disagreement is exactly what a one-direction fixture test cannot see."""
    from dalmuti4 import commands
    from dalmuti4.contracts import GameView, Surface
    from dalmuti4.engine.validation import Pile, enumerate_legal_plays

    view = GameView(game_id="G1", game_version=1, audience_id="p0",
                    surface=Surface.TURN_PROMPT)
    open_pile = Pile(is_open=True, rank=0, count=0, played_by_seat=-1)

    # within the budget -> play buttons; over it -> the rank picker; a hand
    # holding the wild rank (13, GD-001's Jesters) stays within the budget
    # (its 5 legal plays sit exactly at today's budget of 5) so its play
    # tokens carry a ":{wilds}" tail that neither platform's coverage
    # exercised before this hand existed.
    small = {5: 2}
    large = {12: 4, 11: 3, 10: 2, 9: 2, 8: 1, 7: 1, 5: 1}
    wild = {5: 2, 13: 1}
    # Every other hand renders against `pile={}`, where `render_turn_prompt`'s
    # `can_pass = bool(pile) and not pile.get("is_open", True)` is always
    # False — an empty dict is falsy — so its `actions = actions + ("pass",)`
    # line never runs. Pairing `large` with a CLOSED pile makes `can_pass`
    # true for exactly one iteration, so the fourth token shape ("pass") is
    # actually produced and can be round-tripped below like the other three.
    closed_pile = {"is_open": False, "rank": 9, "count": 1, "played_by_seat": 1}
    for hand, pile in ((small, {}), (large, closed_pile), (wild, {})):
        legal = enumerate_legal_plays(Variant.GREAT_DALMUTI, hand, open_pile, 0)
        if hand is wild:
            # Pinned so a future change to enumeration or the button budget
            # can't silently push this hand into the rank-picker branch,
            # which carries no ":{wilds}" tail and would make the assertion
            # below vacuous rather than failing. The count is pinned to its
            # REAL value (5: 5x1, 5x1+J, 5x2, 5x2+J, J) and only RELATED to
            # the budget, because the branch this test needs is
            # `len(legal_plays) > MAX_PROMPT_ACTIONS` — so what matters is
            # that the hand fits, not that it exactly equals the constant.
            # Pinned to the constant alone, raising the budget to 6 failed
            # this assertion while the play-token branch was still taken and
            # the premise still held.
            assert len(legal) == 5 <= presentation.MAX_PROMPT_ACTIONS, (
                f"the wild-bearing hand must stay within the button budget "
                f"so the prompt stays in the play-token branch instead of "
                f"degrading to the rank picker; got {len(legal)} legal plays "
                f"against a budget of {presentation.MAX_PROMPT_ACTIONS}")
        intent = presentation.render_turn_prompt(view, hand, legal, pile=pile)
        assert intent.actions, "a turn prompt must offer at least one control"
        if hand is wild:
            assert all(presentation.action_parts(t)[0] == "play"
                      for t in intent.actions), (
                f"the wild-bearing hand must stay in the play-token branch, "
                f"not degrade to a rank picker; got {intent.actions!r}")

        # The prompt renders either play tokens ("play 5:2[:wilds]") or, over the
        # button budget, rank-picker tokens ("pick 5"). Index the legal plays by
        # the TOKEN the renderer produced for each, so a recovered (rank, count,
        # wilds) can be compared to the exact play that produced the token — a
        # membership check (`recovered in {...}`) cannot see a parser that
        # recovers some OTHER legal play; only an identity check against the
        # play THIS token encodes can.
        expected = {presentation._play_token(p): (p.rank, p.count, p.wilds)
                   for p in legal}
        wilds_recovered = False
        pass_recovered = False

        for token in intent.actions:
            if platform == "slack":
                block = sl._actions_to_blocks(intent.text, (token,))
                verb, args = sl._parse_action(block[1]["elements"][0])
            else:
                one = ViewIntent(kind="prompt_with_actions",
                                 audience=Audience.PRIVATE, channel_id="C",
                                 recipient_id="U", text=intent.text,
                                 actions=(token,), game_version=1)
                context = (mm._actions_to_attachments(
                one, _MM_SECRET, _MM_PUBLIC_BASE_URL)[0]
                           ["actions"][0]["integration"]["context"])
                verb, args = mm._parse_context(context)

            assert commands.resolve_handler(verb) is not None, (
                f"rendered {token!r} -> verb {verb!r}, which no handler serves")

            if verb == "play":
                recovered = (int(args["rank"]), int(args["count"]),
                             int(args.get("wilds", 0)))
                assert recovered == expected[token], (
                    f"{platform}: {token!r} recovered as {recovered}, but that "
                    f"token encodes {expected[token]} — membership in the legal "
                    f"set cannot see a parser that returns some OTHER legal play")
                if recovered[2] > 0:
                    wilds_recovered = True
            if verb == "pick":
                assert int(args["rank"]) == int(presentation.action_parts(token)[1]), (
                    f"{platform}: {token!r} recovered rank {args['rank']}, which "
                    f"is not the rank the token encodes")
            if verb == "pass":
                pass_recovered = True

        if pile:
            # The regression this closed-pile render exists to catch: a bare
            # "pass" token is only ever produced when `can_pass` is true, and
            # this is the one iteration where it is. If a future change to
            # `render_turn_prompt` stopped emitting it, or a future change to
            # either adapter's parser stopped recovering it as verb "pass",
            # this must fail rather than let the coverage quietly vanish.
            assert pass_recovered, (
                f"{platform}: a closed-pile prompt must render a bare 'pass' "
                f"token that round-trips to verb 'pass' on both platforms; "
                f"got {intent.actions!r}")

        if hand is wild:
            # The regression this hand exists to catch: the play token's
            # third field (":{wilds}") is never emitted or parsed unless a
            # hand actually holds the wild rank. If a future fixture change
            # stops producing a wilds play, this must fail loudly rather
            # than let the coverage quietly vanish.
            assert wilds_recovered, (
                f"{platform}: the wild-bearing hand produced no play token "
                f"whose recovered wilds field was > 0 — the ':{{wilds}}' "
                f"tail went unexercised")


@pytest.mark.parametrize("platform", PLATFORMS)
def test_revolution_prompt_buttons_round_trip(platform: object) -> None:
    """Every button the REVOLUTION prompt renders parses back to a verb the
    router registers, on both platforms.

    The same generator-to-parser round trip
    `test_platform_fixtures_round_trip` runs over the turn prompt, applied to
    the other prompt that carries controls. Both adapters' parsers are
    allowlists that RAISE on an unrecognized action, so a token whose verb they
    were never taught is not a cosmetic mismatch — the click is refused with an
    exception and the player's declaration is silently lost
    (req~q.compatibility~1)."""
    from dalmuti4 import commands
    from dalmuti4.contracts import GameView, Surface

    view = GameView(game_id="G1", game_version=1, audience_id="p0",
                    surface=Surface.TURN_PROMPT)
    intent = presentation.render_revolution_prompt(view, {13: 2})
    assert len(intent.actions) == 2, (
        "GD-023's optionality is part of the rule, so both choices must be "
        f"offered; got {intent.actions!r}")
    assert len(intent.actions) <= presentation.MAX_PROMPT_ACTIONS

    recovered = []
    for token in intent.actions:
        if platform == "slack":
            block = sl._actions_to_blocks(intent.text, (token,))
            verb, args = sl._parse_action(block[1]["elements"][0])
        else:
            one = ViewIntent(kind="prompt_with_actions",
                             audience=Audience.PRIVATE, channel_id="C",
                             recipient_id="U", text=intent.text,
                             actions=(token,), game_version=1)
            context = (mm._actions_to_attachments(
                one, _MM_SECRET, _MM_PUBLIC_BASE_URL)[0]
                       ["actions"][0]["integration"]["context"])
            verb, args = mm._parse_context(context)
        assert commands.resolve_handler(verb) is not None, (
            f"rendered {token!r} -> verb {verb!r}, which no handler serves")
        assert args == {}, (
            f"{platform}: a revolution button carries no value, so it must "
            f"recover no args; got {args!r}")
        # The label a player actually reads is not the machine token, and it
        # must be the EXPLICIT revolution label, not the generic
        # `verb.capitalize()` fallback every other bare verb falls through to
        # (that fallback also differs from the token, so `label != token`
        # alone survives deleting the explicit labels entirely).
        label = presentation.action_label(token)
        assert label != token
        assert label != verb.capitalize(), (
            f"{platform}: {token!r} fell through to the generic "
            f"verb.capitalize() fallback, so the explicit revolution labels "
            f"could be deleted without failing this gate")
        recovered.append(verb)

    assert recovered == list(presentation.REVOLUTION_ACTIONS), (
        f"{platform}: the two buttons must recover IN ORDER as "
        f"{list(presentation.REVOLUTION_ACTIONS)} — sorting the recovered "
        f"verbs erases the pairing, so swapping them passes; got {recovered!r}")

    # The behaviour this gate's docstring singles out as the reason the
    # requirement matters: both parsers are allowlists that RAISE on an
    # unrecognized action. Neither raise line had ever executed, in the
    # traced run or from any call site in the suite.
    if platform == "slack":
        with pytest.raises(ValueError):
            sl._parse_action({"action_id": "not_a_verb", "value": ""})
    else:
        with pytest.raises(ValueError):
            mm._parse_context({"action": "not_a_verb", "value": ""})


def test_slack_button_omits_empty_value_key() -> None:
    """A bare-verb button goes on the Slack wire with NO `value` key at all,
    while a valued button still carries its value.

    Block Kit documents a button's `value` as an OPTIONAL string; absent is
    valid, `""` is not, and Slack's block validator answers `invalid_blocks`
    where it expects a non-empty one. This repo cannot observe that rejection —
    every test injects a fake transport in place of `_default_http_post`, so
    Slack's schema validation is never exercised anywhere in the suite. The
    dict the adapter builds is therefore the only surface on which the wire
    contract can be asserted here, which is why this test pins the whole
    element rather than probing one key (req~q.compatibility~1).

    What the rejection would cost, if it were reintroduced: the revolution
    prompt is delivered by `chat.postEphemeral`, so `invalid_blocks` makes
    `_call` return `DeliveryResult(delivered=False, …)`, `http_api` bumps
    `platform_api_failures`, and the holder is NEVER asked. The board reads
    `Turn: nobody`, the engine refuses every play while the window is open, and
    the table sits until the scheduler's auto-decline fires — silently, on the
    default `ENABLED_PLATFORMS`.

    The counter bump is `http_api`'s, NOT `pacing.record_delivery_failure`'s —
    this docstring used to name the latter, which has no caller in `src/` at
    all. See that function's docstring: it is unwired by design."""
    revolution = sl._actions_to_blocks("prompt", presentation.REVOLUTION_ACTIONS)
    assert revolution[1]["elements"] == [
        {"type": "button",
         "text": {"type": "plain_text", "text": "Call a revolution"},
         "action_id": "declare_revolution"},
        {"type": "button",
         "text": {"type": "plain_text",
                  "text": "Decline — play the exchange as dealt"},
         "action_id": "decline_revolution"},
    ], ("both revolution buttons must reach Slack without a `value` key; an "
        f"empty one is what Slack rejects. Got {revolution[1]['elements']!r}")

    # `pass` is the third bare verb, and the same rule governs it.
    bare = sl._actions_to_blocks("prompt", ("pass",))[1]["elements"][0]
    assert "value" not in bare, f"a bare `pass` must carry no value; got {bare!r}"

    # The other half of the contract: dropping the key must not drop a REAL
    # value, or every play button would stop naming the set it plays.
    valued = sl._actions_to_blocks("prompt", ("play 5:2:1", "pick 7"))[1]["elements"]
    assert valued == [
        {"type": "button",
         "text": {"type": "plain_text", "text": "Play 2×rank 5 +1 wild"},
         "action_id": "play:5:2:1", "value": "5:2:1"},
        {"type": "button",
         "text": {"type": "plain_text", "text": "Pick rank 7"},
         "action_id": "pick:7", "value": "7"},
    ], f"a valued button must still carry its value; got {valued!r}"

    # And the verbs still parse back — omitting the key changes the wire shape,
    # not the round trip, because `_parse_action` reads `action_id` for all three.
    for element in [*revolution[1]["elements"], bare, *valued]:
        sl._parse_action(element)


def test_picked_rank_prompt_never_degrades_to_another_picker() -> None:
    """The picker's second step always offers play buttons, so a rank with
    many counts cannot loop the player back to a rank picker."""
    from dalmuti4.contracts import GameView, Surface
    from dalmuti4.engine.validation import Pile, enumerate_legal_plays

    view = GameView(game_id="G1", game_version=1, audience_id="p0",
                    surface=Surface.TURN_PROMPT)
    hand = {12: 12}                      # 12 counts of one rank, well over the budget
    legal = enumerate_legal_plays(
        Variant.GREAT_DALMUTI, hand,
        Pile(is_open=True, rank=0, count=0, played_by_seat=-1), 0)

    intent = presentation.render_turn_prompt(view, hand, legal, pile={},
                                             picked_rank=12)
    assert intent.actions
    assert all(presentation.action_parts(t)[0] == "play" for t in intent.actions)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_redelivered_event_is_idempotent(platform: object) -> None:
    """The same platform event id delivered twice applies the command once.

    Relocated from test_engine_facade.py's
    `test_round_completion_folds_standings_exactly_once` (Task 25's
    Correction 3 / decisions.md D-010 and rfi.md R-004). The redelivered
    command here is byte-identical, including `event_id`, to the one already
    applied - exactly the "platform retried the same event" shape this gate
    exists to check.

    Points use GD-048's optional scoring formula (decisions.md D-014): at 2
    seats the seat that goes out first scores 1, the seat left holding
    cards scores 0.
    """
    state = two_seat_state()
    deliver = command(str(platform), "play", seat="0", rank="5", count="1")

    ended = g.apply_command(state, deliver)
    assert ended.rejection is None
    standings = {s["player_id"]: s for s in ended.state["standings"]}  # type: ignore[index]
    assert standings["p0"] == {
        "player_id": "p0", "rounds_played": 1, "finishes": [1], "points": 1}
    assert standings["p1"] == {
        "player_id": "p1", "rounds_played": 1, "finishes": [2], "points": 0}

    redelivered = g.apply_command(ended.state, deliver)

    assert redelivered.rejection is not None, (
        "the round is already over, so replaying the same event must be "
        "refused, not re-applied"
    )
    # Rejection guarantees apply_command hands back the exact pre-redelivery
    # state object (see EngineResult's docstring); asserting that identity
    # is what actually proves "applied once" - re-checking the standings
    # dict's individual fields again would only restate the numbers already
    # pinned above, since a rejection can never produce a distinct state to
    # begin with.
    assert redelivered.state is ended.state, (
        "a redelivered, already-processed event must return the same state "
        "object - proof the round was not folded into standings twice"
    )


def test_route_redelivered_event_is_idempotent() -> None:
    """A command whose event_id already has a receipt replays the recorded
    outcome and applies nothing.

    This is the router-level companion to the engine-level, per-platform
    `test_redelivered_event_is_idempotent` above: it verifies `route()`'s
    receipt short-circuit (D-010) — a prior receipt means route loads no
    state, commits nothing, and records no second receipt. Not parametrized:
    it exercises one branch of route(), not the per-platform engine contract.
    """
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameCommand
    from dalmuti4.store import EventReceipt

    class ReceiptedRepo:
        """The event was already processed: find_event_receipt returns a
        receipt, so route() must not load, commit, or record anything more."""

        def find_event_receipt(self, platform: str, event_id: str):
            return EventReceipt(platform, event_id, "G1", "accepted", "")

        def load_by_channel(self, channel_id: str):
            raise AssertionError("a replay must not load game state")

        def commit_game(self, record, expected_version):
            raise AssertionError("a replay must not commit")

        def record_event_receipt(self, receipt) -> None:
            raise AssertionError("a replay must not record a second receipt")

        def write_audit(self, event) -> None:
            raise AssertionError("a replay applies — and audits — nothing")

        def transaction(self):
            import contextlib
            return contextlib.nullcontext()

    c.bind_repository(ReceiptedRepo())  # type: ignore[arg-type]
    dispatch = c.route(
        GameCommand(game_id="G1", channel_id="C1", actor_id="p0", verb="play",
                    args={"seat": "0", "rank": "5", "count": "1"},
                    event_id="E-dup", platform="slack"))
    assert dispatch.denial is None
    assert dispatch.views == ()


@pytest.mark.parametrize("platform", PLATFORMS)
def test_stale_auto_pass_after_round_done_does_not_redouble_standings(
        platform: object) -> None:
    """`apply_auto_pass` absorbs a stall timer that fires after the round
    has already ended (TrickOutcome.trick_ended is False, not a rejection).
    apply_command must not mistake that absorbed outcome for a fresh
    round-ending transition and re-fold the same finish order into
    standings a second time.

    Relocated from test_engine_facade.py, unchanged (Task 25's Correction 3
    / decisions.md D-010 and rfi.md R-004): unlike the redelivered-play
    scenario above, this reaches apply_command's standings-fold guard via a
    non-rejected outcome (`rejection is None`, `trick_ended is False`), so it
    is a genuinely distinct regression check, not a restatement of the same
    path.
    """
    state = two_seat_state()
    ended = g.apply_command(
        state, command(str(platform), "play", seat="0", rank="5", count="1"))
    assert ended.state["trick_state"] == "round_done"
    standings_before = {s["player_id"]: dict(s)
                        for s in ended.state["standings"]}  # type: ignore[index]

    stale = g.apply_command(
        ended.state, command(str(platform), "auto_pass", seat="1"))

    assert stale.rejection is None, (
        "a stall timer firing after the round already ended is absorbed, "
        "not rejected (trick.py's own documented behavior)"
    )
    standings_after = {s["player_id"]: dict(s)
                       for s in stale.state["standings"]}  # type: ignore[index]
    assert standings_after == standings_before, (
        "a stale, already-absorbed auto_pass must never change recorded "
        "standings for a round that already completed"
    )
