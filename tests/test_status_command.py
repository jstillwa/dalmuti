"""`/dalmuti status [game] [all]`: recover a prompt you can no longer see.

Observed live. A player's turn prompt was superseded — an auto-pass stripped the
buttons off the 22:22 prompt and a fresh one arrived at 22:24 — and then their
own `rules` and `hand` output buried it in DM scrollback. They concluded they
had no prompt to act on. Everything the server had done was correct; the one
thing missing was a way to ask.

`status` is that way. It answers with the table in the board's own words plus
the caller's hand, and — the point of the whole verb — re-delivers the caller's
pending prompt as a fresh post with live buttons.

Read-only, absolutely: it takes no turn, touches no clock, and commits nothing.
A recovery command that could alter the game would be a worse defect than the
one it exists to fix.

# oft: test -> req~dom.dalmuti4.recovery~1
# oft: test -> req~dom.dalmuti4.game-codes~1
# oft: test -> req~q.usability~1
# oft: test -> req~dom.dalmuti4.command-router~1
# oft: test -> req~sec.access-control~1
"""

from __future__ import annotations

import re
import urllib.parse
from random import Random

from dalmuti4 import commands as c
from dalmuti4 import http_api, presentation
from dalmuti4.adapters.mattermost import MattermostAdapter, MattermostCredentials
from dalmuti4.adapters.slack import SlackAdapter, SlackCredentials
from dalmuti4.contracts import (
    AppConfig,
    GameCommand,
    GameRecord,
    InboundRequest,
    Surface,
    Variant,
)
from dalmuti4.engine import game as eg

CODE = "ace351"
GAME_ID = "b4f2a7c1d9e04836af51c2b7d3e60829"
DM = "C_DM"
TABLE_CHANNEL = "C_TABLE"


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("slack", "mattermost"), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300)


def _playing_state() -> dict:
    """A live trick with seat 0 to act against a standing pair of 9s."""
    return {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1", "p2"],
        "hands": {"0": {"5": 2, "9": 1}, "1": {"6": 3}, "2": {"4": 2}},
        "trick_state": "trick_live", "current_seat": 0,
        "consecutive_passes": 0, "seats_holding_cards": [0, 1, 2],
        "last_seat_to_play": 1, "finish_order": [],
        "pile": {"is_open": False, "rank": 9, "count": 2, "played_by_seat": 1},
        "round_number": 3, "round_limit": 4, "play_sequence": 5,
        "seat_last_sequence": {"0": 2}, "manual_pass": True,
    }


def _paused_taxation_state() -> dict:
    started = {"variant": "great-dalmuti", "seats": ["p0", "p1", "p2", "p3"],
               "lobby_state": "started", "host_seat": 0, "round_limit": 4,
               "taxation_choice": True, "lesser_roles": True}
    one = eg.deal_new_game(started, Random(7))
    completed = dict(one, finish_order=[2, 0, 3, 1], current_seat=None)
    return eg.advance_to_next_round(completed, Random(11))


def _open_revolution_state() -> dict:
    """A deal paused on GD-023's declaration window, holder on seat 0.

    Dealt through the production dealer, and the holder is ASSERTED rather
    than assumed: this seed and finish order are the pinning
    `tests/test_dispatch_revolution.py` documents, so a change to the deal
    order fails here instead of quietly opening no window at all — which
    would leave the test below passing against a state that has nothing
    pending on anyone.
    """
    dealt = eg.deal_next_round({
        "variant": "great-dalmuti", "seats": ["p0", "p1", "p2", "p3"],
        "finish_order": [2, 1, 3, 0], "round_number": 1, "host_seat": 0,
        "round_limit": 4, "standings": [],
    }, Random(17))
    assert eg.revolution_window(dealt) == {"seat": "0", "window": "open"}, (
        f"the pinned seed no longer opens the window on seat 0; this "
        f"fixture's premise is gone: {eg.revolution_window(dealt)}")
    return dealt


class _Repo:
    """The repository surface a read-only route touches.

    `commit_turn` and every other write raise: a status that reached one would
    fail loudly here rather than quietly altering a game.
    """

    def __init__(self, state: dict) -> None:
        self.record = GameRecord(GAME_ID, 7, Variant.GREAT_DALMUTI, "active",
                                 state, CODE)
        self.config = _config()
        self.audits: list = []

    def find_event_receipt(self, platform, event_id):
        return None

    def load_by_channel(self, channel_id):
        return self.record if channel_id == TABLE_CHANNEL else None

    def resolve_installation(self, platform, workspace_id):
        return "I1" if workspace_id else None

    def load_live_game(self, token, installation_id=None):
        if installation_id not in (None, "I1"):
            return None
        if token.lower() == CODE or token == GAME_ID:
            return self.record
        return None

    def channel_of(self, game_id):
        return TABLE_CHANNEL if game_id == GAME_ID else None

    def write_audit(self, event):
        self.audits.append(event)

    def load_game(self, game_id):
        return self.record

    def commit_turn(self, *args, **kwargs):
        raise AssertionError("a status must never commit")

    def record_event_receipt(self, *args, **kwargs):
        raise AssertionError("a status must never consume an event id")

    def upsert_deadline(self, *args, **kwargs):
        raise AssertionError("a status must never touch the stall clock")

    def clear_deadline(self, *args, **kwargs):
        raise AssertionError("a status must never touch the stall clock")


def _status(actor: str, token: str | None = CODE, channel: str = DM,
            event: str = "E-status", broadcast: bool = False) -> GameCommand:
    args = {"workspace_id": "W1"}
    if token:
        args["game_id"] = token
    if broadcast:
        args["broadcast"] = "1"
    return GameCommand(game_id="", channel_id=channel, actor_id=actor,
                       verb="status", args=args, event_id=event,
                       platform="mattermost")


def _route(repo, command):
    prior = c._repository
    c.bind_repository(repo)
    try:
        return c.route(command, now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)


def _ack(dispatch) -> str:
    return http_api.outcome_line(dispatch.command, dispatch.denial,
                                 dispatch.hand_after_play,
                                 game_code=dispatch.game_code,
                                 taxation=dispatch.taxation,
                                 record=dispatch.record)


# --- the verb exists and is read-only --------------------------------------


def test_status_is_a_seated_players_read_only_verb() -> None:
    """Seated, because it shows a hand and re-sends a prompt. Read-only,
    because a command whose whole purpose is recovery must never be able to
    make things worse."""
    spec = c.resolve_handler("status")

    assert spec is not None
    assert spec.required_role is c.Role.SEATED_PLAYER
    assert "status" in c._QUERY_VERBS, (
        "the query set is what keeps a verb out of the commit path and out of "
        "the event-receipt boundary")


def test_a_status_commits_nothing() -> None:
    """Stated as an invariant and enforced by a repository that raises on
    every write, so this fails loudly rather than by a subtle assertion."""
    repo = _Repo(_playing_state())

    dispatch = _route(repo, _status("p0"))

    assert dispatch.denial is None, dispatch.denial
    assert repo.record.version == 7, "no version bump"


def test_a_non_seated_caller_is_denied() -> None:
    """Same denial family as `hand`: the summary names a seat's own cards, and
    the re-issue delivers a playable prompt."""
    repo = _Repo(_playing_state())

    dispatch = _route(repo, _status("stranger", event="E-stranger"))

    assert dispatch.denial is not None
    assert "seated" in dispatch.denial, dispatch.denial
    assert dispatch.views == ()


def test_status_all_broadcasts_one_public_board_worded_announcement() -> None:
    """`status all` adds exactly ONE public view: an ANNOUNCEMENT addressed to
    the channel whose text is the board's own current rendering — the same
    words the channel's in-place board shows, minted from the record the
    router already loaded (2026-08-22 audit)."""
    repo = _Repo(_playing_state())

    dispatch = _route(repo, _status("p1", broadcast=True, event="E-all"))

    assert dispatch.denial is None, dispatch.denial
    public = [v for v in dispatch.views
              if v.surface is Surface.ANNOUNCEMENT]
    assert len(public) == 1, dispatch.views
    assert public[0].audience_id == "channel", public[0]
    assert public[0].text == presentation.render_board(
        public[0], eg.public_projection(repo.record.state),
        game_token=CODE).text


def test_plain_status_emits_no_public_view() -> None:
    """The default stays caller-hidden: only `status all` broadcasts, so a
    player recovering a lost prompt never posts to the table on anyone
    else's screen (2026-08-22 audit)."""
    repo = _Repo(_playing_state())

    dispatch = _route(repo, _status("p0"))

    assert dispatch.denial is None, dispatch.denial
    assert all(v.surface is not Surface.ANNOUNCEMENT for v in dispatch.views)


def test_status_all_stays_read_only() -> None:
    """The broadcast is an ANSWER, not a turn: no version move, no receipt, no
    deadline — the `_status_answer` postcondition must survive the broadcast
    branch (2026-08-22 audit). Enforced by the same raising repository that
    pins the plain form."""
    repo = _Repo(_playing_state())

    dispatch = _route(repo, _status("p0", broadcast=True, event="E-all2"))

    assert dispatch.denial is None, dispatch.denial
    assert repo.record.version == 7, "no version bump"


# --- token routing ---------------------------------------------------------


def test_status_reaches_its_game_by_code_from_a_dm() -> None:
    """The command exists to be typed where the lost prompt is — in the DM,
    which holds no game of its own."""
    repo = _Repo(_playing_state())

    dispatch = _route(repo, _status("p0", token=CODE))

    assert dispatch.denial is None, dispatch.denial
    assert dispatch.command.args["game_id"] == GAME_ID, (
        "FIX 7's normalization applies here for free")


def test_status_in_the_games_channel_needs_no_token() -> None:
    repo = _Repo(_playing_state())

    dispatch = _route(repo, _status("p0", token=None, channel=TABLE_CHANNEL))

    assert dispatch.denial is None, dispatch.denial


def test_an_unknown_token_is_refused() -> None:
    repo = _Repo(_playing_state())

    dispatch = _route(repo, _status("p0", token="zzz999"))

    assert dispatch.denial == c.NO_LIVE_GAME_BY_ID, dispatch.denial


def test_both_adapters_read_the_optional_token() -> None:
    slack = SlackAdapter(SlackCredentials(signing_secret="s",
                                          bot_token="xoxb"), _config(),
                         http_post=lambda *a: {"ok": True})
    mm = MattermostAdapter(
        MattermostCredentials("t", "b", "https://mm.test", "https://s.test"),
        _config(), http_post=lambda *a, **k: {"id": "p"},
        http_get=lambda u, t: {"id": "bot"})

    def _slack_cmd(text: str) -> GameCommand:
        return slack.to_command(InboundRequest(
            platform="slack", headers={},
            body=urllib.parse.urlencode({
                "command": "/dalmuti", "text": text, "user_id": "U",
                "channel_id": DM, "team_id": "T",
                "trigger_id": "g"}).encode(), received_at=""))

    def _mm_cmd(text: str) -> GameCommand:
        return mm.to_command(InboundRequest(
            platform="mattermost", headers={},
            body=urllib.parse.urlencode({
                "token": "t", "command": "/dalmuti", "text": text,
                "user_id": "u", "channel_id": DM, "team_id": "t",
                "trigger_id": "g", "post_id": ""}).encode(), received_at=""))

    for name, bare, named in (("slack", _slack_cmd("status"),
                               _slack_cmd(f"status {CODE}")),
                              ("mattermost", _mm_cmd("status"),
                               _mm_cmd(f"status {CODE}"))):
        assert bare.verb == "status" and "game_id" not in bare.args, (
            f"{name}: {bare.args!r}")
        assert named.args.get("game_id") == CODE, f"{name}: {named.args!r}"


def test_bare_dalmuti_defaults_to_status_in_both_adapters() -> None:
    """The verb-less `/dalmuti` — the empty slash text a client sends when a
    player types the bare command — routes as `status`, the read-only
    recovery verb, instead of being refused for having no words
    (2026-08-22 audit). `status` is a query verb, so the default can neither
    mutate state nor consume a receipt."""
    slack = SlackAdapter(SlackCredentials(signing_secret="s",
                                          bot_token="xoxb"), _config(),
                         http_post=lambda *a: {"ok": True})
    mm = MattermostAdapter(
        MattermostCredentials("t", "b", "https://mm.test", "https://s.test"),
        _config(), http_post=lambda *a, **k: {"id": "p"},
        http_get=lambda u, t: {"id": "bot"})

    def _slack_cmd(text: str) -> GameCommand:
        return slack.to_command(InboundRequest(
            platform="slack", headers={},
            body=urllib.parse.urlencode({
                "command": "/dalmuti", "text": text, "user_id": "U",
                "channel_id": DM, "team_id": "T",
                "trigger_id": "g"}).encode(), received_at=""))

    def _mm_cmd(text: str) -> GameCommand:
        return mm.to_command(InboundRequest(
            platform="mattermost", headers={},
            body=urllib.parse.urlencode({
                "token": "t", "command": "/dalmuti", "text": text,
                "user_id": "u", "channel_id": DM, "team_id": "t",
                "trigger_id": "g", "post_id": ""}).encode(), received_at=""))

    for name, command in (("slack", _slack_cmd("")),
                          ("mattermost", _mm_cmd(""))):
        assert command.verb == "status", f"{name}: {command!r}"
        assert "game_id" not in command.args, f"{name}: {command.args!r}"


def test_the_all_flag_broadcasts_and_never_reads_as_a_game() -> None:
    """`all` is a FLAG in any position after the verb, never the game token:
    it asks for the answer to be broadcast to the channel. Before it was a
    flag, `status all` handed `game_id_from_token` the word, whose
    pass-through contract made it a game id route would refuse — and the
    broadcast never happened (2026-08-22 audit)."""
    slack = SlackAdapter(SlackCredentials(signing_secret="s",
                                          bot_token="xoxb"), _config(),
                         http_post=lambda *a: {"ok": True})
    mm = MattermostAdapter(
        MattermostCredentials("t", "b", "https://mm.test", "https://s.test"),
        _config(), http_post=lambda *a, **k: {"id": "p"},
        http_get=lambda u, t: {"id": "bot"})

    def _slack_cmd(text: str) -> GameCommand:
        return slack.to_command(InboundRequest(
            platform="slack", headers={},
            body=urllib.parse.urlencode({
                "command": "/dalmuti", "text": text, "user_id": "U",
                "channel_id": DM, "team_id": "T",
                "trigger_id": "g"}).encode(), received_at=""))

    def _mm_cmd(text: str) -> GameCommand:
        return mm.to_command(InboundRequest(
            platform="mattermost", headers={},
            body=urllib.parse.urlencode({
                "token": "t", "command": "/dalmuti", "text": text,
                "user_id": "u", "channel_id": DM, "team_id": "t",
                "trigger_id": "g", "post_id": ""}).encode(), received_at=""))

    for name, cmd in (("slack", _slack_cmd), ("mattermost", _mm_cmd)):
        for text, game in (("status all", None),
                           (f"status all {CODE}", CODE),
                           (f"status {CODE} all", CODE)):
            command = cmd(text)
            assert command.args.get("broadcast") == "1", (
                f"{name} {text!r}: {command.args!r}")
            assert command.args.get("game_id", game) == game, (
                f"{name} {text!r}: {command.args!r}")
        plain = cmd("status")
        assert "broadcast" not in plain.args, f"{name}: {plain.args!r}"


def test_help_documents_the_verb_and_its_token() -> None:
    assert c.VERB_ARGUMENTS["status"] == "[game] [all]"
    assert "`/dalmuti status [game] [all]`" in c.help_text()

def test_the_token_argument_reads_the_same_on_every_verb_that_takes_one() -> None:
    """Three verbs now take it and it is usually a short CODE, so calling it
    `game_id` on one of them both misdescribes the value and makes the three
    look like different arguments."""
    for verb in ("play", "tax", "status"):
        assert "[game]" in c.VERB_ARGUMENTS[verb], (
            f"{verb}: {c.VERB_ARGUMENTS[verb]!r}")
        assert "game_id" not in c.VERB_ARGUMENTS[verb], (
            f"{verb}: {c.VERB_ARGUMENTS[verb]!r}")


# --- the summary -----------------------------------------------------------


def test_the_ack_shows_the_table_in_the_boards_own_words() -> None:
    """Mirror discipline: the headline, the turn line and the pile line are
    the board's own renderers, so a player reading `status` and a player
    reading the channel are told the same thing in the same words."""
    repo = _Repo(_playing_state())

    ack = _ack(_route(repo, _status("p0")))

    assert ack.splitlines()[0] == f"🃏 *great-dalmuti* — round 3 · `{CODE}`"
    assert "▶️ Turn: p0" in ack, ack
    assert "🎯 Pile to beat: 2×rank 9, played by p1" in ack, ack
    assert "Your hand: `5 5 · 9`" in ack, ack


def test_the_ack_names_who_the_table_waits_on_when_it_is_not_you() -> None:
    """The whole reason a player types this: they cannot tell whether the game
    is waiting on them."""
    state = dict(_playing_state(), current_seat=1)
    repo = _Repo(state)

    ack = _ack(_route(repo, _status("p0")))

    assert "▶️ Turn: p1" in ack, ack
    assert "re-sent" not in ack, (
        f"nothing is pending on this caller, so nothing was re-sent; got "
        f"{ack!r}")


def test_the_ack_says_what_a_paused_table_is_waiting_for() -> None:
    """A taxation window pauses the round with NO current seat, so the board's
    turn line reads "nobody — no seat is waiting to act" — which, to a player
    asking why nothing is happening, is the least useful true sentence
    available."""
    state = _paused_taxation_state()
    repo = _Repo(state)
    owing = len(state["taxation_window"])

    ack = _ack(_route(repo, _status(state["seats"][0])))

    assert f"{owing} seats still to send cards down" in ack, ack
    assert "no seat is waiting to act" not in ack, ack


def test_the_status_ack_carries_no_outcome_marker() -> None:
    """Like `help`: the answer IS the reply, a multi-line read rather than a
    one-line outcome, so a ✅ on its headline would present a report as the
    result of a turn. A refusal still carries 🚫 — that is a one-line
    outcome."""
    repo = _Repo(_playing_state())

    assert not _ack(_route(repo, _status("p0"))).startswith("✅")

    denied = _route(_Repo(_playing_state()), _status("stranger"))
    assert _ack(denied).startswith("🚫")


# --- the point: re-issuing the prompt --------------------------------------


def test_your_turn_re_sends_your_prompt_with_live_buttons() -> None:
    """The recovery itself. A fresh post through the normal delivery path, so
    it carries the current pile, the current hand and live controls — not a
    copy of whatever was lost."""
    repo = _Repo(_playing_state())

    dispatch = _route(repo, _status("p0"))

    assert [v.surface for v in dispatch.views] == [Surface.TURN_PROMPT]
    assert dispatch.views[0].audience_id == "p0"
    assert dispatch.views[0].game_version == 7, (
        "the re-issue is rendered at the CURRENT version, or its buttons "
        "would be born stale")
    assert "re-sent" in _ack(dispatch).lower(), (
        "the ack must say a prompt is on its way, or the player has no reason "
        "to look at their DM")


def test_the_re_issue_renders_as_a_real_turn_prompt() -> None:
    """Through `render_view`, so it is the same prompt the turn itself would
    have produced — typed hints, trick line and all."""
    repo = _Repo(_playing_state())
    dispatch = _route(repo, _status("p0"))

    prior = c._repository
    c.bind_repository(repo)
    try:
        intent = http_api.render_view(dispatch.views[0], TABLE_CHANNEL,
                                      repo.record)
    finally:
        c.bind_repository(prior)

    assert intent.audience.value == "private"
    assert intent.recipient_id == "p0"
    assert intent.actions, "a recovered prompt with no buttons recovers nothing"
    assert "Your turn" in intent.text, intent.text
    assert CODE in intent.text, (
        f"the re-issued prompt carries the typed hint with the code; got "
        f"{intent.text!r}")


def test_an_off_turn_caller_gets_no_prompt_at_all() -> None:
    """Not merely a different prompt — none. A DM arriving for a turn that is
    not yours is exactly the noise this verb exists to let a player avoid."""
    repo = _Repo(dict(_playing_state(), current_seat=1))

    dispatch = _route(repo, _status("p0"))

    assert dispatch.views == (), (
        f"nothing is pending on p0; got {[v.surface for v in dispatch.views]}")


def test_an_owed_taxation_return_re_sends_exactly_one_picker() -> None:
    """The other pending shape, and the one the live report was one step away
    from: a buried taxation picker leaves a seat unable to answer a window
    that is blocking the whole table."""
    state = _paused_taxation_state()
    owing = sorted(int(s) for s in state["taxation_window"])
    caller = state["seats"][owing[0]]
    repo = _Repo(state)

    dispatch = _route(repo, _status(caller))

    assert len(dispatch.views) == 1, (
        f"exactly one picker, to the caller; got "
        f"{[v.audience_id for v in dispatch.views]}")
    assert dispatch.views[0].audience_id == caller


def test_an_open_revolution_window_re_sends_its_holders_prompt() -> None:
    """The third pending shape, and the one with no other copy to reach for.

    A declaration window holds the ENTIRE table: GD-025a puts the choice after
    the deal and before taxation, so no seat is on turn and nothing advances
    until the holder answers. The window is also never announced publicly — a
    channel post would broadcast which player holds both Jesters — so the
    holder's private prompt is the only copy in existence. Every other pending
    shape has a public board a player can read to work out what is wanted of
    them; this one does not, which makes it the shape where a prompt lost to
    scrollback stalls a game outright.

    The fixture pins that this exercises the REVOLUTION branch specifically and
    not one of the other two by accident: no seat is on turn and no taxation
    window exists, so neither of those can be what produced the view.
    """
    state = _open_revolution_state()
    assert state.get("current_seat") is None, (
        "premise: a paused declaration window seats nobody, so a view here "
        "cannot have come from the turn branch")
    assert not state.get("taxation_window"), (
        "premise: taxation has not begun, so a view here cannot have come "
        "from the owed-return branch")
    holder, other = state["seats"][0], state["seats"][1]
    repo = _Repo(state)

    dispatch = _route(repo, _status(holder))

    assert len(dispatch.views) == 1, (
        f"exactly one prompt, to the holder; got "
        f"{[v.audience_id for v in dispatch.views]}")
    assert dispatch.views[0].audience_id == holder
    assert dispatch.views[0].surface is Surface.TURN_PROMPT

    assert _route(repo, _status(other, event="E-status-other")).views == (), (
        "a seat that does not hold the window has nothing pending on it, and "
        "must not be handed a declaration that is not theirs to make — the "
        "prompt would also tell them a window is open, which is what the "
        "no-public-announcement rule exists to withhold")


def test_a_status_never_re_prompts_another_seat() -> None:
    """FIX 7B's cadence discipline, restated where it would be easiest to
    break: a recovery command that re-prompted the table would turn one
    player's lost message into everybody's interrupted one."""
    state = _paused_taxation_state()
    owing = sorted(int(s) for s in state["taxation_window"])
    assert len(owing) > 1, "premise: more than one seat owes a return"
    caller = state["seats"][owing[0]]
    repo = _Repo(state)

    dispatch = _route(repo, _status(caller))

    assert {v.audience_id for v in dispatch.views} == {caller}


def test_a_seat_that_owes_nothing_in_a_paused_round_gets_no_prompt() -> None:
    """The neutral middle role sends nothing (GD-021), so nothing is pending
    on it even though the table is paused."""
    state = _paused_taxation_state()
    owing = {int(s) for s in state["taxation_window"]}
    neutral = next(s for s in range(len(state["seats"])) if s not in owing)
    repo = _Repo(state)

    dispatch = _route(repo, _status(state["seats"][neutral]))

    assert dispatch.views == ()


# --- the renderer ----------------------------------------------------------


def test_render_status_degrades_with_no_code_and_no_pile() -> None:
    """A lobby, or a game minted before codes existed: fewer lines, never a
    placeholder — the same rule the board follows."""
    from dalmuti4.contracts import GameView

    view = GameView(game_id=GAME_ID, game_version=1, audience_id="p0",
                    surface=Surface.TURN_PROMPT)

    text = presentation.render_status(
        view, {"variant": "great-dalmuti", "seats": ["p0", "p1"]}, {})

    assert text.splitlines()[0] == "🃏 *great-dalmuti*"
    assert "None" not in text, text
    assert "Your hand is empty." in text, text


# --- FIX 8a: the ack must name people, not print ids -----------------------
#
# The status ack returns SYNCHRONOUSLY as the slash-command HTTP response.
# `presentation` deliberately leaves platform user ids in rendered text and the
# Mattermost adapter substitutes them for @usernames at the top of `deliver` —
# so the board names people and the ack, which never enters `deliver`, printed
# 26-character ids at the player. Observed live.


MM_ID_A = "chrwr8te17r63pqh6ohb6pohjw"
MM_ID_B = "3mgxxc116bddzk55bxy49yw75e"


class _UserResolver:
    """A transport that answers Mattermost's POST /users/ids."""

    def __init__(self, names: dict[str, str] | None = None) -> None:
        self.names = names if names is not None else {MM_ID_A: "jstillwa",
                                                      MM_ID_B: "demo-4"}
        self.lookups: list[list[str]] = []

    def __call__(self, url, token, payload, http_method="POST"):
        if url.endswith("/users/ids"):
            self.lookups.append(list(payload))
            return [{"id": i, "username": n} for i, n in self.names.items()
                    if i in payload]
        return {"id": "post-1"}


def _mm_adapter(resolver: _UserResolver) -> MattermostAdapter:
    return MattermostAdapter(
        MattermostCredentials("t", "b", "https://mm.test", "https://s.test"),
        _config(), http_post=resolver, http_get=lambda u, t: {"id": "bot"})


def _mm_slash(text: str = "status") -> InboundRequest:
    return InboundRequest(
        platform="mattermost", headers={},
        body=urllib.parse.urlencode({
            "token": "t", "command": "/dalmuti", "text": text, "user_id": "u",
            "channel_id": DM, "team_id": "t", "trigger_id": "g",
            "post_id": ""}).encode(), received_at="")


def test_the_mattermost_ack_shows_usernames_not_raw_ids() -> None:
    """The defect, at the seam it lives on. `acknowledge` is the one other
    place rendered text reaches a player, and it resolves ids itself: one
    `/users/ids` lookup bounded to `_ACK_LOOKUP_BUDGET_SECONDS` when the
    cache is cold, nothing at all once it is warm. No delivered surface
    primes the cache here — the first status after a restart is exactly the
    ack a cold cache has to answer, and that was the live report.
    """
    import json as _json

    resolver = _UserResolver()
    ack = (f"🃏 *great-dalmuti* — round 3 · `{CODE}`\n"
           f"▶️ Turn: {MM_ID_A}\n"
           f"🎯 Pile to beat: 3×rank 11, played by {MM_ID_B}")

    adapter = _mm_adapter(resolver)

    body = _json.loads(adapter.acknowledge(_mm_slash(), ack))

    assert "▶️ Turn: @jstillwa" in body["text"], body["text"]
    assert "played by @demo-4" in body["text"], body["text"]
    assert MM_ID_A not in body["text"] and MM_ID_B not in body["text"], (
        f"no 26-character id may reach a player; got {body['text']!r}")


def test_the_status_ack_names_players_end_to_end() -> None:
    """The wiring, not just the substitution: a real status summary built from
    real state, carried through `outcome_line` and out through the adapter."""
    import json as _json

    state = _playing_state()
    state["seats"] = [MM_ID_A, MM_ID_B, "p2"]
    state["hands"] = {"0": {"5": 2, "13": 1}, "1": {"6": 3}, "2": {"4": 2}}
    repo = _Repo(state)
    resolver = _UserResolver()
    adapter = _mm_adapter(resolver)

    dispatch = _route(repo, _status(MM_ID_A))
    # No priming delivery: the ack's own bounded lookup resolves the ids, the
    # way it must for the first status a restarted process answers.
    body = _json.loads(adapter.acknowledge(_mm_slash(), _ack(dispatch)))

    assert "▶️ Turn: @jstillwa" in body["text"], body["text"]
    assert not re.search(r"\b[a-z0-9]{26}\b", body["text"]), (
        f"a rendered ack must carry no raw ids at all; got {body['text']!r}")


def test_an_unresolvable_id_is_left_exactly_as_it_was() -> None:
    """A false positive from the id-shaped pattern, or a user the server does
    not know, degrades to today's behaviour rather than mangling the ack."""
    import json as _json

    resolver = _UserResolver(names={})
    body = _json.loads(
        _mm_adapter(resolver).acknowledge(_mm_slash(), f"Turn: {MM_ID_A}"))

    assert body["text"] == f"Turn: {MM_ID_A}"


def test_a_resolved_username_cannot_become_a_broadcast() -> None:
    """The spliced mention is the one place PLATFORM-controlled text enters a
    rendered message. Mattermost reserves the broadcast names, but a
    reservation is the platform's behaviour rather than this repo's invariant,
    so the splice neutralizes them itself — and that has to hold on the ack's
    own lookup path too, not only on delivery."""
    import json as _json

    resolver = _UserResolver(names={MM_ID_A: "channel"})
    adapter = _mm_adapter(resolver)
    body = _json.loads(adapter.acknowledge(_mm_slash(), f"Turn: {MM_ID_A}"))

    assert "@channel" not in body["text"], (
        f"a resolved name must not page the channel; got {body['text']!r}")
    # Written as the ESCAPE, not typed: a literal one is invisible in the
    # source, and it is the only thing standing between a resolved name and
    # paging the channel — the same rule `presentation.escape_for_platform`
    # states for its own separator.
    assert "\u200b" in body["text"], (
        f"the zero-width space is what neutralizes it; got {body['text']!r}")


def test_an_ack_carrying_no_ids_makes_no_lookup_call() -> None:
    """Every ordinary ack — "You passed.", a refusal, a play ack — has no
    id-shaped token in it, so the substitution costs nothing and the ack path
    stays transport-free for the acks a game is mostly made of."""
    resolver = _UserResolver()

    _mm_adapter(resolver).acknowledge(_mm_slash(), "✅ You passed.")

    assert resolver.lookups == [], (
        f"an id-free ack must not reach the network; got {resolver.lookups!r}")


def test_the_id_lookup_is_cached_across_acks() -> None:
    """One lookup per id, never one per ack: the cold-cache ack performs its
    bounded lookup once, and every later ack naming the same player resolves
    from the cache it warmed with no round trip at all."""
    import json as _json

    resolver = _UserResolver()
    adapter = _mm_adapter(resolver)

    first = _json.loads(adapter.acknowledge(_mm_slash(), f"Turn: {MM_ID_A}"))
    second = _json.loads(adapter.acknowledge(_mm_slash(), f"Turn: {MM_ID_A}"))

    assert "@jstillwa" in first["text"] and "@jstillwa" in second["text"]
    assert resolver.lookups == [[MM_ID_A]], (
        f"exactly one lookup warms the cache; later acks cost none; got "
        f"{resolver.lookups!r}")


def test_the_slack_ack_and_the_slack_board_render_ids_the_same_way() -> None:
    """Slack's contract, pinned explicitly: BOTH paths splice a user id into
    Slack's own ``<@U...>`` mention syntax, so an id names (and notifies) the
    player everywhere, and there is no ack-specific gap — the ack and the
    board say the same thing. The mention needs no API call and no `users.*`
    scope, which is why the manifest requests none.
    """
    import json as _json

    from dalmuti4.contracts import Audience, ViewIntent

    sent: list = []
    slack = SlackAdapter(SlackCredentials(signing_secret="s",
                                          bot_token="xoxb"), _config(),
                         http_post=lambda url, token, payload: (
                             sent.append(payload) or {"ok": True, "ts": "1"}))
    text = f"▶️ Turn: U012ABCDEF · {MM_ID_A}"
    mentioned = "▶️ Turn: <@U012ABCDEF> · " + MM_ID_A

    ack = _json.loads(slack.acknowledge(InboundRequest(
        platform="slack", headers={},
        body=urllib.parse.urlencode({
            "command": "/dalmuti", "text": "status", "user_id": "U",
            "channel_id": DM, "team_id": "T", "trigger_id": "g"}).encode(),
        received_at=""), text))
    slack.deliver(ViewIntent(kind="post_public", audience=Audience.PUBLIC,
                             channel_id="C", recipient_id=None, text=text,
                             actions=(), game_version=1))

    assert ack["text"] == mentioned, ack
    assert sent[0]["text"] == mentioned, sent
    assert ack["text"] == sent[0]["text"], (
        "one contract on Slack: the ack and the board render identically")


# --- confirm-only: the Jester's rendering ----------------------------------


def test_a_jester_renders_as_rank_13_on_every_surface() -> None:
    """Confirmed pre-existing and uniform, not introduced here. `hand_inline`
    is the single helper behind the hand verb, the prompt's hand line, the pile,
    the recap and this summary, and it deliberately keeps rank NUMBERS because
    they are what the buttons and the typed commands use. A Jester is rank 13
    (`engine.deck.JESTER_RANK`), so it reads as `13` everywhere or nowhere.
    """
    from dalmuti4.contracts import GameView as _GV
    from dalmuti4.engine.deck import JESTER_RANK

    assert JESTER_RANK == 13
    hand = {12: 1, JESTER_RANK: 1}
    view = _GV(game_id=GAME_ID, game_version=1, audience_id="p0",
               surface=Surface.HAND)

    inline = presentation.hand_inline(hand)
    hand_view = presentation.render_hand(view, hand).text
    summary = presentation.render_status(
        view, {"variant": "great-dalmuti", "seats": ["p0"]}, hand)

    assert inline == "`12 · 13`"
    assert inline in hand_view, hand_view
    assert inline in summary, (
        f"status must render a hand exactly as the hand verb does, or the two "
        f"tell one player two stories; got {summary!r}")


# --- render_view SEAM pins -------------------------------------------------
#
# Every FIX 6/7 token test calls a `presentation` renderer DIRECTLY, so all of
# them stay green while `render_view` — the one place production builds an
# intent — stops threading the argument. That gap let a clobber remove the
# board's code, the picker's code, the prompt's code AND the prompt's whole
# "This trick:" wiring, with exactly one test noticing. These pin the SEAM: a
# coded record in, a rendered intent out.


def _coded_record(state: dict) -> GameRecord:
    return GameRecord(GAME_ID, 7, Variant.GREAT_DALMUTI, "active", state, CODE)


class _RenderRepo(_Repo):
    """A `_Repo` that can also answer the play-log reads `render_view`
    makes, so a rendered prompt carries its recap and its trick number instead
    of silently degrading to none."""

    def __init__(self, state: dict, leads: int = 0) -> None:
        super().__init__(state)
        self.leads = leads

    def plays_from(self, game_id, round_number, from_sequence, limit=12):
        return (), False

    def lead_sequences(self, game_id, round_number):
        return tuple(range(1, self.leads + 1))


def _rendered(view_surface, state: dict, audience: str, *,
              leads: int = 0) -> object:
    from dalmuti4.contracts import GameView as _GV

    repo = _RenderRepo(state, leads)
    record = _coded_record(state)
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    try:
        return http_api.render_view(
            _GV(game_id=GAME_ID, game_version=7, audience_id=audience,
                surface=view_surface), TABLE_CHANNEL, record)
    finally:
        c.bind_repository(prior)


def test_render_view_puts_the_code_on_the_board() -> None:
    """FIX 7 A2 at the seam. The board is the one PUBLIC place a player can
    look the code up once their DM has scrolled away, and `render_view` is the
    only place production builds a board intent."""
    intent = _rendered(Surface.BOARD, _playing_state(), "channel")

    assert f"· `{CODE}`" in intent.text.splitlines()[0], intent.text


def test_render_view_puts_the_code_in_the_turn_prompts_hint() -> None:
    """FIX 7 at the seam. The hint prints a command a player retypes, and a
    32-character hex id is not a thing anyone carries to a keyboard."""
    intent = _rendered(Surface.TURN_PROMPT, _playing_state(), "p0")

    assert f"<count> [wilds] {CODE}`" in intent.text, intent.text
    assert GAME_ID not in intent.text, (
        f"the hex id must not appear once the game has a code; got "
        f"{intent.text!r}")


def test_render_view_puts_the_code_in_the_taxation_pickers_hint() -> None:
    """FIX 7B/B5 at the seam. The picker is a DM too, and its typed escape
    hatch needs the same token the turn prompt's does."""
    state = _paused_taxation_state()
    owing = sorted(int(s) for s in state["taxation_window"])

    intent = _rendered(Surface.TURN_PROMPT, state, state["seats"][owing[0]])

    assert "Taxation:" in intent.text, (
        f"premise: this seat must be rendered the picker; got {intent.text!r}")
    assert f"/dalmuti tax <rank> [rank] {CODE}" in intent.text, intent.text


def test_render_view_threads_the_current_trick_number_into_the_prompt() -> None:
    """The standing trick's number comes from the play log at the render_view
    seam: the lead count IS the current trick's number, and a log that cannot
    answer degrades to the unnumbered header rather than dropping the prompt.
    """
    intent = _rendered(Surface.TURN_PROMPT, _playing_state(), "p0",
                       leads=2)

    assert "Current Trick (2) to beat: `9 9` — played by p1" in intent.text, (
        f"the prompt must number the trick from the log's lead count; got "
        f"{intent.text!r}")


# --- FIX 8c: the roster ----------------------------------------------------
#
# Live report: during the endgame the summary showed turn + pile + an empty hand
# and nothing else, so a correctly-grinding endgame read as "stuck with a single
# player left". Per-seat counts are what tell those two apart.


def _endgame_state() -> dict:
    """A mid-endgame table: two seats finished, one to act, roles assigned."""
    return {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1", "p2", "p3", "p4"],
        "hands": {"0": {"6": 6}, "1": {}, "2": {"9": 2}, "3": {"4": 1},
                  "4": {}},
        "trick_state": "trick_live", "current_seat": 0,
        "consecutive_passes": 0, "seats_holding_cards": [0, 2, 3],
        "last_seat_to_play": 2, "finish_order": [4, 1],
        "pile": {"is_open": False, "rank": 9, "count": 2, "played_by_seat": 2},
        "round_number": 4, "round_limit": 4, "play_sequence": 40,
        "seat_last_sequence": {"0": 30}, "manual_pass": True,
        "roles": [
            {"seat_index": 0, "role_name": "Greater Peon",
             "rank_in_hierarchy": 4},
            {"seat_index": 1, "role_name": "Lesser Peon",
             "rank_in_hierarchy": 3},
            {"seat_index": 2, "role_name": "Merchant",
             "rank_in_hierarchy": 2},
            {"seat_index": 3, "role_name": "Lesser Dalmuti",
             "rank_in_hierarchy": 1},
            {"seat_index": 4, "role_name": "Greater Dalmuti",
             "rank_in_hierarchy": 0},
        ],
    }


def _seat_lines(text: str) -> list[str]:
    """The seats heading and its numbered rows, out of any rendering."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines)
                 if line.startswith(presentation.EMOJI_SEATS))
    out = [lines[start]]
    for line in lines[start + 1:]:
        if not re.match(r"^\d+\. ", line):
            break
        out.append(line)
    return out


def test_the_status_roster_is_character_identical_to_the_boards() -> None:
    """Mirror discipline as an EQUALITY, which is the only form that cannot
    drift: one state in, and the roster the DM shows is the roster the channel
    shows — roles, badges, "finished", and the ▶️ marker included."""
    from dalmuti4.contracts import GameView as _GV
    from dalmuti4.engine import game as _eg

    state = _endgame_state()
    projection = _eg.public_projection(state)
    board_view = _GV(game_id=GAME_ID, game_version=7, audience_id="channel",
                     surface=Surface.BOARD)
    dm_view = _GV(game_id=GAME_ID, game_version=7, audience_id="p0",
                  surface=Surface.TURN_PROMPT)

    board = presentation.render_board(board_view, projection,
                                      game_token=CODE).text
    summary = presentation.render_status(dm_view, projection, {6: 6},
                                         game_token=CODE)

    assert _seat_lines(summary) == _seat_lines(board), (
        f"the DM summary and the channel board must tell one story;\n"
        f"board:  {_seat_lines(board)!r}\nsummary: {_seat_lines(summary)!r}")


def test_the_roster_shows_finished_seats_and_the_seat_to_act() -> None:
    """The two facts the live report was missing: who has gone out, and who the
    table is actually waiting on. Read together they separate a grinding
    endgame from a stuck one."""
    from dalmuti4.contracts import GameView as _GV
    from dalmuti4.engine import game as _eg

    state = _endgame_state()
    summary = presentation.render_status(
        _GV(game_id=GAME_ID, game_version=7, audience_id="p0",
            surface=Surface.TURN_PROMPT),
        _eg.public_projection(state), {6: 6}, game_token=CODE)

    assert "2. p1 (0 pts) — 🎴 Lesser Peon — finished" in summary, summary
    assert "5. p4 (0 pts) — 👑 Greater Dalmuti — finished" in summary, summary
    assert f"1. p0 (0 pts) — 🧹 Greater Peon — 6 cards  {presentation.EMOJI_TURN} to act" \
        in summary, summary


def test_the_roster_sits_between_the_pile_and_your_hand() -> None:
    """Reading order: what the table is, then what you hold. The hand stays
    last so it is next to nothing that could be mistaken for it."""
    from dalmuti4.contracts import GameView as _GV
    from dalmuti4.engine import game as _eg

    state = _endgame_state()
    lines = presentation.render_status(
        _GV(game_id=GAME_ID, game_version=7, audience_id="p0",
            surface=Surface.TURN_PROMPT),
        _eg.public_projection(state), {6: 6}, game_token=CODE).splitlines()

    assert lines[3].startswith(f"{presentation.EMOJI_PILE_LIVE} Pile to beat:")
    assert lines[4].startswith(presentation.EMOJI_SEATS)
    assert lines[-1].startswith("Your hand:")


def test_a_paused_table_shows_the_waiting_line_and_the_roster() -> None:
    """A paused table benefits most from the roster: the turn line names no
    seat at all there, so without the counts a player has nothing to read."""
    from dalmuti4.contracts import GameView as _GV
    from dalmuti4.engine import game as _eg

    state = _paused_taxation_state()
    summary = presentation.render_status(
        _GV(game_id=GAME_ID, game_version=7, audience_id=state["seats"][0],
            surface=Surface.TURN_PROMPT),
        _eg.public_projection(state), {5: 1}, game_token=CODE,
        taxation_owed=len(state["taxation_window"]))

    lines = summary.splitlines()
    assert "still to send cards down." in lines[2], summary
    # Asserted by ORDER, not by index: a paused round still carries an open
    # pile, so the pile line sits between the two.
    assert (lines.index(_seat_lines(summary)[0]) > 1
            and lines[-1].startswith("Your hand:")), summary
    assert len(_seat_lines(summary)) == 1 + len(state["seats"])


def test_the_status_ack_fits_the_message_budget_at_full_size() -> None:
    """The worst case this ack can reach: eight seats (great-dalmuti's max,
    GD-005a) with long display names and roles, a full dealt hand, and a code.
    Measured rather than assumed, because nothing truncates this text — the ack
    is a slash RESPONSE and never passes through `compact_if_oversized`, which
    only guards delivered intents.
    """
    from dalmuti4.contracts import GameView as _GV
    from dalmuti4.engine import game as _eg

    seats = [f"@a-rather-long-mattermost-display-name-{i}" for i in range(8)]
    state = {
        "variant": "great-dalmuti", "seats": seats,
        "hands": {str(i): {r: 1 for r in range(1, 11)} for i in range(8)},
        "current_seat": 0, "round_number": 4, "round_limit": 4,
        "pile": {"is_open": False, "rank": 9, "count": 3, "played_by_seat": 7},
        "roles": [{"seat_index": i, "role_name": "Lesser Dalmuti",
                   "rank_in_hierarchy": i} for i in range(8)],
    }
    summary = presentation.render_status(
        _GV(game_id=GAME_ID, game_version=7, audience_id=seats[0],
            surface=Surface.TURN_PROMPT),
        _eg.public_projection(state),
        {r: 1 for r in range(1, 11)}, game_token=CODE, prompt_resent=True)

    assert len(summary) < presentation.MAX_MESSAGE_CHARS, (
        f"the full-size ack must fit the budget unaided; got {len(summary)} "
        f"against {presentation.MAX_MESSAGE_CHARS}")
