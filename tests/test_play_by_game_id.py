"""`/dalmuti play <rank> <count> [game_id]`: taking a turn from the DM the
prompt lives in.

The escape hatch the degraded turn prompt advertises — "type the play command
for anything the buttons cannot show" — lived in a private DM while
`commands.route` resolved every game from `command.channel_id`. A DM is a
channel of its own and holds no game, so the advertised command answered "no
active game in this channel" exactly where it was advertised. The optional
trailing game id closes that: the command names the game instead of relying on
where it was typed.

Nothing about authorization moves with it. A named game is loaded under the
same live-status filter `load_by_channel` applies, and every seat, turn and
legality check downstream runs against it unchanged, so the tests here pin the
refusals as hard as the acceptance.

# oft: test -> req~dom.dalmuti4.command-router~1
# oft: test -> req~sec.access-control~1
# oft: test -> req~q.usability~1
"""

from __future__ import annotations

import json
import urllib.parse
from uuid import uuid4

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
    PlayProposal,
    Surface,
    Variant,
)

GAME_ID = uuid4().hex
"""A real game id, minted the way `route`'s create path mints one, so the
parsing rules are exercised against the shape production actually produces."""

DM_CHANNEL = "C_DM_WITH_THE_BOT"
TABLE_CHANNEL = "C_TABLE"


def _config() -> AppConfig:
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("slack", "mattermost"), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300,
    )


def _active_game() -> dict[str, object]:
    """A two-seat game mid-trick with seat 0 to act.

    Seat 0 holds a pair of 5s over the standing pair of 9s, so the play under
    test is legal on the merits and a refusal in any test below is about
    routing or authorization, never about the cards. It holds a spare card too,
    so the play does not go out and end the round — this suite is about how the
    turn was ROUTED, and a round boundary would replace the state it asserts on.
    """
    return {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1"],
        "hands": {"0": {"5": 2, "8": 1}, "1": {"6": 3}},
        "trick_state": "trick_live",
        "current_seat": 0,
        "consecutive_passes": 0,
        "seats_holding_cards": [0, 1],
        "last_seat_to_play": 1,
        "finish_order": [],
        "pile": {"is_open": False, "rank": 9, "count": 2, "played_by_seat": 1},
        "round_number": 1,
        "round_limit": 4,
        "play_sequence": 3,
        "seat_last_sequence": {"0": 1, "1": 3},
        "manual_pass": True,
    }


class FakeRepo:
    """The repository surface `route()` touches, in memory.

    `load_by_channel` answers ONLY for the table's channel — a DM resolves to
    nothing, exactly as production does — so a test that reaches the game from
    a DM can only have got there by naming it.
    """

    def __init__(self, state: dict[str, object] | None = None,
                 *, live: bool = True) -> None:
        self.record = GameRecord(GAME_ID, 4, Variant.GREAT_DALMUTI, "active",
                                 state if state is not None else _active_game())
        self.live = live
        self.config = _config()
        self.audits: list[object] = []
        self.committed: GameRecord | None = None
        self.plays: list[object] = []
        self.receipts: dict[tuple[str, str], object] = {}

    def find_event_receipt(self, platform: str, event_id: str):
        return self.receipts.get((platform, event_id))

    def record_event_receipt(self, receipt) -> None:
        self.receipts.setdefault((receipt.platform, receipt.event_id), receipt)

    def load_by_channel(self, channel_id: str) -> GameRecord | None:
        if channel_id == TABLE_CHANNEL and self.live:
            return self.record
        return None

    def resolve_installation(self, platform: str, workspace_id: str) -> str | None:
        return "I1" if workspace_id else None

    def load_live_game(self, game_id: str, installation_id=None) -> GameRecord | None:
        if installation_id not in (None, "I1"):
            return None
        if game_id == self.record.game_id and self.live:
            return self.record
        return None

    def channel_of(self, game_id: str) -> str | None:
        return TABLE_CHANNEL if game_id == self.record.game_id else None

    def commit_turn(self, record, expected_version, receipt, audit_events,
                    deadline=None, play=None, retire_board=False):
        self.audits.extend(audit_events)
        self.record_event_receipt(receipt)
        if play is not None:
            self.plays.append(play)
        self.committed = GameRecord(record.game_id, expected_version + 1,
                                    record.variant, record.status, record.state)
        self.record = self.committed
        return self.committed

    def write_audit(self, event) -> None:
        self.audits.append(event)

    def clear_deadline(self, game_id: str) -> None:
        return None


def _bound(repo: object):
    prior = c._repository
    c.bind_repository(repo)  # type: ignore[arg-type]
    return prior


def _play(actor: str, *, game_id: str | None = GAME_ID,
          channel: str = DM_CHANNEL, event: str = "E-play") -> GameCommand:
    args = {"rank": "5", "count": "2", "workspace_id": "W1"}
    if game_id is not None:
        args["game_id"] = game_id
    return GameCommand(game_id="", channel_id=channel, actor_id=actor,
                       verb="play", args=args, event_id=event,
                       platform="slack")


# --- the wire grammar, in both adapters -----------------------------------


def _slack_play(text: str) -> GameCommand:
    body = urllib.parse.urlencode({
        "command": "/dalmuti", "text": text, "user_id": "U_P0",
        "channel_id": DM_CHANNEL, "team_id": "T_WS", "trigger_id": "trig-1",
    }).encode("utf-8")
    adapter = SlackAdapter(
        SlackCredentials(signing_secret="s", bot_token="xoxb-test"), _config(),
        http_post=lambda url, headers, payload: {"ok": True})
    return adapter.to_command(InboundRequest(
        platform="slack", headers={}, body=body,
        received_at="2026-08-17T00:00:00Z"))


def _mattermost_play(text: str) -> GameCommand:
    body = urllib.parse.urlencode({
        "token": "tok", "command": "/dalmuti", "text": text,
        "user_id": "u_p0", "channel_id": DM_CHANNEL, "team_id": "t_ws",
        "trigger_id": "trig-1", "post_id": "",
    }).encode("utf-8")
    adapter = MattermostAdapter(
        MattermostCredentials(webhook_token="tok", bot_token="bot",
                              base_url="https://mm.test",
                              public_base_url="https://svc.test"),
        _config(),
        http_post=lambda url, headers, payload: {"id": "post-1"},
        http_get=lambda url, token: {"id": "bot-id"})
    return adapter.to_command(InboundRequest(
        platform="mattermost", headers={}, body=body,
        received_at="2026-08-17T00:00:00Z"))


def test_both_adapters_read_the_trailing_game_id_off_a_typed_play() -> None:
    """The grammar is one grammar. A player who learns `/dalmuti play 5 2
    <game id>` on Mattermost must not find it silently ignored on Slack, so
    the two adapters are asserted against the SAME text in the same test —
    parity that a per-adapter test file cannot state.
    """
    for name, command in (("slack", _slack_play(f"play 5 2 {GAME_ID}")),
                          ("mattermost", _mattermost_play(f"play 5 2 {GAME_ID}"))):
        assert command.verb == "play", f"{name}: {command!r}"
        assert command.args.get("rank") == "5", f"{name}: {command.args!r}"
        assert command.args.get("count") == "2", f"{name}: {command.args!r}"
        assert command.args.get("game_id") == GAME_ID, (
            f"{name}: the trailing token must reach route as the game to act "
            f"on; got {command.args!r}")
        assert command.game_id == "", (
            f"{name}: the routing id rides in args. `GameCommand.game_id` is a "
            f"freshness CLAIM route checks against the channel's live game, and "
            f"filling it from typed text would make every DM-typed play refuse "
            f"itself as a game mismatch; got {command.game_id!r}")


def test_a_bare_integer_in_the_third_position_is_the_wild_count() -> None:
    """A game id is `uuid4().hex` or a word-plus-three-digits code and so is
    never a bare integer. That is the whole disambiguation rule, and it is
    what lets the third position carry the wild count: `play 5 2 1` plays two
    5s plus one Jester and names no game called "1", on either platform
    (review v42, codex #2 — the typed fallback can now express the
    wild-assisted sets only buttons used to carry).
    """
    for name, command in (("slack", _slack_play("play 5 2 1")),
                          ("mattermost", _mattermost_play("play 5 2 1"))):
        assert command.args.get("wilds") == "1", (
            f"{name}: the bare integer is the wild count; got {command.args!r}")
        assert "game_id" not in command.args, (
            f"{name}: a bare integer names no game; got {command.args!r}")


def test_a_typed_play_reads_wilds_and_the_game_together() -> None:
    """The full typed form — `play <rank> <count> <wilds> <game>` — keeps
    every position: the wild count is read, the game token still rides last,
    and a code-shaped third token without a wild count is still the game
    (the strict `_is_game_shaped` split, same on both platforms)."""
    for name, command in (
            ("slack", _slack_play(f"play 5 2 1 {GAME_ID}")),
            ("mattermost", _mattermost_play(f"play 5 2 1 {GAME_ID}"))):
        assert command.args.get("wilds") == "1", (
            f"{name}: got {command.args!r}")
        assert command.args.get("game_id") == GAME_ID, (
            f"{name}: got {command.args!r}")
    for name, command in (
            ("slack", _slack_play(f"play 5 2 {GAME_ID}")),
            ("mattermost", _mattermost_play(f"play 5 2 {GAME_ID}"))):
        assert "wilds" not in command.args, (
            f"{name}: no wilds token typed; got {command.args!r}")
        assert command.args.get("game_id") == GAME_ID, (
            f"{name}: got {command.args!r}")


def test_a_typed_play_with_no_trailing_token_still_routes_by_channel() -> None:
    """The three-token form is unchanged. It is what every player types in the
    game's own channel, and it must keep resolving the channel's live game."""
    for name, command in (("slack", _slack_play("play 5 2")),
                          ("mattermost", _mattermost_play("play 5 2"))):
        assert command.args.get("rank") == "5" and command.args.get("count") == "2", (
            f"{name}: {command.args!r}")
        assert "game_id" not in command.args, f"{name}: {command.args!r}"


# --- routing ---------------------------------------------------------------


def test_a_named_game_is_reached_from_a_channel_that_holds_no_game() -> None:
    """The whole point: the command works where the prompt that advertises it
    lives. `load_by_channel` answers nothing for the DM, so a committed turn
    here proves the game was resolved by NAME."""
    repo = FakeRepo()
    prior = _bound(repo)
    try:
        dispatch = c.route(_play("p0"), now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is None, dispatch.denial
    assert repo.committed is not None, "the named game must actually commit"
    assert repo.committed.state["pile"] == {
        "is_open": False, "rank": 5, "count": 2, "played_by_seat": 0}, (
        f"the engine must have applied the play to the NAMED game; got "
        f"{repo.committed.state['pile']!r}")


def test_named_game_auto_pass_keeps_installation_identity() -> None:
    """A nested forced pass retains the named command's authenticated tenant."""
    state = _active_game()
    state["manual_pass"] = False
    repo = FakeRepo(state)
    prior = _bound(repo)
    try:
        dispatch = c.route(_play("p0"), now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is None, dispatch.denial
    assert repo.record.version == 6, (
        "the named play and its forced pass must both commit")
    assert [play.action for play in repo.plays] == ["play", "auto_pass"]


def test_a_named_game_routed_play_writes_its_event_receipt() -> None:
    """A named-game play sits inside the event-receipt boundary exactly like a
    channel-routed one — it advances state, so a platform redelivery must
    replay the outcome rather than apply the turn twice."""
    repo = FakeRepo()
    prior = _bound(repo)
    try:
        first = c.route(_play("p0"), now="2026-08-17T00:00:00Z")
        version_after_first = repo.record.version
        replay = c.route(_play("p0"), now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)

    assert first.denial is None, first.denial
    assert ("slack", "E-play") in repo.receipts, (
        f"the accepted turn must consume its event id; got "
        f"{sorted(repo.receipts)!r}")
    assert replay.denial is None and replay.views == (), (
        f"a redelivery must replay the acceptance and apply nothing; got "
        f"{replay!r}")
    assert repo.record.version == version_after_first, (
        "a redelivered named-game play must not commit a second turn")


def test_naming_a_game_you_hold_no_seat_in_is_refused() -> None:
    """A game id is not a capability. It appears in a private prompt, but a
    prompt can be forwarded, so the id must buy nothing: the actor is
    authorized against the NAMED game's roster exactly as against the
    channel's, and a stranger is refused with the standard denial and commits
    nothing (req~sec.access-control~1)."""
    repo = FakeRepo()
    prior = _bound(repo)
    try:
        dispatch = c.route(_play("stranger", event="E-stranger"),
                           now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is not None, "a non-seated actor must be refused"
    assert repo.committed is None, "a refused play must commit nothing"
    assert [getattr(a, "outcome", "") for a in repo.audits] == ["denied"], (
        f"the denial must be audited like any other; got {repo.audits!r}")


def test_naming_a_game_it_is_not_your_turn_in_is_refused() -> None:
    """Seated is not enough. The turn check is the engine's and runs unchanged
    against a named game."""
    repo = FakeRepo()
    prior = _bound(repo)
    try:
        dispatch = c.route(_play("p1", event="E-offturn"),
                           now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)

    assert dispatch.denial == "denied: it is not your turn", dispatch.denial
    assert repo.committed is None, "a refused play must commit nothing"


def test_an_unknown_game_id_is_refused_in_words_not_a_traceback() -> None:
    """A mistyped or expired id is an ordinary player mistake. It must produce
    a refusal a player can read and act on — never an exception escaping
    route() into the HTTP catch-all as an internal error, which is what an
    unguarded lookup would do."""
    repo = FakeRepo()
    prior = _bound(repo)
    try:
        dispatch = c.route(_play("p0", game_id="not-a-real-game",
                                 event="E-unknown"),
                           now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is not None, "an unknown game must be refused"
    assert "game" in dispatch.denial.lower(), (
        f"the refusal must name what was not found; got {dispatch.denial!r}")
    assert "channel" not in dispatch.denial.lower(), (
        f"the player named a GAME, so answering about their channel explains "
        f"nothing — that answer is the defect this command exists to fix; got "
        f"{dispatch.denial!r}")
    assert repo.committed is None


def test_a_named_game_that_has_ended_is_no_longer_reachable() -> None:
    """`load_live_game` carries `load_by_channel`'s own status filter, so a
    cancelled or completed game is unreachable by name for the same reason it
    is unreachable by channel. A game id that outlives its game must not
    reopen it."""
    repo = FakeRepo(live=False)
    prior = _bound(repo)
    try:
        dispatch = c.route(_play("p0", event="E-dead"),
                           now="2026-08-17T00:00:00Z")
    finally:
        c.bind_repository(prior)

    assert dispatch.denial is not None, "a dead game must not accept a play"
    assert repo.committed is None


def test_a_named_games_views_go_to_the_games_channel_not_the_dm() -> None:
    """The public board belongs in the game's channel. Delivering it to the DM
    the command was typed in would post the table's board to one player AND
    record the DM as the board's channel (`_save_board`), after which every
    later board update targets the DM for the life of the game."""
    repo = FakeRepo()
    prior = _bound(repo)
    try:
        resolved = http_api._delivery_channel(_play("p0"))
        plain = http_api._delivery_channel(
            _play("p0", game_id=None, channel=TABLE_CHANNEL))
        unknown = http_api._delivery_channel(
            _play("p0", game_id="not-a-real-game"))
    finally:
        c.bind_repository(prior)

    assert resolved == TABLE_CHANNEL, (
        f"a named game's views belong in its own channel; got {resolved!r}")
    assert plain == TABLE_CHANNEL, (
        f"a command that names no game keeps delivering where it was typed; "
        f"got {plain!r}")
    assert unknown is None, (
        f"an unresolvable channel must SUPPRESS delivery rather than fall back "
        f"to the DM, which is the write that poisons the board row; got "
        f"{unknown!r}")


# --- the prompt that advertises it ----------------------------------------


def _prompt_view() -> GameView:
    return GameView(game_id=GAME_ID, game_version=4, audience_id="p0",
                    surface=Surface.TURN_PROMPT)


def _many_ranks() -> tuple[PlayProposal, ...]:
    """More distinct playable ranks than one prompt can carry as buttons."""
    return tuple(
        PlayProposal(variant=Variant.GREAT_DALMUTI, seat_index=0, rank=rank,
                     count=1, wilds=0)
        for rank in range(1, presentation.MAX_PROMPT_ACTIONS + 4))


def test_the_rank_picker_prints_the_command_that_reaches_the_hidden_ranks() -> None:
    """The picker shows five ranks; the rest are reachable only by typing. The
    prompt is a DM, so the command it prints must be the one that WORKS in a
    DM — the game id filled in, ready to type, not a bare `play` the router
    would answer "no active game in this channel"."""
    intent = presentation.render_turn_prompt(
        _prompt_view(), {r: 1 for r in range(1, 9)}, _many_ranks(),
        pile={"is_open": True})

    assert intent.audience.value == "private", (
        "the game id may be printed only where the prompt is private")
    assert f"/dalmuti play <rank> <count> [wilds] {GAME_ID}" in intent.text, (
        f"the picker must print the ready-to-type command with THIS game's id; "
        f"got {intent.text!r}")
    assert "DM" in intent.text, (
        f"the command's whole point is that it works here, in the DM the "
        f"prompt was delivered to — say so; got {intent.text!r}")


def test_the_pickers_count_step_prints_the_command_with_the_rank_filled_in() -> None:
    """Second step, same escape hatch. The rank is already chosen by the time
    this note is rendered, so printing `<rank>` here would make a player
    re-derive something the prompt already knows."""
    plays = tuple(
        PlayProposal(variant=Variant.GREAT_DALMUTI, seat_index=0, rank=11,
                     count=count, wilds=0)
        for count in range(1, presentation.MAX_PROMPT_ACTIONS + 3))
    intent = presentation.render_turn_prompt(
        _prompt_view(), {11: 11}, plays, pile={"is_open": True},
        picked_rank=11)

    assert f"/dalmuti play 11 <count> [wilds] {GAME_ID}" in intent.text, (
        f"the overflow note must print the command with the chosen rank and "
        f"this game's id; got {intent.text!r}")


def test_every_prompt_offers_the_typed_route_under_its_buttons() -> None:
    """Reported from live play: the escape hatch appeared only when the picker
    overflowed, so a player who wanted to type — because the buttons were
    awkward on their client, or because they knew the set they wanted — had no
    way to learn the command existed. It is now standing, on the ordinary
    shape as much as the degraded ones.
    """
    plays = (PlayProposal(variant=Variant.GREAT_DALMUTI, seat_index=0, rank=5,
                          count=2, wilds=0),)
    intent = presentation.render_turn_prompt(
        _prompt_view(), {5: 2}, plays,
        pile={"is_open": False, "rank": 9, "count": 2})
    lines = intent.text.splitlines()

    assert lines[-1] == (
        f"⌨️ Or type: `/dalmuti play <rank> <count> [wilds] {GAME_ID}` — works here "
        f"in this DM."), lines[-1]
    assert lines[-2] == "Choose your play:", (
        f"the caption still names the buttons; the hint is the alternative "
        f"under it; got {lines[-2]!r}")


def test_an_overflow_message_replaces_the_generic_hint() -> None:
    """One hint per prompt, and the most specific wins. The overflow lines
    already print the command WITH the rank filled in and say exactly what is
    out of reach; a generic hint beside them would print the same command
    twice, differing only in being less useful."""
    ranks = tuple(
        PlayProposal(variant=Variant.GREAT_DALMUTI, seat_index=0, rank=rank,
                     count=1, wilds=0)
        for rank in range(1, presentation.MAX_PROMPT_ACTIONS + 4))
    counts = tuple(
        PlayProposal(variant=Variant.GREAT_DALMUTI, seat_index=0, rank=11,
                     count=count, wilds=0)
        for count in range(1, presentation.MAX_PROMPT_ACTIONS + 3))

    picker = presentation.render_turn_prompt(
        _prompt_view(), {r: 1 for r in range(1, 9)}, ranks,
        pile={"is_open": True}).text
    second = presentation.render_turn_prompt(
        _prompt_view(), {11: 11}, counts, pile={"is_open": True},
        picked_rank=11).text

    for label, text in (("rank picker", picker), ("count picker", second)):
        assert "Or type:" not in text, (
            f"{label}: the overflow line is the hint here; got {text!r}")
        assert text.count("/dalmuti play") == 1, (
            f"{label}: exactly one printed command per prompt; got {text!r}")


def test_a_seat_with_no_legal_play_is_not_invited_to_type_one() -> None:
    """Judgment call, and the same rule the pass button follows: a control —
    or an instruction — that exists only to be refused is worse than none.
    This shape has just said nothing in the hand beats the pile, so offering a
    way to type a play contradicts the sentence above it."""
    intent = presentation.render_turn_prompt(
        _prompt_view(), {12: 1}, (),
        pile={"is_open": False, "rank": 3, "count": 1})

    assert "Or type:" not in intent.text, intent.text
    assert intent.text.splitlines()[-1] == (
        "Nothing in your hand beats that. You can only pass.")


def test_a_vanished_rank_still_offers_the_typed_route() -> None:
    """The picker's second step when the table moved under it: this shape
    carries no play buttons at all, so the typed command is the ONLY way left
    to act. Skipping the hint here would leave a prompt that can do nothing."""
    intent = presentation.render_turn_prompt(
        _prompt_view(), {5: 2},
        (PlayProposal(variant=Variant.GREAT_DALMUTI, seat_index=0, rank=5,
                      count=2, wilds=0),),
        pile={"is_open": False, "rank": 9, "count": 2}, picked_rank=7)

    assert "no longer playable" in intent.text, intent.text
    assert intent.text.splitlines()[-1].startswith("⌨️ Or type:"), intent.text


def test_the_standing_hint_round_trips_through_both_adapters() -> None:
    """The same round-trip the overflow hint gets: what the prompt prints is
    what a player types, so the two ends are asserted against each other."""
    plays = (PlayProposal(variant=Variant.GREAT_DALMUTI, seat_index=0, rank=5,
                          count=2, wilds=0),)
    text = presentation.render_turn_prompt(
        _prompt_view(), {5: 2}, plays,
        pile={"is_open": False, "rank": 9, "count": 2}).text
    typed = (text.splitlines()[-1].split("`")[1]
             .removeprefix("/dalmuti ")
             .replace("<rank>", "5").replace("<count>", "2")
             .replace("[wilds] ", ""))

    for name, command in (("slack", _slack_play(typed)),
                          ("mattermost", _mattermost_play(typed))):
        assert command.args.get("rank") == "5", f"{name}: {command.args!r}"
        assert command.args.get("count") == "2", f"{name}: {command.args!r}"
        assert command.args.get("game_id") == GAME_ID, (
            f"{name}: the standing hint must parse back into a named game; "
            f"got {command.args!r}")


def test_the_printed_command_round_trips_through_both_adapters() -> None:
    """The literal string the prompt prints is the literal string a player
    types. Asserting the two ends against each other is what stops the hint
    drifting into an example no parser accepts — the failure mode of every
    documented-but-untested command form.
    """
    intent = presentation.render_turn_prompt(
        _prompt_view(), {r: 1 for r in range(1, 9)}, _many_ranks(),
        pile={"is_open": True})
    typed = next(
        line.split("`/dalmuti ")[1].split("`")[0]
        for line in intent.text.splitlines() if "`/dalmuti play" in line
    ).replace("<rank>", "7").replace("<count>", "1").replace("[wilds] ", "")

    for name, command in (("slack", _slack_play(typed)),
                          ("mattermost", _mattermost_play(typed))):
        assert command.verb == "play", f"{name}: {command!r}"
        assert command.args.get("rank") == "7", f"{name}: {command.args!r}"
        assert command.args.get("count") == "1", f"{name}: {command.args!r}"
        assert command.args.get("game_id") == GAME_ID, (
            f"{name}: the prompt printed a command its own adapter cannot "
            f"parse back into a named game; got {command.args!r}")


def test_help_documents_the_optional_game_id() -> None:
    """`help` is derived from the handler table, so an argument that exists on
    the wire and nowhere in the help is an argument players cannot discover —
    the same gap `create`'s round count left (D-019)."""
    assert "[game]" in c.VERB_ARGUMENTS["play"], (
        f"the typed play grammar must be documented; got "
        f"{c.VERB_ARGUMENTS['play']!r}")
    assert "`/dalmuti play <rank> <count> [wilds] [game]`" in c.help_text()


def test_the_leak_gate_still_sees_no_card_in_a_game_id() -> None:
    """A game id is 32 hex characters and carries digits. It is printed only on
    a PRIVATE surface, but the assertion is worth pinning: if a future surface
    ever carries one publicly, the hex run must not read as a card rank.
    """
    intent = presentation.render_turn_prompt(
        _prompt_view(), {r: 1 for r in range(1, 9)}, _many_ranks(),
        pile={"is_open": True})
    tokens = presentation._card_identity_candidates(intent.text)

    assert GAME_ID not in tokens, (
        f"the game id must not be read as a card numeral; got {sorted(tokens)!r}")


def test_a_named_game_command_is_json_safe_end_to_end() -> None:
    """The id travels as an ordinary arg. Pinned because `args` is serialized
    into audit detail and receipts, and a value that cannot round-trip through
    JSON would fail the commit rather than the parse."""
    command = _play("p0")
    assert json.loads(json.dumps(command.args))["game_id"] == GAME_ID
