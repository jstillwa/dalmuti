"""Gate for dom.dalmuti4.rendering.

Verify method: projection and leak assertions.
Skeletal by design at Phase 6: each function names the invariant it
will enforce once the node's body is filled.

# oft: test -> req~dom.dalmuti4.rendering~1
"""

from __future__ import annotations

import pytest

from conftest import SURFACES
from dalmuti4.contracts import Audience, GameView, PlayProposal, Surface, Variant, ViewIntent
from dalmuti4 import presentation as p


def _public_state() -> dict[str, object]:
    return {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1"],
        "current_seat": 0,
        "pile": {"is_open": True, "rank": 0, "count": 0},
        "finish_order": [],
        "cards_remaining": {"0": 3, "1": 3},
    }


def _full_state() -> dict[str, object]:
    state = _public_state()
    state["hands"] = {"0": {"5": 1, "9": 2}, "1": {"6": 1, "9": 2}}
    return state


def _view(surface: str, audience_id: str = "p0") -> GameView:
    return GameView(game_id="G1", game_version=3, audience_id=audience_id,
                    surface=Surface(surface))


@pytest.mark.parametrize("surface", SURFACES)
def test_public_intents_contain_no_hidden_cards(surface: object) -> None:
    """Public intents are built from the public projection only and contain
    no card identities.
    """
    if surface in ("hand", "turn_prompt"):
        pytest.skip("covered by test_private_surfaces_are_never_public")
    view = _view(str(surface))
    if surface == "board":
        intent = p.render_board(view, _public_state())
    else:
        intent = p.render_announcement(view, _public_state(), "seat 0 played")
    assert intent.audience is Audience.PUBLIC
    assert p.contains_hidden_cards(intent, _full_state()) is False
    # Positive control: a real card-rank identity dumped into public text IS caught.
    leaky = ViewIntent(
        kind=intent.kind, audience=Audience.PUBLIC, channel_id=intent.channel_id,
        recipient_id=None, text=intent.text + " seat 0 cards: 5, 9",
        actions=(), game_version=intent.game_version,
    )
    assert p.contains_hidden_cards(leaky, _full_state()) is True


def test_private_surfaces_are_never_public() -> None:
    """Hand and turn-prompt intents always carry a private audience and a
    recipient.
    """
    assert p.audience_of(_view("hand")) is Audience.PRIVATE
    assert p.audience_of(_view("turn_prompt")) is Audience.PRIVATE
    assert p.audience_of(_view("recap")) is Audience.PRIVATE
    assert p.audience_of(_view("board")) is Audience.PUBLIC
    assert p.audience_of(_view("announcement")) is Audience.PUBLIC
    assert p.surface_of(_view("hand")) is Surface.HAND


def test_render_carries_the_version_it_was_built_from() -> None:
    """Every intent carries its source game version so staleness is
    detectable.
    """
    intent = p.render_board(_view("board"), _public_state())
    assert intent.game_version == 3
    ann = p.render_announcement(_view("announcement"), _public_state(), "hi")
    assert ann.game_version == 3


def test_hand_and_prompt_are_private_with_recipient() -> None:
    hand = {5: 1, 9: 2}
    hi = p.render_hand(_view("hand"), hand)
    assert hi.audience is Audience.PRIVATE
    assert hi.recipient_id == "p0"
    plays = (PlayProposal(Variant.GREAT_DALMUTI, 0, 5, 1, 0),)
    prompt = p.render_turn_prompt(_view("turn_prompt"), hand, plays)
    assert prompt.audience is Audience.PRIVATE
    assert prompt.recipient_id == "p0"
    assert len(prompt.actions) >= 1


def test_prompt_becomes_a_picker_past_the_action_limit() -> None:
    hand = {r: 1 for r in range(1, 10)}
    many = tuple(PlayProposal(Variant.GREAT_DALMUTI, 0, r, 1, 0)
                 for r in range(1, 1 + p.MAX_PROMPT_ACTIONS + 3))
    prompt = p.render_turn_prompt(_view("turn_prompt"), hand, many)
    assert len(prompt.actions) <= p.MAX_PROMPT_ACTIONS, (
        "over the limit the prompt degrades to a picker, not a truncated list"
    )
    # It is a rank-PICKER (not a truncated play list): actions are rank picks
    # and the prompt text invites picking a rank.
    assert all(a.startswith("pick ") for a in prompt.actions)
    assert "pick a rank" in prompt.text.lower()


def test_is_stale_discards_an_older_render() -> None:
    intent = p.render_board(_view("board"), _public_state())  # version 3
    assert p.is_stale(intent, stored_version=5) is True
    assert p.is_stale(intent, stored_version=3) is False
    assert p.is_stale(intent, stored_version=2) is False


def test_oversized_intent_degrades_within_budget() -> None:
    big = ViewIntent("board", Audience.PUBLIC, "C1", None,
                     "x" * (p.MAX_MESSAGE_CHARS + 500), (), 3)
    compact = p.compact_if_oversized(big)
    assert len(compact.text) <= p.MAX_MESSAGE_CHARS
    small = ViewIntent("board", Audience.PUBLIC, "C1", None, "short", (), 3)
    assert p.compact_if_oversized(small) is small


def test_plain_text_and_redaction() -> None:
    intent = p.render_board(_view("board"), _public_state())
    assert isinstance(p.as_plain_text(intent), str)
    assert p.as_plain_text(intent)  # non-empty
    redacted = p.redact({"hands": {"0": {"5": 1}}, "current_seat": 0})
    assert "hands" not in redacted
    assert redacted["current_seat"] == 0


def test_action_tokens_round_trip_through_parts_and_label() -> None:
    """Every token the play-token generator emits survives
    `_play_token -> action_parts -> action_label` as the SAME play.

    The prior version of this test asserted eight hand-built literals against
    each function independently: `_play_token` was never called and
    `action_parts`' output was never fed onward, so a generator/parser
    disagreement could not fail it (req~q.compatibility~1)."""
    plays = (
        PlayProposal(Variant.GREAT_DALMUTI, 0, 5, 1, 0),
        PlayProposal(Variant.GREAT_DALMUTI, 0, 5, 2, 0),
        PlayProposal(Variant.GREAT_DALMUTI, 0, 5, 2, 1),
    )
    for play in plays:
        token = p._play_token(play)
        verb, payload = p.action_parts(token)
        assert verb == "play", f"{token!r} left the play branch as {verb!r}"
        fields = [int(f) for f in payload.split(":")]
        rank, count = fields[0], fields[1]
        wilds = fields[2] if len(fields) > 2 else 0
        assert (rank, count, wilds) == (play.rank, play.count, play.wilds), (
            f"{token!r} recovered as {(rank, count, wilds)}, not "
            f"{(play.rank, play.count, play.wilds)}")
        label = p.action_label(token)
        assert label != token, "the label a player reads is not the token"
        assert str(play.rank) in label and str(play.count) in label, (
            f"the label {label!r} must name the rank and count the token "
            f"encodes, or a mis-generated token reads as correct")


def test_bare_verb_token_parses_and_labels_correctly() -> None:
    """`pass` is a bare-verb wire-contract literal owned by callers outside
    this module (`commands.py`'s `HandlerSpec`, the platform adapters) --
    there is no generator in `presentation.py` that emits it, since
    `_play_token` only ever emits "play ..." tokens. It cannot be reached by
    composing through `_play_token`, so it is pinned directly, as the
    round-trip test's predecessor did before being rewritten to compose the
    `play` case (req~q.compatibility~1)."""
    assert p.action_parts("pass") == ("pass", "")
    assert p.action_label("pass") == "Pass"


def test_render_rules_carries_an_oversized_digest_verbatim() -> None:
    """The rules digest is exempt from MAX_MESSAGE_CHARS, in full, not just
    within some slack margin: it has no actions, so it is delivered as plain
    text rather than as a section block, and the budget written for the
    interactive surfaces (board, prompts) does not apply here (decision,
    2026-07-31).

    A vendored digest runs to ~24 KB against the 3,000-char budget that
    governs those OTHER surfaces. An earlier draft of this task routed
    render_rules through `compact_if_oversized`, which truncated delivery to
    ~12% of the digest, cut mid-clause -- this pins the regression that would
    be, asserting the FULL length survives rather than merely `<=` a bound
    that would also pass on a truncated result."""
    view = _view("rules", audience_id="u0")
    oversized = "x" * (p.MAX_MESSAGE_CHARS + 5000)
    intent = p.render_rules(view, oversized)
    assert intent.text == oversized, (
        "an oversized digest must survive verbatim -- render_rules is exempt "
        "from MAX_MESSAGE_CHARS, not merely bounded close to it")
    assert intent.audience is Audience.PRIVATE
    assert intent.recipient_id == "u0"
    assert intent.actions == ()

    short = p.render_rules(view, "the short digest")
    assert short.text == "the short digest", (
        "a digest within budget is carried verbatim, not reformatted")


def test_turn_prompt_shows_the_pile_and_legal_plays() -> None:
    """The prompt names the pile to beat and offers each legal play as an action
    token carrying its rank:count (feat.pacing acceptance)."""
    hand = {5: 2, 9: 1}
    plays = (PlayProposal(Variant.GREAT_DALMUTI, 0, 5, 2, 0),)
    pile = {"is_open": False, "rank": 9, "count": 2}
    prompt = p.render_turn_prompt(_view("turn_prompt"), hand, plays, pile=pile)
    # The pile is shown as the CARDS on the table, in the same shape as the
    # hand below it, so a player compares like with like rather than
    # translating "2×rank 9" into the `9 9` they are hunting for in their own
    # cards.
    assert "9 9" in prompt.text, (
        f"the pile to beat must be shown as its cards; got {prompt.text!r}")
    # The legal play as a machine token, plus the pass every following seat may
    # always make. `pass` is not decoration: without it a seat with no legal
    # reply gets an empty prompt and the table deadlocks until the stall timer
    # (see test_a_following_seat_can_always_pass_from_its_prompt).
    assert prompt.actions == ("play 5:2", "pass")


def test_turn_prompt_open_pile_reads_as_lead() -> None:
    hand = {5: 1}
    plays = (PlayProposal(Variant.GREAT_DALMUTI, 0, 5, 1, 0),)
    prompt = p.render_turn_prompt(_view("turn_prompt"), hand, plays, pile=None)
    assert "lead" in prompt.text.lower()
    assert prompt.actions == ("play 5:1",)


def test_render_rules_is_private_and_carries_digest() -> None:
    """The rules digest view is private and requester-addressed, and carries
    the vendored digest text verbatim, with no actions -- a rules request is
    read-only. This is the guard against a rules digest leaking publicly
    into the channel instead of being DM'd to the requester.
    """
    view = _view("rules", audience_id="U7")
    intent = p.render_rules(view, "### GD-028 | taxation\nThe Greater Dalmuti ...")
    assert intent.audience is Audience.PRIVATE
    assert intent.recipient_id == "U7"
    assert "GD-028" in intent.text
    assert intent.actions == ()


def test_rules_surface_is_private_in_audience_of() -> None:
    """audience_of(RULES) is PRIVATE, asserted directly (not only by
    coverage-by-implication from the renderer test above) -- this is the
    exact check the public-leak gate depends on for the new surface.
    """
    assert p.audience_of(_view("rules")) is Audience.PRIVATE


def test_recap_surface_is_private_in_audience_of() -> None:
    """The recap window names every seat's cards — the one surface that must
    never fall through to the public default a new member of `Surface`
    otherwise gets. Asserted directly, on the same precedent as RULES.
    """
    assert p.audience_of(_view("recap")) is Audience.PRIVATE


def test_a_following_seat_can_always_pass_from_its_prompt() -> None:
    """Mid-trick, the prompt always offers Pass — including with no legal play.

    Found by playing a real game. Seat 2 led a lone rank 1, which nothing in
    the deck beats, so the next seat's prompt rendered "Pile to beat: 1x rank
    1 / Your turn:" with an EMPTY action list. The player was told it was their
    turn and handed nothing to click, and the table sat until the 48h stall
    auto-pass -- from a completely ordinary play.

    No prompt has ever carried a pass button: `render_turn_prompt` emits only
    play tokens or picker tokens, so passing has always required typing
    `/dalmuti pass`, which req~q.usability~1's "at most two interactions" does
    not contemplate and a button-driven game cannot do at all.

    Leading is the exception and is asserted below: an OPEN pile cannot be
    passed on (GD-029 gives pass as a reply to a set on the table), so offering
    the button there would be offering a move the engine must refuse -- the
    same defect K-11(b) fixed for off-turn prompts.
    """
    from dalmuti4 import presentation
    from dalmuti4.contracts import GameView, Surface
    from dalmuti4.engine.validation import Pile, enumerate_legal_plays

    view = GameView(game_id="G1", game_version=1, audience_id="p0",
                    surface=Surface.TURN_PROMPT)
    live = {"is_open": False, "rank": 1, "count": 1, "played_by_seat": 1}

    # 1) No legal play at all -- the exact state the real game deadlocked in.
    stuck = {5: 2, 9: 1}
    legal = enumerate_legal_plays(
        Variant.GREAT_DALMUTI, stuck,
        Pile(is_open=False, rank=1, count=1, played_by_seat=1), 0)
    assert legal == (), "nothing beats a lone rank 1; that is the premise"
    prompt = presentation.render_turn_prompt(view, stuck, legal, pile=live)
    assert prompt.actions == ("pass",), (
        f"a seat with no legal reply must still be able to pass; got "
        f"{prompt.actions!r} -- an empty prompt is a deadlock")

    # 2) With legal plays, pass is offered ALONGSIDE them, never instead.
    hand = {3: 1, 5: 2}
    legal = enumerate_legal_plays(
        Variant.GREAT_DALMUTI, hand,
        Pile(is_open=False, rank=8, count=1, played_by_seat=1), 0)
    assert legal, "this hand must have a legal reply for the case to mean anything"
    prompt = presentation.render_turn_prompt(view, hand, legal, pile=live)
    assert prompt.actions[-1] == "pass", (
        f"pass is the last control, after the plays; got {prompt.actions!r}")
    assert len([a for a in prompt.actions if a.startswith("play")]) == len(legal)

    # 3) Leading: an open pile cannot be passed on, so no button is offered.
    open_pile = {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1}
    legal = enumerate_legal_plays(
        Variant.GREAT_DALMUTI, hand,
        Pile(is_open=True, rank=0, count=0, played_by_seat=-1), 0)
    prompt = presentation.render_turn_prompt(view, hand, legal, pile=open_pile)
    assert "pass" not in prompt.actions, (
        f"a leading seat must not be offered a pass the engine would refuse; "
        f"got {prompt.actions!r}")


def test_the_turn_prompt_shows_the_hand_it_is_asking_you_to_play_from() -> None:
    """A turn prompt names your cards, not only your legal plays.

    Reported from a live playtest: "in none of the messages do I see my hand".
    The prompt showed the pile and offered legal plays as buttons, but never
    the hand itself — so a player was asked to choose without being shown what
    they held. Worse in the two degraded shapes: the rank picker lists ranks
    with no counts, and a seat with no legal reply saw nothing about its cards
    at all.

    `/dalmuti hand` existed, but needing to type it in a button-driven game is
    the friction the buttons exist to remove.

    Private surface, so showing the hand leaks nothing: `render_hand` already
    prints exactly this on the same audience, and the leak gate checks PUBLIC
    intents only.
    """
    from dalmuti4 import presentation as pr
    from dalmuti4.contracts import GameView, Surface
    from dalmuti4.engine.validation import Pile, enumerate_legal_plays

    view = GameView(game_id="G1", game_version=1, audience_id="p0",
                    surface=Surface.TURN_PROMPT)
    live = {"is_open": False, "rank": 1, "count": 1, "played_by_seat": 1}

    # 1) No legal reply — the case that showed the least and needed it most.
    stuck = {5: 2, 9: 1}
    legal = enumerate_legal_plays(
        Variant.GREAT_DALMUTI, stuck,
        Pile(is_open=False, rank=1, count=1, played_by_seat=1), 0)
    assert legal == ()
    text = pr.render_turn_prompt(view, stuck, legal, pile=live).text
    assert "5 5 · 9" in text, (
        f"a seat that can only pass must still be shown its hand; got {text!r}")

    # 2) The picker: ranks alone are not enough, the counts must be visible.
    big = {12: 4, 11: 3, 10: 2, 9: 2, 8: 1, 7: 1, 5: 1}
    legal = enumerate_legal_plays(
        Variant.GREAT_DALMUTI, big,
        Pile(is_open=True, rank=0, count=0, played_by_seat=-1), 0)
    assert len(legal) > pr.MAX_PROMPT_ACTIONS, "this hand must degrade to a picker"
    text = pr.render_turn_prompt(view, big, legal, pile=None).text
    assert "12 12 12 12" in text, (
        f"the picker must show the hand too — and as CARDS, since the picker "
        f"itself only lists ranks; got {text!r}")

    # 3) The ordinary play-button shape shows it as well.
    small = {5: 2}
    legal = enumerate_legal_plays(
        Variant.GREAT_DALMUTI, small,
        Pile(is_open=True, rank=0, count=0, played_by_seat=-1), 0)
    assert "5 5" in pr.render_turn_prompt(view, small, legal, pile=None).text


def test_the_turn_prompt_is_self_sufficient_about_the_table() -> None:
    """The prompt names who is left and how many cards they hold.

    Reported from a live playtest: "you have to bounce back and forth between
    the channel and your dms to see what the last card played was and then to
    make your action." The prompt already named the pile and (now) the hand;
    what was missing was the table — so a player still had to leave the DM to
    see who was still in and how close anyone was to going out.

    Keeping the prompt in a DM (D-020) is what makes it survive a reload; this
    is what removes the reason to leave it. `cards_remaining` is PUBLIC
    information — it is on the board already — so naming it here leaks
    nothing, and the recipient is marked so a player can find themselves.

    The roster itself is the BOARD's (`presentation.seats_block`), which is
    what keeps the two surfaces saying the same thing; that mirroring is
    asserted as an equality in tests/test_prompt_mirrors_board.py.
    """
    from dalmuti4 import presentation as pr
    from dalmuti4.contracts import GameView, Surface

    view = GameView(game_id="G1", game_version=1, audience_id="bob",
                    surface=Surface.TURN_PROMPT)
    table = {"seats": ["alice", "bob", "carol"],
             "cards_remaining": {"0": 3, "1": 2, "2": 0}}
    text = pr.render_turn_prompt(
        view, {5: 2}, (), pile={"is_open": False, "rank": 1, "count": 1},
        table=table).text

    assert "1. alice (0 pts) — 3 cards" in text and "3. carol (0 pts) — finished" in text, (
        f"the prompt must name the other seats, in the board's own numbered "
        f"rows and vocabulary — a seat on zero has LEFT the round, which is "
        f"the fact worth reading; got {text!r}")
    assert "2. you (0 pts) — 2 cards" in text, (
        f"the recipient must be findable in the list, in the second person; "
        f"got {text!r}")
    assert "bob" not in text, (
        f"the recipient reads as themselves, not as their own name; got "
        f"{text!r}")

    # Absent table (a caller that has no projection) degrades silently rather
    # than raising or printing a placeholder — the same rule the board follows.
    plain = pr.render_turn_prompt(view, {5: 2}, (),
                                  pile={"is_open": False, "rank": 1,
                                        "count": 1}).text
    assert "alice" not in plain and "None" not in plain


def test_the_prompt_names_what_happened_since_your_last_turn() -> None:
    """A returning player sees the table's moves, not just its end state.

    The prompt names the pile, which says what to beat but not how the
    table got there; the recap DM carries the record — its own surface,
    delivered beside the prompt. That gap is what makes auto-pass unsafe to
    ship alone: a player can return to find several seats have acted with
    no record of what they did.

    Cards are rendered in the same inline shape as the hand, so the recap,
    the pile and the hand all read alike.
    """
    from types import SimpleNamespace

    from dalmuti4 import presentation as pr
    from dalmuti4.contracts import GameView, Surface

    view = GameView(game_id="G1", game_version=1, audience_id="dave",
                    surface=Surface.RECAP)
    table = {"seats": ["alice", "bob", "carol", "dave"],
             "cards_remaining": {"0": 3, "1": 2, "2": 0, "3": 4}}
    recent = (
        SimpleNamespace(seat_index=1, action="play", rank=7, count=2),
        SimpleNamespace(seat_index=2, action="pass", rank=None, count=0),
    )
    text = pr.render_recap(view, recent, table, recipient="dave").text

    assert "What you missed:" in text
    assert "bob" in text and "7 7" in text, (
        f"a play must name the seat and its CARDS; got {text!r}")
    assert "carol passed" in text, f"a pass must say so; got {text!r}"

    # Nothing missed -> no recap DM at all, rather than an empty heading
    # (the skip-on-empty premise of the separate surface).
    quiet = pr.render_recap(view, (), table, recipient="dave").text
    assert quiet == ""


def test_taxation_prompt_offers_the_variants_weakest_ranks_first() -> None:
    """The taxation picker puts the seat's WEAKEST cards under the easiest
    click, where "weakest" is the VARIANT'S, never this file's.

    Great Dalmuti: low is strong (GD-028), so weakest = the high numbers,
    descending. President: high is strong (PR-023), so weakest = the low
    numbers, ascending. A hardcoded direction offered the President their
    BEST cards under the easiest click — exactly the trap the ordering
    exists to prevent, inverted by the variant it never asked about.
    """
    view = _view("turn_prompt")

    gd = p.render_taxation_prompt(
        view, {1: 1, 5: 2, 9: 1, 12: 3}, 2, Variant.GREAT_DALMUTI)
    assert gd.actions == ("tax 12", "tax 9", "tax 5", "tax 1"), (
        f"Great Dalmuti weakest-first is DESCENDING rank; got {gd.actions!r}")

    pr = p.render_taxation_prompt(
        view, {3: 2, 7: 1, 10: 2, 15: 1}, 2, Variant.PRESIDENT)
    assert pr.actions == ("tax 3", "tax 7", "tax 10", "tax 15"), (
        f"President weakest-first is ASCENDING rank; got {pr.actions!r}")


def test_taxation_prompt_overflow_drops_the_variants_strongest_ranks() -> None:
    """Past MAX_PROMPT_ACTIONS the buttons keep the weakest ranks and drop the
    strongest — per variant. Great Dalmuti's strongest is rank 1; President's is
    15. The overflow line says "weakest", which is only true once the sort
    agrees with the variant."""
    view = _view("turn_prompt")

    gd_hand = {r: 1 for r in (1, 2, 3, 4, 5, 11, 12)}
    gd = p.render_taxation_prompt(view, gd_hand, 1, Variant.GREAT_DALMUTI)
    assert len(gd.actions) == p.MAX_PROMPT_ACTIONS
    assert "tax 1" not in gd.actions and "tax 12" in gd.actions
    assert "weakest" in gd.text

    pr_hand = {r: 1 for r in (3, 4, 5, 12, 13, 14, 15)}
    pr = p.render_taxation_prompt(view, pr_hand, 1, Variant.PRESIDENT)
    assert len(pr.actions) == p.MAX_PROMPT_ACTIONS
    assert "tax 15" not in pr.actions and "tax 3" in pr.actions
    assert "weakest" in pr.text


def test_taxation_prompt_cites_the_variants_own_clause() -> None:
    """The free-choice line cites the rule in force at THIS table: GD-018 and
    the Peon in Great Dalmuti, PR-015 and the Scum in President. A President
    reading "(GD-018)" is being shown another game's rulebook."""
    view = _view("turn_prompt")
    gd = p.render_taxation_prompt(view, {12: 2}, 1, Variant.GREAT_DALMUTI)
    assert "GD-018" in gd.text and "Peon" in gd.text

    pr = p.render_taxation_prompt(view, {3: 2}, 1, Variant.PRESIDENT)
    assert "PR-015" in pr.text and "Scum" in pr.text
    assert "GD-018" not in pr.text


def test_tax_buttons_are_labeled_with_their_rank() -> None:
    """Each taxation button names the rank it sends. The fallback label was
    `verb.capitalize()` — every button on the picker read "Tax", five
    identical controls with the meaning carried only by their order, which is
    the exact failure action_label's docstring says it exists to prevent."""
    labels = [p.action_label(f"tax {rank}") for rank in (12, 3)]
    assert labels[0] != labels[1], "tax labels must be distinguishable"
    assert "12" in labels[0] and "3" in labels[1]


def test_a_held_thirteen_carries_the_wild_legend() -> None:
    """A Great Dalmuti `13` IS a Jester, but the hand renders bare numbers;
    the hand and prompt surfaces state the wild fact when a 13 is held, and
    only then — the reminder is for the holder, at the moment of choosing."""
    hand = {5: 1, 13: 2}
    held = p.render_hand(_view("hand"), hand, Variant.GREAT_DALMUTI)
    assert "`13` is a Jester — wild." in held.text
    without = p.render_hand(_view("hand"), {5: 1}, Variant.GREAT_DALMUTI)
    assert "Jester" not in without.text
    # President has no wilds; its 13 is a King.
    president = p.render_hand(_view("hand"), hand, Variant.PRESIDENT)
    assert "Jester" not in president.text

    plays = (PlayProposal(Variant.GREAT_DALMUTI, 0, 13, 1, 0),)
    prompt = p.render_turn_prompt(
        _view("turn_prompt"), hand, plays, table=_public_state()
    )
    assert "`13` is a Jester — wild." in prompt.text
