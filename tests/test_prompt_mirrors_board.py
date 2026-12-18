"""The private turn prompt is a MIRROR of the public board.

Reported from live play, twice: "you have to bounce back and forth between the
channel and your DMs". The prompt already carried the pile and the hand, and a
one-line table summary of who held how many — but the channel board carried the
numbered roster, the roles, and the pile's attribution, so the DM was still the
lesser of two views and a player still left it.

The fix is structural rather than editorial: the seat roster and the pile's
wording come from helpers BOTH surfaces call, so the two cannot drift apart by
one of them being edited. This file's central test renders board and prompt
from the SAME projection and asserts the roster lines are equal modulo the
three documented differences — which is a claim a per-surface test cannot make.

# oft: test -> req~ux.presentation~1
# oft: test -> req~q.security~1
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

from dalmuti4 import presentation as p
from dalmuti4.contracts import GameView, PlayProposal, Surface, Variant
from dalmuti4.engine import game as engine_game

_HARNESS = Path(__file__).resolve().parents[1] / "scripts" / "mm_demo_game.py"
_spec = importlib.util.spec_from_file_location("mm_demo_game", _HARNESS)
h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(h)

ME = "@jstillwa"
SEATS = ["@demo-dalmuti-1", "@demo-dalmuti-2", "@demo-dalmuti-3",
         "@demo-dalmuti-4", ME]

_GREAT_DALMUTI_ROLES = ("Greater Dalmuti", "Lesser Dalmuti", "Merchant",
                        "Lesser Peon", "Greater Peon")


def _state(*, round_number: int = 1, round_limit: int = 3,
           with_roles: bool = False,
           pile: dict[str, object] | None = None) -> dict[str, object]:
    """A five-seat game with the recipient (seat 4) to act."""
    state: dict[str, object] = {
        "variant": "great-dalmuti",
        "seats": list(SEATS),
        "hands": {"0": {"3": 8}, "1": {"4": 11}, "2": {"2": 13},
                  "3": {"10": 8},
                  "4": {"5": 2, "6": 1, "7": 2, "8": 2, "9": 1, "11": 2}},
        "trick_state": "trick_live",
        "current_seat": 4,
        "consecutive_passes": 0,
        "seats_holding_cards": [0, 1, 2, 3, 4],
        "last_seat_to_play": 3,
        "finish_order": [],
        "pile": pile if pile is not None else {
            "is_open": False, "rank": 7, "count": 1, "played_by_seat": 3},
        "round_number": round_number,
        "round_limit": round_limit,
    }
    if with_roles:
        state["roles"] = [
            {"seat_index": i, "role_name": name, "rank_in_hierarchy": i}
            for i, name in enumerate(_GREAT_DALMUTI_ROLES)]
    return state


def _view(audience: str = ME) -> GameView:
    return GameView(game_id="G1", game_version=12, audience_id=audience,
                    surface=Surface.TURN_PROMPT)


def _prompt(state: dict[str, object], *,
            legal: tuple[PlayProposal, ...] = (),
            picked_rank: int | None = None,
            trick_number: int | None = None) -> str:
    hand = {int(r): int(n) for r, n in state["hands"]["4"].items()}  # type: ignore[index]
    return p.render_turn_prompt(
        _view(), hand, legal, pile=dict(state["pile"]),  # type: ignore[arg-type]
        picked_rank=picked_rank,
        table=engine_game.public_projection(state),
        trick_number=trick_number).text


def _recap(state: dict[str, object], recent: tuple,
           trick_number: int | None = None, *, audience: str = ME) -> str:
    """The recap DM: the same window the prompt used to render inline, on
    its own surface now.

    The recap numbers tricks by bisecting the lead basis over each group's
    first row's sequence: stamp the fixture rows ascending (they carry no
    sequences of their own) and synthesize the basis so the window's
    newest group renders as Trick `trick_number`.
    """
    recent = tuple(
        type("Row", (), {k: v for k, v in {**vars(type(r)), **vars(r)}.items()
                         if not k.startswith("__")}
             | {"sequence": i + 1})()
        for i, r in enumerate(recent))
    lead_sequences = None
    if trick_number is not None:
        leads = [int(x.sequence) for x in recent if x.action == "lead"]
        pad = trick_number - len(leads)
        lead_sequences = (tuple(range(-pad, 0)) if pad > 0 else ()) + tuple(leads)
    return p.render_recap(
        GameView(game_id="G1", game_version=12, audience_id=audience,
                 surface=Surface.RECAP),
        recent, engine_game.public_projection(state), recipient=audience,
        lead_sequences=lead_sequences).text


def _board(state: dict[str, object]) -> str:
    return p.render_board(_view(), engine_game.public_projection(state)).text


_NUMBERED_ROW = re.compile(r"^\d+\. ")


def _roster(text: str) -> list[str]:
    """The seats heading and its numbered rows, lifted out of a rendering."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines)
                 if line.startswith(p.EMOJI_SEATS))
    roster = [lines[start]]
    for line in lines[start + 1:]:
        if not _NUMBERED_ROW.match(line):
            break
        roster.append(line)
    return roster


# --- the mirror itself -----------------------------------------------------


def test_the_prompts_roster_is_the_boards_roster() -> None:
    """The claim this whole change rests on, stated as an equality: board and
    prompt built from ONE projection produce the SAME roster, down to the
    heading, the numbering, the counts and the turn marker — with exactly one
    substitution, the recipient's own name for "you".

    Asserted as equality rather than by sampling fields, because drift is what
    the shared helper exists to prevent and drift is always in the field
    nobody thought to sample.
    """
    state = _state(with_roles=True, round_number=2)

    board_roster = _roster(_board(state))
    prompt_roster = _roster(_prompt(state))

    assert prompt_roster == [row.replace(ME, "you") for row in board_roster], (
        f"the prompt's roster must mirror the board's;\nboard:  "
        f"{board_roster!r}\nprompt: {prompt_roster!r}")


def test_the_recipients_row_reads_as_you_and_still_carries_the_turn_marker() -> None:
    """Two of the three documented differences, and the marker that is NOT a
    difference: the board already marks the seat to act, and the prompt's
    recipient IS that seat, so the marker comes through the shared helper
    rather than being re-invented on one side."""
    row = next(line for line in _roster(_prompt(_state()))
               if line.startswith("5. "))

    assert row.startswith("5. you (0 pts) — "), (
        f"the recipient reads as themselves, not as their own @name; got "
        f"{row!r}")
    assert row.endswith(f"{p.EMOJI_TURN} to act"), (
        f"the seat to act is marked here exactly as on the board; got {row!r}")
    assert ME not in row, f"the recipient's @name is replaced, not added to: {row!r}"


def test_the_other_seats_keep_their_names_on_both_surfaces() -> None:
    """Only the RECIPIENT is second-personed. A prompt that said "you" for
    anyone else would misattribute the table."""
    prompt = _prompt(_state())

    for seat in SEATS[:-1]:
        assert seat in prompt, f"{seat} must be named in the prompt; got {prompt!r}"
    assert prompt.count("you") >= 1


def test_a_later_round_carries_the_same_role_badges_as_the_board() -> None:
    """Roles are public — the channel is told the hierarchy at every round
    boundary — so the prompt showing them leaks nothing, and showing them is
    most of why a player opened the board at all."""
    prompt = _prompt(_state(with_roles=True, round_number=2))

    assert "👑 Greater Dalmuti" in prompt, prompt
    assert "🧹 Greater Peon" in prompt, prompt
    assert "🎴 Merchant" in prompt, prompt
    assert "with roles" in prompt, (
        f"the heading says the rows carry roles, exactly as the board's does; "
        f"got {prompt!r}")


def test_round_one_carries_no_roles_on_either_surface() -> None:
    """No hierarchy exists yet in round one (D-013). Both surfaces degrade the
    same way — rows without badges under a plain heading — rather than one of
    them printing a placeholder."""
    state = _state(round_number=1)
    prompt, board = _prompt(state), _board(state)

    assert f"{p.EMOJI_SEATS} Seats:" in prompt and "with roles" not in prompt, prompt
    assert _roster(prompt) == [row.replace(ME, "you") for row in _roster(board)]
    assert "None" not in prompt


def test_a_finished_seat_reads_as_finished_not_as_zero_cards() -> None:
    """The board's own vocabulary, inherited: a seat on zero has left the
    round, which is the fact worth reading."""
    state = _state()
    state["hands"] = {**state["hands"], "1": {}}  # type: ignore[dict-item]

    assert "2. @demo-dalmuti-2 (0 pts) — finished" in _prompt(state), _prompt(state)


# --- the pile line ---------------------------------------------------------


def test_the_pile_line_carries_the_boards_attribution_after_the_cards() -> None:
    """The third documented difference: the prompt puts the CARDS first, in the
    same inline shape as the hand below it, then the board's own wording. A
    player comparing the pile against their hand reads like against like; a
    player wondering who they are beating reads the same sentence the channel
    shows."""
    prompt = _prompt(_state())

    assert (f"{p.EMOJI_PILE_LIVE} Pile to beat: `7` — "
            f"played by @demo-dalmuti-4") in prompt, prompt
    assert (f"{p.EMOJI_PILE_LIVE} Pile to beat: 1×rank 7, "
            f"played by @demo-dalmuti-4") in _board(_state()), _board(_state())


def test_the_pile_attribution_counts_a_wild_into_the_set() -> None:
    """`engine.trick.apply_play` folds wilds into the pile's own count, so the
    pile records the size of the SET on the table. Both surfaces report that
    number, because both read the same field through the same helper — there
    is no second place for one of them to disagree."""
    state = _state(pile={"is_open": False, "rank": 7, "count": 3,
                         "played_by_seat": 3})

    assert "Pile to beat: `7 7 7` — played by @demo-dalmuti-4" \
        in _prompt(state), _prompt(state)
    assert "Pile to beat: 3×rank 7, played by @demo-dalmuti-4" in _board(state)


def test_an_open_pile_keeps_the_prompts_second_person_lead_line() -> None:
    """The one wording the two surfaces deliberately do NOT share. The board
    tells a channel what the next play may be; the prompt tells the player
    holding the lead what THEY may do, and the prompt is private, so the second
    person is available to it and is what makes it actionable."""
    state = _state(pile={"is_open": True, "rank": 0, "count": 0,
                         "played_by_seat": -1})

    assert f"{p.EMOJI_PILE_OPEN} Pile: open — you may lead any legal set." \
        in _prompt(state)
    assert f"{p.EMOJI_PILE_OPEN} Pile: open — the next play may be any legal " \
        f"set." in _board(state)


# --- header and captions ---------------------------------------------------


def test_the_header_names_the_round_and_how_many_there_are() -> None:
    """A player who cannot see the board cannot see how far along the game is,
    and the round number is what tells them whether a bad hand still matters."""
    assert _prompt(_state(round_number=2, round_limit=3)).splitlines()[0] == \
        f"{p.EMOJI_TURN} Your turn — round 2 of 3"


def test_the_header_degrades_rather_than_inventing_a_round() -> None:
    """A caller with no projection, or a game persisted before the field
    existed, gets the heading with nothing after it — never "round None of
    None", the placeholder every other renderer here refuses to print."""
    bare = p.render_turn_prompt(_view(), {5: 2}, (),
                                pile={"is_open": True}).text

    assert bare.splitlines()[0] == f"{p.EMOJI_TURN} Your turn", bare
    assert "None" not in bare, bare


def test_every_prompt_shape_still_says_your_turn() -> None:
    """Load-bearing beyond its words: the live harness classifies a DM as a
    turn prompt by this phrase (`scripts/mm_demo_game.py`), so a shape that
    lost it would drop out of the hand-conservation check silently — the
    check would simply see fewer prompts and still pass.
    """
    state = _state()
    many = tuple(PlayProposal(Variant.GREAT_DALMUTI, 4, rank, 1, 0)
                 for rank in range(1, p.MAX_PROMPT_ACTIONS + 4))
    one = (PlayProposal(Variant.GREAT_DALMUTI, 4, 5, 1, 0),)
    counts = tuple(PlayProposal(Variant.GREAT_DALMUTI, 4, 11, c, 0)
                   for c in range(1, 3))

    for label, text in (
            ("ordinary", _prompt(state, legal=one)),
            ("no legal play", _prompt(state)),
            ("rank picker", _prompt(state, legal=many)),
            ("count picker", _prompt(state, legal=counts, picked_rank=11))):
        assert "Your turn" in text, f"{label}: {text!r}"


def test_each_prompt_shape_names_what_to_do_above_its_buttons() -> None:
    """The buttons sit under a caption, and the caption is the instruction. It
    moved off the heading when the heading took the round counter, so each
    shape needs its own — and a shape that lost it would render buttons under
    the hand with nothing joining them.

    The caption is the LAST line only where no typed hint follows it; where one
    does, the caption is the line above it. Both cases are asserted, because
    "the caption is present" and "the caption is where the buttons attach" are
    different claims and only the second is the one that matters.
    """
    state = _state()
    many = tuple(PlayProposal(Variant.GREAT_DALMUTI, 4, rank, 1, 0)
                 for rank in range(1, p.MAX_PROMPT_ACTIONS + 4))
    one = (PlayProposal(Variant.GREAT_DALMUTI, 4, 5, 1, 0),)
    counts = tuple(PlayProposal(Variant.GREAT_DALMUTI, 4, 11, c, 0)
                   for c in range(1, 3))

    assert _prompt(state, legal=one).splitlines()[-2] == "Choose your play:"
    assert _prompt(state, legal=counts,
                   picked_rank=11).splitlines()[-2] == \
        "Rank 11 — choose how many:"
    # The rank picker overflows here, so its own more specific line is the
    # hint and the caption stays last.
    assert _prompt(state, legal=many).splitlines()[-1] == \
        "Pick a rank, then a count:"
    assert _prompt(state).splitlines()[-1] == \
        "Nothing in your hand beats that. You can only pass."


# --- what the prompt must not become ---------------------------------------


def test_the_prompt_is_built_from_the_public_projection_alone() -> None:
    """The structural guarantee behind every line above: the roster, the
    roles, the counts and the round all reach the prompt through
    `public_projection`, which carries no card identity but the pile's. A
    prompt fed full state could leak another seat's hand by a renderer
    forgetting a field; this one has nothing to forget."""
    projection = engine_game.public_projection(_state(with_roles=True))

    assert "hands" not in projection, projection
    assert projection["round_limit"] == 3, (
        f"the prompt's round counter needs the limit projected; got "
        f"{projection!r}")
    assert projection["cards_remaining"] == {"0": 8, "1": 11, "2": 13,
                                             "3": 8, "4": 10}


def test_the_seat_rows_do_not_parse_as_a_hand_render() -> None:
    """"8 cards" is a count, not a hand. The live harness parses DMs for hand
    renders to run its conservation check, and a seat row read as one would
    feed it another player's card COUNT as though it were this player's card
    LIST — on the surface that now prints five of them."""
    prompt = _prompt(_state())

    assert h.HAND_RE.findall(prompt) == ["5 5 · 6 · 7 7 · 8 8 · 9 · 11 11"], (
        f"exactly one hand render, and it is the recipient's own; got "
        f"{h.HAND_RE.findall(prompt)!r}")
    assert h.HAND_EMPTY_RE.search(prompt) is None, prompt
    assert h.parse_hand(prompt) == [5, 5, 6, 7, 7, 8, 8, 9, 11, 11], (
        f"the harness must still read exactly the recipient's hand; got "
        f"{h.parse_hand(prompt)!r}")


def test_the_hand_line_is_still_the_line_the_harness_looks_for() -> None:
    """Byte-identical format, asserted separately from the parse above so a
    change to either is unambiguous about which contract it broke."""
    assert "Your hand: `5 5 · 6 · 7 7 · 8 8 · 9 · 11 11`" in _prompt(_state())


def test_the_whole_prompt_renders_as_approved() -> None:
    """The approved mockup, end to end. Every other test here pins one rule;
    this one pins the result of all of them together, which is the thing a
    player actually reads. The recap is its own DM now (asserted right
    below), so the prompt's mockup ends at the pile line."""
    state = _state(round_number=1, round_limit=3)
    legal = (PlayProposal(Variant.GREAT_DALMUTI, 4, 5, 1, 0),)

    assert _prompt(state, legal=legal,
                   trick_number=2) == "\n".join([
        "▶️ Your turn — round 1 of 3",
        "🎯 Current Trick (2) to beat: `7` — played by @demo-dalmuti-4",
        "🪑 Seats:",
        "1. @demo-dalmuti-1 (0 pts) — 8 cards",
        "2. @demo-dalmuti-2 (0 pts) — 11 cards",
        "3. @demo-dalmuti-3 (0 pts) — 13 cards",
        "4. @demo-dalmuti-4 (0 pts) — 8 cards",
        f"5. you (0 pts) — 10 cards  {p.EMOJI_TURN} to act",
        "Your hand: `5 5 · 6 · 7 7 · 8 8 · 9 · 11 11`",
        "Choose your play:",
        "⌨️ Or type: `/dalmuti play <rank> <count> [wilds] G1` — works here in this DM.",
    ])


def test_the_recap_dm_renders_as_its_own_message() -> None:
    """The history the prompt used to carry inline: its own private DM,
    delivered beside the prompt, so history length never competes with the
    hand, the legend and the typed hint for the prompt's budget."""
    state = _state(round_number=1, round_limit=3)
    recent = (
        type("Row", (), {"seat_index": 0, "action": "lead", "rank": 6,
                         "count": 1})(),
        type("Row", (), {"seat_index": 1, "action": "auto_pass", "rank": None,
                         "count": 0})(),
        type("Row", (), {"seat_index": 2, "action": "lead", "rank": 8,
                         "count": 1})(),
        type("Row", (), {"seat_index": 3, "action": "play", "rank": 7,
                         "count": 1})(),
    )

    assert _recap(state, recent, trick_number=2) == "\n".join([
        "What you missed:",
        "**Trick 1**",
        "@demo-dalmuti-1 `6`",
        "@demo-dalmuti-2 passed",
        "@demo-dalmuti-1 won the trick",
        "**Trick 2**",
        "@demo-dalmuti-3 `8`",
        "@demo-dalmuti-4 `7`",
    ])
