"""Gate for ux.presentation.

Verify method: surface rendering.

# oft: test -> req~ux.presentation~1
"""

from __future__ import annotations

import re

import pytest

from conftest import SURFACES
from dalmuti4 import http_api, presentation as p
from dalmuti4.contracts import GameRecord, GameView, Surface, Variant


def _record() -> GameRecord:
    """A round-two game: four seats, a live pile, and the persisted `roles`
    every round after the first carries (stamped by advance_to_next_round)."""
    return GameRecord("G1", 4, Variant.GREAT_DALMUTI, "active", {
        "variant": "great-dalmuti", "seats": ["p0", "p1", "p2", "p3"],
        "hands": {"0": {"5": 2, "9": 1}, "1": {"6": 3},
                  "2": {"9": 2}, "3": {"11": 4}},
        "current_seat": 0, "round_number": 2,
        "pile": {"is_open": False, "rank": 7, "count": 2, "played_by_seat": 1},
        "trick_state": "trick_open", "seats_holding_cards": [0, 1, 2, 3],
        "consecutive_passes": 0, "last_seat_to_play": 1, "finish_order": [],
        "roles": [
            {"seat_index": 0, "role_name": "Greater Dalmuti",
             "rank_in_hierarchy": 0, "tax_cards": 2},
            {"seat_index": 1, "role_name": "Lesser Dalmuti",
             "rank_in_hierarchy": 1, "tax_cards": 1},
            {"seat_index": 2, "role_name": "Lesser Peon",
             "rank_in_hierarchy": 2, "tax_cards": -1},
            {"seat_index": 3, "role_name": "Greater Peon",
             "rank_in_hierarchy": 3, "tax_cards": -2},
        ],
    })


def _lobby_record() -> GameRecord:
    """A game that has never been dealt: no hands, no pile, no roles. The
    board must still render — every in-flight game persisted before roles
    existed reaches the renderer looking like this."""
    return GameRecord("G2", 1, Variant.GREAT_DALMUTI, "lobby", {
        "variant": "great-dalmuti", "seats": ["p0", "p1"],
        "host_seat": 0, "lobby_state": "open",
    })


def _view(surface: str) -> GameView:
    audience = "p0" if surface in ("hand", "turn_prompt", "recap") else "channel"
    return GameView(game_id="G1", game_version=4, audience_id=audience,
                    surface=Surface(surface))


@pytest.mark.parametrize("surface", SURFACES)
def test_surfaces_render_self_sufficient(surface: str) -> None:
    """Each surface renders from live state into a non-empty, non-placeholder
    intent complete enough to read without earlier messages.

    The recap's emptiness is its contract, not a placeholder: a seat with
    nothing missed gets NO recap DM (skip-on-empty), so the sweep asserts
    the empty render here and the non-empty, self-sufficient window in
    `test_the_recap_renders_its_own_self_sufficient_dm` below — the
    prompt+recap PAIR is what self-sufficiency now means for history.
    """
    intent = http_api.render_view(_view(surface), "C_REAL", _record())
    if surface == "recap":
        assert intent.text == "", (
            f"nothing missed means no recap DM, never an empty heading or "
            f"a game-line-only noise DM; got {intent.text!r}")
        return
    assert intent.text and intent.text not in ("It's your turn.", "The round is over.")
    assert intent.channel_id == "C_REAL"
    assert p.as_plain_text(intent)  # every element has a text rendering (accessibility)


def test_the_recap_renders_its_own_self_sufficient_dm() -> None:
    """The recap half of the pair: with a play log answering, the DM names
    the game, the seats, and their cards — readable with no other message
    beside it."""
    from types import SimpleNamespace

    from dalmuti4 import commands as c

    class _Repo:
        def plays_from(self, game_id, round_number, from_sequence,
                       limit=12):
            return ((SimpleNamespace(seat_index=1, action="play", rank=7,
                                     count=2, sequence=6),), False)

        def lead_sequences(self, game_id, round_number):
            return (6,)

    state = {**_record().state, "seat_last_sequence": {"0": 5}}
    record = GameRecord("G1", 4, Variant.GREAT_DALMUTI, "active", state)
    prior = c._repository
    c.bind_repository(_Repo())  # type: ignore[arg-type]
    try:
        intent = http_api.render_view(_view("recap"), "C_REAL", record)
    finally:
        c.bind_repository(prior)

    assert intent.text and "p1" in intent.text and "7 7" in intent.text, (
        f"the recap window must name the seat and its cards; got "
        f"{intent.text!r}")
    assert intent.channel_id == "C_REAL"
    assert p.as_plain_text(intent)


def test_board_names_variant_seat_order_with_roles_turn_pile_and_counts() -> None:
    """req~ux.presentation~1's board clause, item by item: variant, seat order
    WITH ROLES, current turn, pile to beat, cards remaining per seat.

    The old assertion (non-empty and not one of two placeholder strings) could
    not see any of this: the board emitted a raw Python dict repr for the pile,
    bare seat indices instead of players, and no roles at all, and still
    passed. Every clause below fails independently if its half of the render
    regresses."""
    text = http_api.render_view(_view("board"), "C_REAL", _record()).text

    assert "great-dalmuti" in text                       # variant
    assert "round 2" in text                             # which round
    assert "Turn: p0" in text                            # current turn, by name
    assert "Pile to beat: 2×rank 7" in text              # the pile to beat
    assert "played by p1" in text                        # who set it, by name

    # Seat order WITH ROLES: every seat named, in seat order, each annotated.
    for seat, (player, role) in enumerate((
            ("p0", "Greater Dalmuti"), ("p1", "Lesser Dalmuti"),
            ("p2", "Lesser Peon"), ("p3", "Greater Peon"))):
        # The role badge (a crown for the top of the hierarchy, a broom for the
        # bottom) sits between the player and the role NAME, so the binding is
        # matched with the badge tolerated but the name still required — the
        # name is what carries the meaning, per req~ux.accessibility~1's
        # "no meaning carried by colour or emoji alone".
        assert re.search(rf"{seat + 1}\. {player} \(\d+ pts\) — \S* ?{role} — ", text), \
            f"seat {seat} must be named with its role and score: {text!r}"

    # Cards remaining per seat: seat 0 holds 2+1, seat 3 holds 4.
    assert re.search(r"p0 \(0 pts\) — \S* ?Greater Dalmuti — 3 cards", text)
    assert re.search(r"p3 \(0 pts\) — \S* ?Greater Peon — 4 cards", text)

    # It is player-facing text, never a projection dump.
    assert "{" not in text and "seat 0" not in text, \
        f"the board must not expose raw dicts or bare seat indices: {text!r}"


def test_board_annotates_each_seat_from_a_PERMUTED_hierarchy() -> None:
    """The role a seat is annotated with is looked up BY `seat_index`, not by
    the position of the entry in the `roles` list.

    `_record`'s fixture lists seat i at position i with rank_in_hierarchy i, so
    a renderer that ignored `seat_index` entirely — enumerating `roles` in
    order and pairing entry k with seat k — passes it while being wrong for
    every real game. Real `roles` come from advance_to_next_round, which
    assigns them in FINISH order, so the list is a permutation of seat order
    whenever the round did not finish in seat order. Here seat 3 took the
    highest role and seat 0 the lowest, and the list is in hierarchy order
    (the engine's own shape), so the two orders disagree at every seat.

    The same weakness class as the fixture that let the previous defect ship:
    the round-end announcement enumerated `seats` and passed a presence-only
    assertion while publishing a false hierarchy."""
    state = dict(_record().state)
    state["roles"] = [                       # hierarchy order, NOT seat order
        {"seat_index": 3, "role_name": "Greater Dalmuti",
         "rank_in_hierarchy": 0, "tax_cards": 2},
        {"seat_index": 1, "role_name": "Lesser Dalmuti",
         "rank_in_hierarchy": 1, "tax_cards": 1},
        {"seat_index": 2, "role_name": "Lesser Peon",
         "rank_in_hierarchy": 2, "tax_cards": -1},
        {"seat_index": 0, "role_name": "Greater Peon",
         "rank_in_hierarchy": 3, "tax_cards": -2},
    ]
    text = http_api.render_view(
        _view("board"), "C_REAL",
        GameRecord("G1", 4, Variant.GREAT_DALMUTI, "active", state)).text

    for seat, (player, role) in enumerate((
            ("p0", "Greater Peon"), ("p1", "Lesser Dalmuti"),
            ("p2", "Lesser Peon"), ("p3", "Greater Dalmuti"))):
        assert re.search(rf"{seat + 1}\. {player} \(\d+ pts\) — \S* ?{role} — ", text), (
            f"seat {seat} must carry the role its OWN seat_index names, not "
            f"the role listed at position {seat}: {text!r}")
    # The board is still in SEAT order — it is a seating chart, not a ladder.
    assert [text.index(player) for player in ("p0", "p1", "p2", "p3")] == \
        sorted(text.index(player) for player in ("p0", "p1", "p2", "p3")), \
        f"the board lists seats in seat order, whatever the hierarchy: {text!r}"


def test_board_without_persisted_roles_still_renders() -> None:
    """Graceful degradation: a lobby — and every game persisted before roles
    existed — carries no `roles`, no `round_number`, no pile and no hands. The
    board must still name the variant and the seats, omit the role
    annotations, and never print `None` or a placeholder."""
    text = http_api.render_view(
        GameView(game_id="G2", game_version=1, audience_id="channel",
                 surface=Surface.BOARD), "C_REAL", _lobby_record()).text

    assert "great-dalmuti" in text
    assert "1. p0" in text and "2. p1" in text
    assert "None" not in text and "round " not in text
    assert "Dalmuti —" not in text, "no role annotation without persisted roles"
    assert "Pile" not in text, "a game that was never dealt has no pile to show"


def test_roster_shows_zero_points_in_round_one_and_real_points_in_round_two() -> None:
    """Round 1 has no standings, so every seat shows (0 pts).

    After round 1 completes, standings carry points and each seat shows its
    cumulative score — the roster displays the actual points, not a placeholder.
    """
    from dalmuti4.engine import game as engine_game

    # Round 1: no standings → (0 pts) for everyone.
    state = dict(_record().state)
    state["round_number"] = 1
    state["standings"] = []
    projection = engine_game.public_projection(state)
    text = "\n".join(p.seats_block(projection))
    assert "(0 pts)" in text, "round 1 shows zero points for every player"
    for i in range(4):
        assert f"p{i} (0 pts)" in text, f"p{i} should have 0 pts in round 1"

    # Round 2: standings exist → real points per player.
    state["round_number"] = 2
    state["standings"] = [
        {"player_id": "p0", "rounds_played": 1, "finishes": (1,), "points": 3},
        {"player_id": "p1", "rounds_played": 1, "finishes": (2,), "points": 2},
        {"player_id": "p2", "rounds_played": 1, "finishes": (3,), "points": 1},
        {"player_id": "p3", "rounds_played": 1, "finishes": (4,), "points": 0},
    ]
    projection = engine_game.public_projection(state)
    text = "\n".join(p.seats_block(projection))
    assert "(3 pts)" in text and "p0 (3 pts)" in text, "p0 shows 3 pts"
    assert "(2 pts)" in text and "p1 (2 pts)" in text, "p1 shows 2 pts"
    assert "(1 pt)" in text and "p2 (1 pt)" in text, "p2 shows 1 pt (singular)"
    assert "(0 pts)" in text and "p3 (0 pts)" in text, "p3 shows 0 pts"

    # Singular: 1 pt, not 1 pts.
    assert "1 pt" in text, "singular 'pt' for exactly one point"
    assert "1 pts" not in text, "no plural 'pts' for one point"


def test_roster_score_annotations_do_not_trip_card_leak_detector() -> None:
    """The score numeral in (N pts) must not be treated as a leaked card rank.

    If player p0 has 3 points and player p1 secretly holds rank 3 cards in
    their hand, the '3' in '(3 pts)' is a score, not a leak of p1's hand.
    _PUBLIC_QUANTITY positional exclusion covers the score shape.
    """
    from dalmuti4.engine import game as engine_game
    from dalmuti4.contracts import Audience, ViewIntent

    state = {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1", "p2", "p3"],
        "current_seat": 0,
        "round_number": 2,
        "hands": {"0": {4: 1}, "1": {3: 1}, "2": {5: 1}, "3": {6: 1}},
        "standings": [
            {"player_id": "p0", "points": 3},
            {"player_id": "p1", "points": 2},
            {"player_id": "p2", "points": 1},
            {"player_id": "p3", "points": 0},
        ],
    }
    proj = engine_game.public_projection(state)
    board_text = "\n".join(p.seats_block(proj))
    intent = ViewIntent(
        kind="board", audience=Audience.PUBLIC, channel_id="channel",
        recipient_id=None, text=board_text, actions=(), game_version=1,
    )
    assert p.contains_hidden_cards(intent, state) is False, \
        f"score numerals in roster must not trip leak detector: {board_text!r}"


def test_stale_render_is_discarded_not_applied() -> None:
    """A render carrying an older game version never overwrites a newer board."""
    intent = http_api.render_view(_view("board"), "C_REAL", _record())  # version 4
    assert p.is_stale(intent, stored_version=6) is True
    assert p.is_stale(intent, stored_version=4) is False


def test_oversized_surface_degrades_rather_than_truncates() -> None:
    """A surface above the message budget compacts within the budget."""
    from dalmuti4.contracts import Audience, ViewIntent
    big = ViewIntent("board", Audience.PUBLIC, "C1", None,
                     "x" * (p.MAX_MESSAGE_CHARS + 500), (), 4)
    assert len(p.compact_if_oversized(big).text) <= p.MAX_MESSAGE_CHARS


def test_dismissed_turn_prompt_can_be_reissued() -> None:
    """The turn prompt is a pure function of state, so re-rendering the same
    view re-issues an equivalent prompt (a lost prompt is recoverable)."""
    view = _view("turn_prompt")
    first = http_api.render_view(view, "C_REAL", _record())
    again = http_api.render_view(view, "C_REAL", _record())
    assert first.actions == again.actions and first.text == again.text
    assert first.actions, "a re-issued prompt still carries the seat's legal plays"


def test_the_stale_board_guard_goes_through_presentation_is_stale() -> None:
    """`presentation.is_stale` is the named mechanism for
    req~ux.presentation~1's stale-board obstacle. The guard was inlined in
    `http_api._deliver_views_for_channel` and the helper had no caller, so the
    named symbol was dead while the guarantee held by coincidence."""
    import pathlib

    src = pathlib.Path(__file__).resolve().parents[1] / "src" / "dalmuti4"
    api = (src / "http_api.py").read_text(encoding="utf-8")
    assert "is_stale(" in api, (
        "http_api.py inlines the stale-board comparison instead of calling "
        "presentation.is_stale, leaving the documented helper unreachable")


def test_the_ack_is_built_through_the_adapter_protocol() -> None:
    """req~dom.dalmuti4.adapter-slack~1 (must) says "the adapter shall
    acknowledge immediately". `_ack_reply` built the ack platform-agnostically
    and `.acknowledge(` appeared nowhere in src/ outside the three
    definitions."""
    import pathlib

    src = pathlib.Path(__file__).resolve().parents[1] / "src" / "dalmuti4"
    api = (src / "http_api.py").read_text(encoding="utf-8")
    assert ".acknowledge(" in api, (
        "no production call site for the protocol's acknowledge member")


def test_a_finished_round_starts_a_fresh_board_rather_than_editing_the_old_one() -> None:
    """The in-place board is per ROUND, not per game.

    Reported from a live game: one board message was rewritten for the whole
    game, so scrolling back showed no record of how any earlier round ended,
    and the round-over announcement pointed at a board that had already moved
    on to the next deal.

    Within a round, editing one message is right and is what keeps the channel
    from filling with a board per turn. At the boundary the stored message is
    forgotten, so the next board is a NEW post — which also puts the
    round-over announcement next to the board it describes.

    Driven through a real routed round boundary (the same helper the revolution
    dispatch tests use), not by calling the repo method directly: the point is
    that `route` forgets the board, and a test that called
    `delete_board_message` itself would pass with the production call deleted.
    """
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_dispatch_revolution import _advance_into_a_dealt_round

    from dalmuti4 import commands as c

    forgotten: list[str] = []
    prior = c._repository
    try:
        repo, _ = _advance_into_a_dealt_round((3, 1, 0, 2))
        # The helper bound its own fake; attach the board-store surface the
        # round boundary now uses and re-drive nothing — the call already
        # happened, so record it via the fake's own class.
        repo.__class__.delete_board_message = (
            lambda self, game_id: forgotten.append(game_id))
        _, dispatch2 = _advance_into_a_dealt_round((3, 1, 0, 2))
    finally:
        c.bind_repository(prior)

    assert forgotten, (
        "a routed round boundary must forget the stored board, or the next "
        "round keeps editing the previous round's message")
    assert dispatch2.denial is None
