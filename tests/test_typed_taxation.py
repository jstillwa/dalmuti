"""Typed taxation: `/dalmuti tax <rank> [rank] [game]`, from the DM.

The taxation picker has the same problem the turn prompt had before the typed
play landed: it lives in a private DM, it shows five ranks out of a hand that
may hold more, and the only escape hatch it advertised — `/dalmuti tax <rank>` —
resolved the game from the channel it was typed in, which for a DM is no game
at all. The Greater Dalmuti also owes TWO cards, so a player who knows both
picks had to press twice and wait for a re-prompt in between.

Two ranks in one command, a game token so it works where it is printed, and a
re-issue cadence that stops flooding every other chooser's DM on every pick.

The multi-rank loop lives in the COMMANDS layer, over the engine's one-pick
`_apply_taxation_command`, inside one route commit. The engine's one-card rule
is heavily pinned (tests/test_gate_dom_taxation.py) and stays exactly as it is.

# oft: test -> req~dom.dalmuti4.taxation~1
# oft: test -> req~q.usability~1
"""

from __future__ import annotations

import importlib.util
import urllib.parse
from dataclasses import replace
from pathlib import Path
from random import Random

from dalmuti4 import commands as c
from dalmuti4 import http_api, presentation
from dalmuti4.adapters.mattermost import MattermostAdapter, MattermostCredentials
from dalmuti4.adapters.slack import SlackAdapter, SlackCredentials
from dalmuti4.contracts import (
    AppConfig,
    GameCommand,
    GameRecord,
    GameView,
    InboundRequest,
    Surface,
    Variant,
)
from dalmuti4.engine import game as eg

_HARNESS = Path(__file__).resolve().parents[1] / "scripts" / "mm_demo_game.py"
_spec = importlib.util.spec_from_file_location("mm_demo_game", _HARNESS)
h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(h)

CODE = "ace351"
GAME_ID = "e6b1c0d94f7a4a2b8c3d5e6f70819a2b"
DM = "C_DM"


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("slack", "mattermost"), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300)


def _paused() -> dict:
    """A round paused awaiting taxation returns, from the production dealer."""
    started = {"variant": "great-dalmuti", "seats": ["u0", "u1", "u2", "u3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": 4,
               "taxation_choice": True, "lesser_roles": True}
    one = eg.deal_new_game(started, Random(7))
    completed = dict(one, finish_order=[2, 0, 3, 1], current_seat=None)
    return eg.advance_to_next_round(completed, Random(11))


def _paused_president() -> dict:
    """The same paused-taxation shape, dealt as President (faces are ranks)."""
    started = {"variant": "president", "seats": ["u0", "u1", "u2", "u3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": 4,
               "taxation_choice": True, "lesser_roles": True}
    one = eg.deal_new_game(started, Random(7))
    completed = dict(one, finish_order=[2, 0, 3, 1], current_seat=None)
    return eg.advance_to_next_round(completed, Random(11))


class _Repo:
    """The repository surface route touches, resolving a code or a hex id."""

    def __init__(self, state: dict,
                 variant: Variant = Variant.GREAT_DALMUTI) -> None:
        self.record = GameRecord(GAME_ID, 4, variant, "active",
                                 state, CODE)
        self.config = _config()
        self.committed: GameRecord | None = None
        self.deadlines: list = []

    def find_event_receipt(self, platform, event_id):
        return None

    def load_by_channel(self, channel_id):
        return None

    def resolve_installation(self, platform, workspace_id):
        return "I1" if workspace_id else None

    def load_live_game(self, token, installation_id=None):
        if installation_id not in (None, "I1"):
            return None
        if token.lower() == CODE or token == GAME_ID:
            return self.record
        return None

    def channel_of(self, game_id):
        return "C_TABLE" if game_id == GAME_ID else None

    def write_audit(self, event):
        return None

    def clear_deadline(self, game_id):
        return None

    def delete_board_message(self, game_id):
        return None

    def commit_turn(self, record, expected_version, receipt, audit_events,
                    deadline=None, play=None, retire_board=False):
        self.deadlines.append(deadline)
        self.committed = GameRecord(record.game_id, expected_version + 1,
                                    record.variant, record.status, record.state,
                                    record.game_code)
        self.record = self.committed
        return self.committed


def _tax(actor: str, token: str = CODE, event: str = "E-tax",
         **args: str) -> GameCommand:
    payload = {"workspace_id": "W1", **args}
    if token:
        payload["game_id"] = token
    return GameCommand(game_id="", channel_id=DM, actor_id=actor, verb="tax",
                       args=payload, event_id=event, platform="mattermost")


def _route(repo, command):
    prior = c._repository
    c.bind_repository(repo)
    try:
        return c.route(command, now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)


def _top_seat(state: dict) -> tuple[int, list[int], int]:
    """The seat owing the most, its held ranks ascending, and its owed count."""
    window = {int(k): int(v) for k, v in state["taxation_window"].items()}
    seat = max(window, key=lambda s: (window[s], -s))
    held = sorted(int(r) for r in state["hands"][str(seat)])
    return seat, held, window[seat]


# --- B1: the wire grammar, in both adapters --------------------------------


def _slack_tax(text: str) -> GameCommand:
    adapter = SlackAdapter(SlackCredentials(signing_secret="s",
                                            bot_token="xoxb"), _config(),
                           http_post=lambda *a: {"ok": True})
    return adapter.to_command(InboundRequest(
        platform="slack", headers={},
        body=urllib.parse.urlencode({
            "command": "/dalmuti", "text": text, "user_id": "U",
            "channel_id": DM, "team_id": "T", "trigger_id": "g"}).encode(),
        received_at=""))


def _mattermost_tax(text: str) -> GameCommand:
    adapter = MattermostAdapter(
        MattermostCredentials("t", "b", "https://mm.test", "https://s.test"),
        _config(), http_post=lambda *a, **k: {"id": "p"},
        http_get=lambda u, t: {"id": "bot"})
    return adapter.to_command(InboundRequest(
        platform="mattermost", headers={},
        body=urllib.parse.urlencode({
            "token": "t", "command": "/dalmuti", "text": text, "user_id": "u",
            "channel_id": DM, "team_id": "t", "trigger_id": "g",
            "post_id": ""}).encode(),
        received_at=""))


def test_both_adapters_read_one_rank_exactly_as_before() -> None:
    """The single-rank form is what every rendered button produces and what the
    engine's own gate tests build. It must not change shape."""
    for name, command in (("slack", _slack_tax("tax 9")),
                          ("mattermost", _mattermost_tax("tax 9"))):
        assert command.verb == "tax", f"{name}: {command!r}"
        assert command.args.get("rank") == "9", f"{name}: {command.args!r}"
        assert "rank2" not in command.args, f"{name}: {command.args!r}"
        assert "game_id" not in command.args, f"{name}: {command.args!r}"


def test_both_adapters_read_two_ranks() -> None:
    """The Greater Dalmuti owes two. A player who knows both picks should not
    have to press twice and wait for a re-prompt in between."""
    for name, command in (("slack", _slack_tax("tax 9 12")),
                          ("mattermost", _mattermost_tax("tax 9 12"))):
        assert command.args.get("rank") == "9", f"{name}: {command.args!r}"
        assert command.args.get("rank2") == "12", f"{name}: {command.args!r}"


def test_both_adapters_read_a_game_token_after_one_or_two_ranks() -> None:
    """Strict positions: the first token after the verb is the first pick,
    the second is another pick unless it names a game (`play`'s rule), and
    the game follows the picks. That is what lets the token be optional
    after either arity."""
    for name, one, two in (("slack", _slack_tax(f"tax 9 {CODE}"),
                            _slack_tax(f"tax 9 12 {CODE}")),
                           ("mattermost", _mattermost_tax(f"tax 9 {CODE}"),
                            _mattermost_tax(f"tax 9 12 {CODE}"))):
        assert one.args.get("rank") == "9" and "rank2" not in one.args, (
            f"{name}: {one.args!r}")
        assert one.args.get("game_id") == CODE, f"{name}: {one.args!r}"
        assert two.args.get("rank") == "9", f"{name}: {two.args!r}"
        assert two.args.get("rank2") == "12", f"{name}: {two.args!r}"
        assert two.args.get("game_id") == CODE, f"{name}: {two.args!r}"


def test_help_documents_the_typed_tax_grammar() -> None:
    """Derived from the handler table, so an argument reachable on the wire and
    absent from help is an argument nobody can discover (D-019)."""
    assert c.VERB_ARGUMENTS["tax"] == "<rank> [rank] [game]", (
        c.VERB_ARGUMENTS["tax"])
    assert "`/dalmuti tax <rank> [rank] [game]`" in c.help_text()


# --- B2/B3: the sequential loop, through the token path --------------------


def test_two_ranks_apply_as_two_engine_picks_in_one_commit() -> None:
    """The engine takes one card per call and is heavily pinned that way. The
    loop belongs above it: two picks, one commit, one version bump — so a
    player who names both cards never leaves the exchange half-chosen."""
    state = _paused()
    seat, held, owed = _top_seat(state)
    assert owed == 2, f"premise: this seat owes two; got {owed}"
    repo = _Repo(state)

    dispatch = _route(repo, _tax(state["seats"][seat], rank=str(held[0]),
                                 rank2=str(held[1])))

    assert dispatch.denial is None, dispatch.denial
    assert repo.committed is not None
    assert str(seat) not in repo.committed.state.get("taxation_window", {}), (
        "both owed cards landed, so this seat leaves the window")
    assert repo.committed.version == 5, (
        f"one commit, not two; got version {repo.committed.version}")
    assert dispatch.taxation is not None
    assert dispatch.taxation.sent == (held[0], held[1])
    assert dispatch.taxation.refused is None


def test_a_single_rank_still_applies_one_pick() -> None:
    """Backward compatible with every rendered button."""
    state = _paused()
    seat, held, _ = _top_seat(state)
    repo = _Repo(state)

    dispatch = _route(repo, _tax(state["seats"][seat], rank=str(held[0])))

    assert dispatch.denial is None, dispatch.denial
    assert dispatch.taxation.sent == (held[0],)
    assert repo.committed.state["taxation_window"][str(seat)] == 1, (
        "one of two owed cards landed, so this seat still owes one")


def test_the_loop_stops_at_the_first_refusal_and_says_so() -> None:
    """A second rank the seat does not hold must not silently vanish, and must
    not undo the first. The first pick stands, and the ack reports both halves
    — what moved and what did not."""
    state = _paused()
    seat, held, _ = _top_seat(state)
    unheld = next(r for r in range(1, 13) if r not in held)
    repo = _Repo(state)

    dispatch = _route(repo, _tax(state["seats"][seat], rank=str(held[0]),
                                 rank2=str(unheld)))

    assert dispatch.denial is None, (
        "a partially applied command is not a refusal — state committed")
    assert dispatch.taxation.sent == (held[0],)
    assert dispatch.taxation.refused is not None
    assert "GD-018" in dispatch.taxation.refused, dispatch.taxation.refused
    assert repo.committed.state["taxation_window"][str(seat)] == 1, (
        "exactly one card landed, so exactly one is still owed")


def test_a_first_rank_refusal_refuses_the_whole_command() -> None:
    """Nothing applied means nothing to report honestly — it is an ordinary
    refusal, audited and receipted like any other."""
    state = _paused()
    seat, held, _ = _top_seat(state)
    unheld = next(r for r in range(1, 13) if r not in held)
    repo = _Repo(state)

    dispatch = _route(repo, _tax(state["seats"][seat], rank=str(unheld)))

    assert dispatch.denial is not None and "GD-018" in dispatch.denial
    assert repo.committed is None, "a refused tax commits nothing"


def test_a_typed_tax_reaches_its_game_by_code_from_a_dm() -> None:
    """The whole point: the picker is a DM, and the DM holds no game."""
    state = _paused()
    seat, held, _ = _top_seat(state)
    repo = _Repo(state)

    prior = c._repository
    c.bind_repository(repo)
    try:
        dispatch = c.route(_tax(state["seats"][seat], token=CODE,
                                rank=str(held[0])),
                           now="2026-08-17T00:00:00Z")
        channel = http_api._delivery_channel(dispatch.command)
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is None, dispatch.denial
    assert dispatch.command.args["game_id"] == GAME_ID, (
        "the token is normalized to the resolved id like any other named verb")
    assert channel == "C_TABLE", (
        f"a code-named tax's views belong at the table; got {channel!r}")


def test_a_closed_window_refuses_through_the_token_path() -> None:
    """GD-017, reached by code rather than by channel — the refusal must be the
    engine's own, not a routing accident."""
    state = dict(_paused(), taxation_window={})
    repo = _Repo(state)

    dispatch = _route(repo, _tax("u0", rank="5"))

    assert dispatch.denial is not None and "GD-017" in dispatch.denial


def test_a_seat_that_owes_nothing_is_refused_through_the_token_path() -> None:
    """GD-019: the neutral middle role sends nothing, and naming a game does
    not change that."""
    state = _paused()
    owing = {int(s) for s in state["taxation_window"]}
    neutral = next(s for s in range(len(state["seats"])) if s not in owing)
    repo = _Repo(state)

    dispatch = _route(repo, _tax(state["seats"][neutral],
                                 rank=str(sorted(int(r) for r
                                                 in state["hands"][str(neutral)])[0])))

    assert dispatch.denial is not None and "GD-019" in dispatch.denial


def test_a_stranger_naming_the_code_is_denied() -> None:
    """A code is an identifier, not a capability — re-pinned on the taxation
    path, which moves cards between hands."""
    state = _paused()
    repo = _Repo(state)

    dispatch = _route(repo, _tax("not-a-player", rank="5"))

    assert dispatch.denial is not None and "denied" in dispatch.denial
    assert repo.committed is None


# --- B4: the re-issue cadence ----------------------------------------------


def test_a_pick_re_prompts_only_the_seat_whose_count_changed() -> None:
    """Observed as DM spam: every still-owing seat was re-prompted after EVERY
    active commit, so one seat's pick pushed a fresh picker into every other
    chooser's DM — replacing a live picker they were mid-way through reading
    with an identical one. Only the acting seat's count moved, so only the
    acting seat needs telling."""
    state = _paused()
    seat, held, _ = _top_seat(state)
    others = {int(s) for s in state["taxation_window"]} - {seat}
    assert others, "premise: another seat also owes a return"
    repo = _Repo(state)

    dispatch = _route(repo, _tax(state["seats"][seat], rank=str(held[0])))

    prompted = {v.audience_id for v in dispatch.views
                if v.surface is Surface.TURN_PROMPT}
    assert prompted == {state["seats"][seat]}, (
        f"only the seat that picked is re-prompted; got {prompted}")
    for other in others:
        assert state["seats"][other] not in prompted, (
            f"seat {other}'s live picker still stands and must not be replaced")


def test_a_seat_that_finished_its_returns_is_not_re_prompted() -> None:
    """It has left the window, so there is nothing to ask it."""
    state = _paused()
    seat, held, _ = _top_seat(state)
    repo = _Repo(state)

    dispatch = _route(repo, _tax(state["seats"][seat], rank=str(held[0]),
                                 rank2=str(held[1])))

    prompted = {v.audience_id for v in dispatch.views
                if v.surface is Surface.TURN_PROMPT}
    assert state["seats"][seat] not in prompted, (
        f"this seat owes nothing now; got {prompted}")


def test_the_window_opening_still_prompts_every_owing_seat() -> None:
    """The narrowing is about RE-issues. When the window first opens nobody has
    a picker yet, so every chooser must get one or the round hangs with nothing
    to click."""
    from dalmuti4 import pacing

    state = _paused()
    record = GameRecord(GAME_ID, 4, Variant.GREAT_DALMUTI, "active", state,
                        CODE)
    owing = {state["seats"][int(s)] for s in state["taxation_window"]}

    views = pacing.notify_taxation_owed(record)

    assert {v.audience_id for v in views} == owing, (
        f"every owing seat is prompted when the window opens; got "
        f"{[v.audience_id for v in views]}")


def test_the_scheduler_reminder_still_re_prompts_everyone() -> None:
    """A window's deadline names no single seat, so its reminder is the one
    place a broadcast is still right — an absent chooser gets their picker back
    rather than silence until the default settles (D-027)."""
    from dalmuti4 import pacing

    state = _paused()
    record = GameRecord(GAME_ID, 4, Variant.GREAT_DALMUTI, "active", state,
                        CODE)

    assert len(pacing.notify_taxation_owed(record, only_seat=None)) == len(
        state["taxation_window"])


# --- B5/B6: the picker's own words -----------------------------------------


def test_the_picker_prints_the_typed_command_with_the_token() -> None:
    """Same 6c discipline as the turn prompt: the escape hatch is standing, and
    it prints a command that works where it is printed."""
    view = GameView(game_id=GAME_ID, game_version=4, audience_id="u0",
                    surface=Surface.TURN_PROMPT)

    text = presentation.render_taxation_prompt(
        view, {9: 1, 12: 2}, 2, Variant.GREAT_DALMUTI, game_token=CODE).text

    assert text.splitlines()[-1] == (
        f"⌨️ Or type: `/dalmuti tax <rank> [rank] {CODE}` — works here in "
        f"this DM."), text.splitlines()[-1]


def test_the_printed_taxation_command_round_trips_through_both_adapters() -> None:
    """The literal string the picker prints is the literal string a player
    types. The test above pins the printed line against a hand-built literal
    and the parser tests feed hand-built literals back — so both ends could be
    renamed together and neither would notice the hint now names a command no
    parser accepts. Composing them is what closes that: this asserts the
    PRINTED line, placeholders filled, is what the adapters parse.

    The same discipline `test_play_by_game_id` applies to the play hint.
    """
    view = GameView(game_id=GAME_ID, game_version=4, audience_id="u0",
                    surface=Surface.TURN_PROMPT)

    text = presentation.render_taxation_prompt(
        view, {9: 1, 12: 2}, 2, Variant.GREAT_DALMUTI, game_token=CODE).text
    typed = next(
        line.split("`/dalmuti ")[1].split("`")[0]
        for line in text.splitlines() if "`/dalmuti tax" in line
    ).replace("<rank>", "9").replace("[rank]", "12")

    for name, command in (("slack", _slack_tax(typed)),
                          ("mattermost", _mattermost_tax(typed))):
        assert command.verb == "tax", f"{name}: {command!r}"
        assert command.args.get("rank") == "9", f"{name}: {command.args!r}"
        assert command.args.get("rank2") == "12", f"{name}: {command.args!r}"
        assert command.args.get("game_id") == CODE, (
            f"{name}: the picker printed a command its own adapter cannot "
            f"parse back into a named game; got {command.args!r}")


def test_the_pickers_overflow_line_carries_the_token_instead() -> None:
    """One hint per prompt, most specific wins — the overflow line already
    names what is out of reach, so the generic hint stands down."""
    view = GameView(game_id=GAME_ID, game_version=4, audience_id="u0",
                    surface=Surface.TURN_PROMPT)
    wide = {rank: 1 for rank in range(1, 9)}

    text = presentation.render_taxation_prompt(
        view, wide, 2, Variant.GREAT_DALMUTI, game_token=CODE).text

    assert "Or type:" not in text, text
    assert text.count("/dalmuti tax") == 1, text
    assert CODE in text, text


def test_the_picker_falls_back_to_the_hex_id() -> None:
    view = GameView(game_id=GAME_ID, game_version=4, audience_id="u0",
                    surface=Surface.TURN_PROMPT)

    text = presentation.render_taxation_prompt(
        view, {9: 1}, 1, Variant.GREAT_DALMUTI).text

    assert GAME_ID in text, text


def test_the_tax_ack_names_the_cards_it_sent() -> None:
    """"Done: tax." told a player nothing — not which card went, not whether
    both did. The ack carries content for the same reason the play ack does."""
    assert presentation.render_taxation_ack((8, 9), None) == (
        "You sent `8 · 9` down.")
    assert presentation.render_taxation_ack((9,), None) == "You sent `9` down."


def test_the_tax_ack_counts_two_picks_of_one_rank() -> None:
    """`tax 5 5` — both picks naming the same rank from a hand holding two —
    sends TWO cards, and the ack says so: a set-shaped render collapsed the
    pair into one token and understated the exchange (external review v63,
    glm F-V63-01)."""
    assert presentation.render_taxation_ack((5, 5), None) == (
        "You sent `5 5` down.")


def test_the_tax_ack_reports_a_refused_second_pick() -> None:
    """Honest about the half that did not happen, or a player believes they
    sent two cards and is re-prompted for one with no explanation."""
    ack = presentation.render_taxation_ack(
        (8,), "you do not hold another rank 9 to send down (GD-018)")

    assert ack == ("You sent `8` down. The rest was refused: you do not hold "
                   "another rank 9 to send down (GD-018).")


def test_the_tax_ack_reaches_the_player_through_outcome_line() -> None:
    state = _paused()
    seat, held, _ = _top_seat(state)
    repo = _Repo(state)

    dispatch = _route(repo, _tax(state["seats"][seat], rank=str(held[0])))
    line = http_api.outcome_line(dispatch.command, dispatch.denial,
                                 dispatch.hand_after_play,
                                 taxation=dispatch.taxation)

    assert line == f"✅ You sent `{held[0]}` down.", line


def test_the_tax_ack_never_parses_as_a_hand_or_an_exchange_notice() -> None:
    """It rides into a DM the live harness scans for hand renders and for the
    taxation exchange notice. Matching either would feed the conservation and
    pairing checks a message that is neither."""
    for ack in ("You sent `8 · 9` down.", "You sent `9` down.",
                "You sent `8` down. The rest was refused: you do not hold "
                "another rank 9 to send down (GD-018)."):
        assert h.HAND_RE.search(ack) is None, ack
        assert h.HAND_EMPTY_RE.search(ack) is None, ack
        assert h.TAX_SENT_RE.search(ack) is None, (
            f"the harness reads the EXCHANGE notice with this pattern; an ack "
            f"matching it would be counted as one; got {ack!r}")
        assert h.TAX_GOT_RE.search(ack) is None, ack
        assert h.TAX_NOTICE_MARKER not in ack, ack


def test_the_harness_classifies_the_tax_ack_as_ok() -> None:
    """`Done: tax.` was an exact-match entry in SUCCESS_ACKS. A content-bearing
    ack needs its own marker, or every taxation press in a live run lands as
    "unknown" and fails a correct game."""
    assert h.classify_ack("You sent `8 · 9` down.") == "ok"
    assert h.classify_ack("You sent `9` down.") == "ok"
    assert h.classify_ack(h.ack_of("PICKER\n✅ You sent `9` down.",
                                   "PICKER")) == "ok"


def test_president_face_ranks_occupy_tax_positions_in_both_adapters() -> None:
    """A rank token is a bare integer OR a single letter face — the digit-only
    filter dropped a second face pick (`tax Q K <code>` lost the K) and let a
    digit token outrank the first face (`tax Q 5` sent the 5 as the FIRST
    pick). The layer's variant-aware rank_from_label still refuses a face in
    Great Dalmuti (review v33, codex#2)."""
    # Both faces, with the game code trailing: both picks survive in order
    # and the trailing code still lands in the game slot (the router
    # normalizes it to the game id afterwards, as its own tests pin).
    for parsed in (_slack_tax(f"tax Q K {CODE}"),
                   _mattermost_tax(f"tax Q K {CODE}")):
        assert parsed.args["rank"].lower() == "q", parsed.args
        assert parsed.args["rank2"].lower() == "k", parsed.args
        assert parsed.args.get("game_id") == CODE, parsed.args
    # Face then digit: the face keeps the FIRST position, the digit second.
    for parsed in (_slack_tax(f"tax Q 5 {CODE}"),
                   _mattermost_tax(f"tax Q 5 {CODE}")):
        assert parsed.args["rank"].lower() == "q", parsed.args
        assert parsed.args["rank2"] == "5", parsed.args
    # Lowercase faces parse (phone keyboards capitalize; the layer is
    # case-insensitive by rank_from_label's own contract).
    parsed = _mattermost_tax(f"tax q k {CODE}")
    assert parsed.args["rank"] == "q" and parsed.args["rank2"] == "k"
    # Great Dalmuti digits unchanged.
    parsed = _mattermost_tax(f"tax 5 2 {CODE}")
    assert parsed.args["rank"] == "5" and parsed.args["rank2"] == "2"
    # A GD-typed face still reaches the layer as the first pick; Great
    # Dalmuti names no face, so the engine's `malformed tax arguments`
    # ValueError answers it through route's handler — a whole-command
    # refusal, not the parser's.
    parsed = _mattermost_tax("tax Q 1")
    assert parsed.args["rank"] == "Q", parsed.args


def test_a_valid_first_pick_survives_an_unnameable_second_token() -> None:
    """The sequential-pick contract: a second token the variant cannot name
    refuses THE SECOND PICK while the first lands — raising through it would
    refuse the whole command and discard a valid first pick the player
    already chose (review v34, codex#2, in both variants)."""
    state = _paused()
    seat, held, owed = _top_seat(state)
    assert owed == 2 and len(held) >= 2
    repo = _Repo(state)
    prior = c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        dispatch = c.route(_tax(state["seats"][seat], rank=str(held[0]),
                                rank2="Q"))
        # The first pick landed; the second is refused in words.
        assert dispatch.taxation is not None
        assert dispatch.taxation.sent == (held[0],), dispatch.taxation
        assert dispatch.taxation.refused and "Q" in dispatch.taxation.refused
        # The committed state carries the first pick.
        chosen = repo.record.state["taxation_chosen"][str(seat)]
        assert chosen == {str(held[0]): 1}, chosen
    finally:
        c.bind_repository(prior)


def test_positions_survive_a_malformed_first_token_in_both_adapters() -> None:
    """Positions are strict: a malformed FIRST pick stays the first pick —
    the parser never skips it and shifts a later token into pick position
    (`tax queen 5 <code>` used to send the 5 as the FIRST pick and apply it,
    review v35, codex#6)."""
    for name, parsed in (("slack", _slack_tax(f"tax queen 5 {CODE}")),
                         ("mattermost", _mattermost_tax(f"tax queen 5 {CODE}"))):
        assert parsed.args["rank"] == "queen", f"{name}: {parsed.args!r}"
        assert parsed.args["rank2"] == "5", f"{name}: {parsed.args!r}"
        assert parsed.args.get("game_id") == CODE, f"{name}: {parsed.args!r}"


def test_the_wire_form_tax_digit_garbage_code_keeps_every_position() -> None:
    """The wire form review v35's validator traced: `tax 5 queen <code>` used
    to read `queen` as the GAME (the permissive game-token helper returns every
    non-rank token), dropping the real code and refusing the whole command.
    A garbage second token is the SECOND PICK — the layer refuses it in place
    while the first lands — and only a code-shaped or 32-hex token at position
    two is the game (review v35, codex#6)."""
    for name, parsed in (
            ("slack", _slack_tax(f"tax 5 queen {CODE}")),
            ("mattermost", _mattermost_tax(f"tax 5 queen {CODE}"))):
        assert parsed.args["rank"] == "5", f"{name}: {parsed.args!r}"
        assert parsed.args["rank2"] == "queen", f"{name}: {parsed.args!r}"
        assert parsed.args.get("game_id") == CODE, f"{name}: {parsed.args!r}"
    # The hex-id form is game-shaped at position two the same way.
    parsed = _mattermost_tax(f"tax 5 queen {GAME_ID}")
    assert parsed.args["rank2"] == "queen", parsed.args
    assert parsed.args.get("game_id") == GAME_ID, parsed.args


def test_a_wire_garbage_second_pick_lands_the_first_and_refuses_the_second() -> None:
    """The wire grammar's sequential contract, driven from the REAL parse
    (no injected rank2): a valid first pick typed before a garbage second
    token lands; only the second is refused in words."""
    state = _paused()
    seat, held, owed = _top_seat(state)
    assert owed == 2 and len(held) >= 2
    repo = _Repo(state)
    wire = _mattermost_tax(f"tax {held[0]} queen {CODE}")
    assert wire.args["rank"] == str(held[0]), wire.args

    dispatch = _route(repo, replace(wire, actor_id=state["seats"][seat],
                                    event_id="E-wire-tax"))

    assert dispatch.taxation is not None
    assert dispatch.taxation.sent == (held[0],), dispatch.taxation
    assert dispatch.taxation.refused and "queen" in dispatch.taxation.refused
    chosen = repo.record.state["taxation_chosen"][str(seat)]
    assert chosen == {str(held[0]): 1}, chosen


def test_a_malformed_first_pick_refuses_the_whole_command() -> None:
    """The sequential contract's other half: a malformed FIRST pick refuses
    EVERYTHING — nothing applied, nothing to preserve — through the same
    ValueError handler a malformed `play` takes."""
    state = _paused()
    seat, held, owed = _top_seat(state)
    assert owed == 2 and len(held) >= 2
    repo = _Repo(state)

    dispatch = _route(repo, _tax(state["seats"][seat], rank="queen", rank2="5"))

    assert dispatch.denial is not None and (
        "malformed tax arguments: 'queen' is not a rank this game deals"
        in dispatch.denial), dispatch.denial
    # The refusal names the mistake, never the internal args dict — a
    # player-visible ack is no place for a repr of the command.
    assert "{" not in dispatch.denial and "rank2" not in dispatch.denial, (
        dispatch.denial)
    assert repo.committed is None, "a refused tax commits nothing"


def test_a_valid_president_first_pick_survives_an_unnameable_second_token() -> None:
    """The President cell of the sequential-pick contract: a valid first
    FACE pick survives an unnameable second label (`tax K queen <code>`),
    mirroring the Great Dalmuti pin above — both variants land the first and
    refuse only the second."""
    from dalmuti4.engine.deck import rank_label

    state = _paused_president()
    seat, held, owed = _top_seat(state)
    assert owed >= 1
    repo = _Repo(state, variant=Variant.PRESIDENT)
    prior = c.bind_repository(repo)
    try:
        dispatch = c.route(_tax(state["seats"][seat],
                                rank=rank_label(Variant.PRESIDENT, held[0]),
                                rank2="queen"))
        assert dispatch.taxation is not None
        assert dispatch.taxation.sent == (held[0],), dispatch.taxation
        assert dispatch.taxation.refused and "queen" in (
            dispatch.taxation.refused), dispatch.taxation.refused
        chosen = repo.record.state["taxation_chosen"][str(seat)]
        assert chosen == {str(held[0]): 1}, chosen
    finally:
        c.bind_repository(prior)
