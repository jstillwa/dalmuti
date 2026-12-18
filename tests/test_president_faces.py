"""President surfaces show card faces, and the leak gate still sees them.

The rendering half is the reported defect: every surface printed internal ranks,
so two Queens read `12 12` and the deuce read `15`.

The SECURITY half is not in the report and is the reason this file exists as
much as the first: `contains_hidden_cards` compares hidden ranks against
NUMERALS in public text. Rendering rank 12 as "Q" would have made a leaked
Queen invisible to it — req~q.security~1's gate going quietly blind for a whole
variant, as a side effect of a display change.

# oft: test -> req~ux.presentation~1
# oft: test -> req~q.security~1
"""

from __future__ import annotations

from dalmuti4 import presentation as p
from dalmuti4.contracts import Audience, GameView, PlayProposal, Surface, Variant, ViewIntent

GD = Variant.GREAT_DALMUTI
PR = Variant.PRESIDENT


def _public(text: str, actions: tuple[str, ...] = ()) -> ViewIntent:
    return ViewIntent(kind="announcement", audience=Audience.PUBLIC,
                      channel_id="C", recipient_id=None, text=text,
                      actions=actions, game_version=1)


def _president_state(hands: dict[str, dict[str, int]],
                   pile: dict | None = None) -> dict:
    return {"variant": "president", "seats": ["p0", "p1"], "hands": hands,
            "pile": pile or {"is_open": True, "rank": 0, "count": 0,
                             "played_by_seat": -1}}


# --- the leak gate must see faces ------------------------------------------


def test_a_leaked_face_card_is_caught() -> None:
    """The regression this change could have introduced. A hidden internal 12
    is a Queen, so text naming "rank Q" publishes it just as surely as text
    naming "rank 12" — and only the second was ever detectable."""
    state = _president_state({"0": {"12": 2}, "1": {"7": 1}})

    assert p.contains_hidden_cards(_public("seat 0 holds rank Q"), state) is True
    assert p.contains_hidden_cards(_public("seat 0 holds rank 12"), state) is True


def test_a_leaked_deuce_is_caught_by_its_face_not_its_number() -> None:
    """Internal 15 renders as `2`, which IS a numeral — but the gate compares
    against the internal number, so "2" against 15 never matched. The strongest
    card in the game was the least detectable."""
    state = _president_state({"0": {"15": 1}, "1": {"7": 1}})

    assert p.contains_hidden_cards(_public("seat 0 holds rank 2"), state) is True


def test_a_face_card_inside_a_rendered_hand_span_is_caught() -> None:
    """The shape a real leak takes: a hand dumped in the inline card
    vocabulary, which is how every surface renders cards."""
    state = _president_state({"0": {"11": 2, "13": 1}, "1": {"7": 1}})

    assert p.contains_hidden_cards(_public("seat 0: `J J · K`"), state) is True


def test_a_face_letter_in_ordinary_prose_is_not_a_card() -> None:
    """"A" is a card AND an English word. Treating every loose letter as a rank
    would report a leak on every announcement that begins "A player…" — and a
    gate that cries wolf on production output gets its fixture trimmed until it
    goes quiet, which is how a real leak ships."""
    state = _president_state({"0": {"14": 1}, "1": {"7": 1}})

    assert p.contains_hidden_cards(
        _public("A player went out. Kind regards, the Judge."), state) is False


def test_the_public_pile_face_is_not_reported_as_a_leak() -> None:
    """The pile to beat is the one card the projection publishes, so the board
    naming it is not a leak — including when the same rank is also in a hidden
    hand, which is the case that made the numeral allowlist necessary."""
    state = _president_state({"0": {"12": 2}, "1": {"7": 1}},
                           pile={"is_open": False, "rank": 12, "count": 3,
                                 "played_by_seat": 1})

    assert p.contains_hidden_cards(
        _public("🎯 Pile to beat: 3×rank Q, played by p1"), state) is False


def test_great_dalmutis_gate_behaviour_is_unchanged() -> None:
    """GD has no faces, so nothing about its detection may move."""
    state = {"variant": "great-dalmuti", "seats": ["p0", "p1"],
             "hands": {"0": {"11": 2}, "1": {"7": 1}},
             "pile": {"is_open": True, "rank": 0, "count": 0}}

    assert p.contains_hidden_cards(_public("seat 0 holds rank 11"), state) is True
    assert p.contains_hidden_cards(_public("nothing to see"), state) is False


# --- the surfaces ----------------------------------------------------------


def _view(surface=Surface.TURN_PROMPT, audience="p0") -> GameView:
    return GameView(game_id="G1", game_version=3, audience_id=audience,
                    surface=surface)


def test_a_hand_renders_faces_in_president_and_numbers_in_gd() -> None:
    hand = {7: 1, 11: 2, 15: 1}

    assert p.render_hand(_view(Surface.HAND), hand, PR).text == \
        "Your hand: `7 · J J · 2`"
    assert p.render_hand(_view(Surface.HAND), hand, GD).text == \
        "Your hand: `7 · 11 11 · 15`"
    assert p.render_hand(_view(Surface.HAND), hand).text == \
        "Your hand: `7 · 11 11 · 15`", "no variant means numbers, as before"


def test_the_board_names_the_pile_by_its_face() -> None:
    projection = {"variant": "president", "seats": ["p0", "p1"],
                  "cards_remaining": {"0": 3, "1": 2}, "current_seat": 0,
                  "pile": {"is_open": False, "rank": 12, "count": 2,
                           "played_by_seat": 1}}

    text = p.render_board(_view(Surface.BOARD, "channel"), projection).text

    assert "Pile to beat: 2×rank Q, played by p1" in text, text


def test_the_turn_prompt_names_faces_throughout() -> None:
    from types import SimpleNamespace

    table = {"variant": "president", "seats": ["p0", "p1"],
             "cards_remaining": {"0": 3, "1": 2}, "current_seat": 0,
             "round_number": 1, "round_limit": 3}
    text = p.render_turn_prompt(
        _view(), {11: 2, 15: 1},
        (PlayProposal(PR, 0, 11, 2, 0),),
        pile={"is_open": False, "rank": 12, "count": 2, "played_by_seat": 1},
        table=table,
        trick_number=1).text

    assert "Current Trick (1) to beat: `Q Q` — played by p1" in text, text
    assert "Your hand: `J J · 2`" in text, text

    recap = p.render_recap(
        _view(),
        (SimpleNamespace(seat_index=1, action="lead", rank=12, count=2,
                         wilds=0, sequence=1),),
        table, recipient=_view().audience_id,
        variant=PR, lead_sequences=(1,)).text
    assert "**Trick 1**\np1 `Q Q`" in recap, recap


def test_the_count_picker_names_the_chosen_rank_by_its_face() -> None:
    table = {"variant": "president", "seats": ["p0", "p1"],
             "cards_remaining": {"0": 3, "1": 2}, "current_seat": 0}
    plays = tuple(PlayProposal(PR, 0, 12, c, 0) for c in range(1, 3))

    text = p.render_turn_prompt(_view(), {12: 2}, plays,
                               pile={"is_open": True}, table=table,
                               picked_rank=12).text

    assert "Rank Q — choose how many:" in text, text
    assert "Rank 12" not in text, text


def test_the_acks_name_faces() -> None:
    assert p.render_play_ack(12, 2, 0, {15: 1}, PR) == \
        "You played `Q Q`. You have left `2`."
    assert p.render_taxation_ack((11, 13), None, PR) == "You sent `J · K` down."
    # GD unchanged.
    assert p.render_play_ack(12, 2, 0, {11: 1}, GD) == \
        "You played `12 12`. You have left `11`."


def test_the_taxation_picker_names_faces() -> None:
    text = p.render_taxation_prompt(_view(), {11: 1, 15: 2}, 2, PR).text

    assert "Your hand: `J · 2 2`" in text, text


def test_button_labels_name_faces_and_keep_their_internal_values() -> None:
    """The label is display; the token is the wire contract every parser reads
    back. Only the first may change."""
    assert p.action_label("play 12:2", PR) == "Play 2×rank Q"
    assert p.action_label("pick 15", PR) == "Pick rank 2"
    assert p.action_label("tax 11", PR) == "Send rank J down"
    # GD byte-identical.
    assert p.action_label("play 12:2", GD) == "Play 2×rank 12"
    assert p.action_label("pick 5") == "Pick rank 5"


def test_the_intent_carries_its_variant_so_an_adapter_can_label() -> None:
    """An adapter holds only the intent, so the variant has to ride on it or
    every button falls back to numbers at the last step."""
    table = {"variant": "president", "seats": ["p0"], "current_seat": 0,
             "cards_remaining": {"0": 2}}
    intent = p.render_turn_prompt(_view(), {12: 2},
                                 (PlayProposal(PR, 0, 12, 2, 0),),
                                 pile={"is_open": True}, table=table)

    assert intent.variant is PR
    assert intent.actions == ("play 12:2",), (
        "the wire token stays internal — parsers read it back")
    assert "Play 2×rank Q" in p.as_plain_text(intent)


# --- typed input -----------------------------------------------------------


def _config():
    from dalmuti4.contracts import AppConfig
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("slack", "mattermost"), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300)


def _slash(text: str, platform: str = "mattermost"):
    import urllib.parse

    from dalmuti4.adapters.mattermost import (
        MattermostAdapter,
        MattermostCredentials,
    )
    from dalmuti4.adapters.slack import SlackAdapter, SlackCredentials
    from dalmuti4.contracts import InboundRequest

    if platform == "slack":
        adapter = SlackAdapter(SlackCredentials(signing_secret="s",
                                               bot_token="x"), _config(),
                               http_post=lambda *a: {"ok": True})
        body = urllib.parse.urlencode({
            "command": "/dalmuti", "text": text, "user_id": "U",
            "channel_id": "C", "team_id": "T", "trigger_id": "g"})
    else:
        adapter = MattermostAdapter(
            MattermostCredentials("t", "b", "https://mm.test", "https://s.test"),
            _config(), http_post=lambda *a, **k: {"id": "p"},
            http_get=lambda u, t: {"id": "b"})
        body = urllib.parse.urlencode({
            "token": "t", "command": "/dalmuti", "text": text, "user_id": "u",
            "channel_id": "C", "team_id": "t", "trigger_id": "g",
            "post_id": ""})
    return adapter.to_command(InboundRequest(platform=platform, headers={},
                                            body=body.encode(),
                                            received_at=""))


def test_both_adapters_pass_a_face_rank_through_untouched() -> None:
    """An adapter cannot know the variant — it has not loaded the game — so it
    carries the token as typed and the commands layer maps it once the record
    says which deck this is."""
    for platform in ("slack", "mattermost"):
        assert _slash("play q 2", platform).args.get("rank") == "q", platform
        assert _slash("tax k", platform).args.get("rank") == "k", platform
        assert _slash("play 12 2", platform).args.get("rank") == "12", platform


def test_a_bare_rank_token_is_never_read_as_a_game() -> None:
    """The disambiguation rule, extended: a code is 2-3 letters PLUS three
    digits, so a lone letter cannot be one. Without this `tax k` would read `k`
    as the game to act on."""
    from dalmuti4 import commands as c

    for token in ("j", "Q", "k", "A", "2", "12"):
        assert c.game_id_from_token(token) is None, token
    assert c.game_id_from_token("ace351") == "ace351"


def test_a_typed_face_and_its_internal_number_are_one_command() -> None:
    """`play q 2` and `play 12 2` must do the same thing, or the prompt is
    printing a token the parser treats as something else."""
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameCommand, GameRecord

    def _run(rank_token: str):
        state = {"variant": "president", "seats": ["p0", "p1"],
                 "hands": {"0": {"12": 2, "7": 1}, "1": {"5": 3}},
                 "trick_state": "trick_live", "current_seat": 0,
                 "consecutive_passes": 0, "seats_holding_cards": [0, 1],
                 "last_seat_to_play": 1, "finish_order": [],
                 "pile": {"is_open": False, "rank": 11, "count": 2,
                          "played_by_seat": 1},
                 "round_number": 1, "round_limit": 4, "play_sequence": 3,
                 "seat_last_sequence": {}, "manual_pass": True}

        class _Repo:
            config = _config()

            def __init__(self) -> None:
                self.record = GameRecord("G1", 4, PR, "active", state)
                self.committed = None

            def find_event_receipt(self, platform, event_id):
                return None

            def load_by_channel(self, channel_id):
                return self.record

            def write_audit(self, event):
                return None

            def clear_deadline(self, game_id):
                return None

            def delete_board_message(self, game_id):
                return None

            def commit_turn(self, record, expected_version, receipt, audits,
                            deadline=None, play=None, retire_board=False):
                self.committed = GameRecord(record.game_id,
                                            expected_version + 1,
                                            record.variant, record.status,
                                            record.state)
                return self.committed

        repo = _Repo()
        prior = c._repository
        c.bind_repository(repo)  # type: ignore[arg-type]
        try:
            dispatch = c.route(
                GameCommand(game_id="", channel_id="C", actor_id="p0",
                            verb="play",
                            args={"rank": rank_token, "count": "2"},
                            event_id=f"E-{rank_token}", platform="mattermost"),
                now="2026-08-18T00:00:00Z")
        finally:
            c.bind_repository(prior)
        return dispatch, repo

    face, face_repo = _run("q")
    number, number_repo = _run("12")

    assert face.denial is None, face.denial
    assert number.denial is None, number.denial
    assert face_repo.committed.state["pile"] == number_repo.committed.state["pile"]
    assert face_repo.committed.state["pile"]["rank"] == 12, (
        "the internal rank is what reaches state, whatever the player typed")


def test_a_face_token_in_great_dalmuti_is_refused_in_words() -> None:
    """GD has no J in its vocabulary, so the token names no card. It must reach
    the existing unknown-rank refusal rather than crashing or being mapped into
    some other card."""
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameCommand, GameRecord

    state = {"variant": "great-dalmuti", "seats": ["p0", "p1"],
             "hands": {"0": {"5": 2}, "1": {"6": 3}},
             "trick_state": "trick_live", "current_seat": 0,
             "consecutive_passes": 0, "seats_holding_cards": [0, 1],
             "last_seat_to_play": 1, "finish_order": [],
             "pile": {"is_open": False, "rank": 9, "count": 2,
                      "played_by_seat": 1},
             "round_number": 1, "round_limit": 4, "play_sequence": 3,
             "seat_last_sequence": {}, "manual_pass": True}

    class _Repo:
        config = _config()
        record = GameRecord("G1", 4, GD, "active", state)
        committed = None

        def find_event_receipt(self, platform, event_id):
            return None

        def load_by_channel(self, channel_id):
            return self.record

        def write_audit(self, event):
            return None

        def record_event_receipt(self, receipt):
            return None

        def clear_deadline(self, game_id):
            return None

    repo = _Repo()
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        dispatch = c.route(
            GameCommand(game_id="", channel_id="C", actor_id="p0", verb="play",
                        args={"rank": "j", "count": "2"}, event_id="E-gd-j",
                        platform="mattermost"),
            now="2026-08-18T00:00:00Z")
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is not None, "a nonexistent rank must be refused"
    assert "j" in dispatch.denial.lower(), (
        f"the refusal must name the token back to the player; got "
        f"{dispatch.denial!r}")
    assert repo.committed is None


def test_rank_from_label_is_total_for_a_huge_decimal_token() -> None:
    """Past Python 3.11's 4300-digit int cap, a decimal string still raises in
    int() — so the label parser bounds length first and answers None like any
    unnamed token (glm v52 #2 / qwen v52 #4: the isdecimal guard alone left
    the raise reachable, one wave after the 128-character fix)."""
    from dalmuti4.engine.deck import rank_from_label
    from dalmuti4.contracts import Variant

    assert rank_from_label(Variant.GREAT_DALMUTI, "9" * 5000) is None
    assert rank_from_label(Variant.PRESIDENT, "9" * 5000) is None
    assert rank_from_label(Variant.GREAT_DALMUTI, "12") == 12
