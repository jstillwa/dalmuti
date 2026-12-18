"""Boundary tests for the read-only query verbs `rules`/`hand`, at two
altitudes.

Both verbs are already registered handlers (`commands.HANDLERS`) but, before
this task's router change, fall through the post-load path all the way to
`engine_game.apply_command`, which rejects them as unsupported — a player
asking for the rules or their hand gets an error today. `commands.route()`
now answers both directly, without mutating anything: no `apply_command`, no
`commit_turn` (so no version bump, no receipt, no turn deadline — all three
are written together, only inside `commit_turn`), just a private `GameView`
built from the record already loaded to authorize the command.

Unit level (drives `commands.route()` directly):

* `test_rules_returns_a_private_view_without_committing` — the exact case
  named in this task's brief: an ANY_CHANNEL_MEMBER `rules` query.
* `test_hand_returns_a_private_view_without_committing` — the OWNING_PLAYER
  equivalent, for a seated actor.
* `test_hand_denies_non_seated_actor` — proves the query branch does not
  bypass `authorize`: a non-seated actor asking for `hand` is still denied,
  before the branch this task adds is ever reached.

HTTP boundary level (drives a *signed* Slack payload through
`http_api.handle`, verify -> parse -> route -> render -> deliver):

* `test_rules_command_delivers_the_digest_over_the_boundary` — the vendored
  digest actually reaches the recording transport, addressed to the
  requester; the fast ack stays the "The Rules have been sent via DM."
  pointer, never
  the digest itself (req~q.performance~1's ack-then-deliver split).
* `test_hand_command_delivers_the_players_hand_over_the_boundary` — same
  shape for the requester's own seeded hand, with an explicit check that the
  private delivery is addressed to the requester and not another seat.

The unit-level tests prove `route()` decides correctly; the HTTP-boundary
tests prove that decision actually reaches the platform seam as a delivered
payload, not just as an in-memory `GameView` that nothing renders or sends —
`FakeRepo.load_game` (`tests/support/http_support.py`) is what makes that
delivery possible at all: the render seam (`http_api._load_record`) reads
through it, and its absence would silently drop every view rather than fail
loudly (see the module-level note under `FakeRepo` there).

A third pair of HTTP-boundary tests below covers the guard at
`http_api._deliver_views` (the "only a `pick` supplies a render-narrowing
rank" comment): `pick` and `play` both carry a `rank` arg, but only `pick`'s
own re-rendered TURN_PROMPT may be narrowed to it. A `play`'s side effect —
the NEXT seat's turn prompt, delivered via `pacing.notify_turn` — must never
be narrowed by the rank the PREVIOUS seat happened to play.

* `test_pick_command_delivers_a_turn_prompt_narrowed_to_the_picked_rank_over_the_boundary`
  — a signed `pick` interaction delivers a TURN_PROMPT whose action buttons
  are all `play` tokens for the picked rank, and nothing else.
* `test_play_command_does_not_narrow_the_next_seats_turn_prompt_over_the_boundary`
  — a signed `play` interaction (whose args carry the played rank) delivers
  the NEXT seat's TURN_PROMPT un-narrowed: that seat's own legal reply is
  offered, not filtered down to the rank the previous seat just played (which
  can never itself be a legal reply, since a rank never beats itself — so an
  inverted guard would silently empty the button list instead of merely
  showing the wrong subset).
"""

from __future__ import annotations

import json
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
import http_support as h

from dalmuti4 import commands
from dalmuti4.contracts import GameCommand, GameRecord, Surface, Variant
from dalmuti4.http_api import handle


class _QueryRepo(h.FakeRepo):
    """Extends FakeRepo (create-path only; tests/support/http_support.py) with
    a `commit_turn` the query branch must never reach.

    None of the three existing general-path doubles fit here (ConflictingRepo
    / LimitlessRoundEndRepo in test_gate_dom_command_router.py, _DownRepo in
    test_gate_rt_backing_services.py): all three exist to make commit_turn
    succeed or fail on purpose, which is the opposite of what a read-only path
    needs proof of — that commit_turn is never reached at all. FakeRepo
    already answers find_event_receipt/load_by_channel/write_audit for the
    post-load path via its settable `existing_channel`, so counting
    commit_turn calls here is a smaller addition than adapting one of those
    three or writing a fifth double from scratch.
    """

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.commit_calls = 0

    def commit_turn(self, record: object, expected_version: int, receipt: object,
                    audit_events: tuple, deadline: object = None,
                    play: object = None, retire_board: bool = False) -> object:
        self.commit_calls += 1
        return record


def _command(verb: str, actor_id: str = "p0") -> GameCommand:
    return GameCommand(game_id="", channel_id="C1", actor_id=actor_id, verb=verb,
                       args={}, event_id=f"E-{verb}", platform="slack")


def _seated_game(version: int = 7) -> GameRecord:
    # version=7 (not 1) so a passing "version unchanged" assertion is proof of
    # something, not a coincidence of both sides defaulting to the same value.
    # "variant" must be present in state even though GameRecord.variant also
    # carries it: engine_game.apply_command reads state["variant"] itself
    # (`Variant(str(state["variant"]))`), unconditionally, before it ever looks
    # at command.verb —
    # omit it and a query that (pre-fix) falls through to apply_command dies
    # on a KeyError instead of reaching the "unsupported verb" rejection this
    # RED test is supposed to demonstrate.
    return GameRecord("G-query", version, Variant.GREAT_DALMUTI, "active",
                      {"variant": "great-dalmuti", "seats": ["p0", "p1"],
                       "host_seat": 0, "current_seat": 0})


def test_rules_returns_a_private_view_without_committing() -> None:
    repo = _QueryRepo(h.build_config())
    repo.existing_channel = _seated_game()
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        dispatch = commands.route(_command("rules", actor_id="p0"))
    finally:
        commands.bind_repository(prior)

    assert dispatch.denial is None, dispatch.denial
    assert len(dispatch.views) == 1
    view = dispatch.views[0]
    assert view.surface is Surface.RULES
    assert view.audience_id == "p0"
    # No mutation: game_version on the emitted view is the version already
    # loaded (7), never a bumped 8 — and commit_turn, the sole place route()
    # ever bumps a version, writes a receipt, or writes a turn deadline, was
    # not called at all.
    assert view.game_version == 7
    assert repo.commit_calls == 0, (
        "a query must never reach commit_turn — that call is also the only "
        "place a receipt or turn deadline gets written")


def test_hand_returns_a_private_view_without_committing() -> None:
    repo = _QueryRepo(h.build_config())
    repo.existing_channel = _seated_game()
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        dispatch = commands.route(_command("hand", actor_id="p1"))
    finally:
        commands.bind_repository(prior)

    assert dispatch.denial is None, dispatch.denial
    assert len(dispatch.views) == 1
    view = dispatch.views[0]
    assert view.surface is Surface.HAND
    assert view.audience_id == "p1"
    assert view.game_version == 7
    assert repo.commit_calls == 0


def test_hand_denies_non_seated_actor() -> None:
    """A non-seated actor asking for `hand` must still be denied by
    authorize() — proof the query branch this task adds sits AFTER
    authorization, not in place of it."""
    repo = _QueryRepo(h.build_config())
    repo.existing_channel = _seated_game()
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        dispatch = commands.route(_command("hand", actor_id="p-outsider"))
    finally:
        commands.bind_repository(prior)

    assert dispatch.denial == "denied: hand requires a seated player"
    assert dispatch.views == ()
    assert repo.commit_calls == 0


def _seed_active_game() -> GameRecord:
    """A live two-seat great-dalmuti game with U7 seated at seat 0 — enough
    for both boundary tests below (`rules` is ANY_CHANNEL_MEMBER, `hand` is
    OWNING_PLAYER, and U7 satisfies both). GREAT_DALMUTI is chosen, not
    PRESIDENT, so the delivered digest can be asserted against a real clause id
    (GD-001) rather than a fuzzier "does the word 'clause' appear" check —
    PRESIDENT's vendored digest uses PR-nnn ids instead (rules/president.md)."""
    return GameRecord("G-query", 3, Variant.GREAT_DALMUTI, "active", {
        "variant": "great-dalmuti", "seats": ["U7", "U8"],
        "hands": {"0": {"5": 1, "9": 2}, "1": {"6": 1, "9": 2}},
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
        "trick_state": "trick_open", "current_seat": 0,
        "seats_holding_cards": [0, 1], "consecutive_passes": 0,
        "last_seat_to_play": None, "finish_order": [],
    })


def test_rules_command_delivers_the_digest_over_the_boundary() -> None:
    """A signed `/dalmuti rules` request delivers the real vendored digest —
    not the "The Rules have been sent via DM." ack pointer — privately to the
    requester, over the full verify -> parse -> route -> render -> deliver
    boundary.

    Two separate artifacts are asserted: the ACK (`response`, the HTTP body
    returned within the 500ms budget) stays the fixed confirmation string,
    while the DELIVERY (`sent`, the recording transport's payload log) is
    where the actual digest content shows up, landed there by a later,
    separate call inside `handle()` (req~q.performance~1's ack-then-deliver
    split). A test that only checked `response` would never notice a digest
    that was never delivered at all.
    """
    sent: list[dict] = []
    config = h.build_config()
    adapter = h.slack_adapter(sent=sent)
    repo = h.FakeRepo(config)
    repo.existing_channel = _seed_active_game()
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        # `rules full` asks for the clause digest; plain `rules` answers with
        # the player-facing summary. Both are queries and both must cross the
        # boundary as a real delivered payload, which is this test's subject.
        request = h.slack_request(h.slash_body(
            text="rules full", user_id="U7", channel_id="C1",
            team_id="T_QUERY_RULES"))
        response = handle(request, config, {"slack": adapter}, "POST",
                          "/slack/commands")

        # Ack: the fast ephemeral confirmation, not the digest.
        assert response.status == 200
        ack = json.loads(response.body)
        assert ack["text"] == "✅ The Rules have been sent via DM."

        # Delivery: a real, non-empty follow-up payload carries the digest.
        assert sent, ("the digest must actually reach the recording "
                      "transport, not just exist as an undelivered GameView")
        delivered = sent[-1]["payload"]
        assert delivered["user"] == "U7", (
            "the digest must be addressed to the requester")
        assert "GD-001" in delivered["text"], (
            "the real vendored digest (a genuine clause id), not a stub")
        assert delivered["text"] != "The Rules have been sent via DM.", (
            "delivery must carry real content, not just repeat the ack")

        sent.clear()
        plain = handle(h.slack_request(h.slash_body(
            text="rules", user_id="U7", channel_id="C1",
            team_id="T_QUERY_PLAIN")), config, {"slack": adapter}, "POST",
            "/slack/commands")
        assert plain.status == 200 and sent, (
            "plain `rules` must cross the boundary as its own delivery")
        player_text = sent[-1]["payload"]["text"]
        assert sent[-1]["payload"]["user"] == "U7", (
            "player rules are private to the requester too")
        assert "GD-001" not in player_text, (
            f"plain `rules` must not answer with the clause digest; got "
            f"{player_text[:160]!r}")
        assert "how to play" in player_text.lower(), (
            f"plain `rules` must answer with player-facing rules; got "
            f"{player_text[:160]!r}")
    finally:
        commands.bind_repository(prior)


def test_hand_command_delivers_the_players_hand_over_the_boundary() -> None:
    """A signed `/dalmuti hand` request delivers the requester's own seeded
    hand privately, addressed to them and no one else.

    The recipient check matters independently of content: a hand delivered
    with the right text but the wrong `recipient_id` would DM a private hand
    to the wrong player — a privacy failure a content-only assertion would
    miss entirely.
    """
    sent: list[dict] = []
    config = h.build_config()
    adapter = h.slack_adapter(sent=sent)
    repo = h.FakeRepo(config)
    repo.existing_channel = _seed_active_game()
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        request = h.slack_request(h.slash_body(
            text="hand", user_id="U7", channel_id="C1", team_id="T_QUERY_HAND"))
        response = handle(request, config, {"slack": adapter}, "POST",
                          "/slack/commands")

        assert response.status == 200
        ack = json.loads(response.body)
        assert ack["text"] == "✅ Your hand is on the way."

        assert sent, ("the hand must actually reach the recording "
                      "transport, not just exist as an undelivered GameView")
        delivered = sent[-1]["payload"]
        assert delivered["user"] == "U7", (
            "the hand must be addressed to the requester (seat 0), not "
            "seat 1's U8")
        # Seeded hand for seat 0 (U7): one rank 5, two rank 9s. Rendered as a
        # grouped monospace list of the CARDS (`5 · 9 9`) rather than counts —
        # a hand is read at a glance, and the rank numbers are what the buttons
        # and the `play` command use, so what a player reads is what they type.
        assert "5 · 9 9" in delivered["text"], (
            f"the delivered hand must list the seeded cards; got "
            f"{delivered['text']!r}")
    finally:
        commands.bind_repository(prior)


# --- pick/play render-narrowing boundary ------------------------------------
#
# http_api._deliver_views's guard: `rank_arg = command.args.get("rank") if
# command.verb == "pick" else None`. Both tests below drive an INTERACTION
# payload (a rendered button's action_id/value round-tripped back in, not a
# slash command's text) through the real boundary, since that is how `pick`
# and `play` actually arrive in production (see adapters/slack.py's
# `_parse_action`: a play button's value carries "rank:count", a pick
# button's carries only the rank).


class _PlayThroughRepo(h.FakeRepo):
    """Extends FakeRepo with a `commit_turn` that actually persists.

    `_QueryRepo` above deliberately never persists — a query verb (rules/
    hand/pick) never reaches commit_turn at all, so its `commit_turn` exists
    only to prove it's uncalled. A `play`, by contrast, DOES commit, and
    http_api's delivery of the affected seat's next prompt re-reads the game
    through `load_game` (`http_api._load_record`), which FakeRepo answers
    from `existing_channel`. Without writing the committed record back to
    `existing_channel` here, delivery would render the STALE pre-play state
    (wrong current_seat, wrong pile) instead of what route() actually
    committed — so this override is not optional bookkeeping, it's what
    makes the post-play delivery assertions mean anything.
    """

    def commit_turn(self, record: object, expected_version: int, receipt: object,
                    audit_events: tuple, deadline: object = None,
                    play: object = None, retire_board: bool = False) -> object:
        self.existing_channel = record  # type: ignore[assignment]
        return record

    def clear_deadline(self, game_id: str) -> None:
        pass


def _interaction_body(*, user_id: str, channel_id: str, team_id: str,
                      action_id: str, value: str, trigger_id: str) -> bytes:
    """A Slack block_actions payload shaped exactly like a real button click:
    one action, carrying the (action_id, value) pair `_parse_action`
    (adapters/slack.py) splits back into (verb, args) — the same shape
    `presentation.render_turn_prompt`'s own tokens round-trip through
    (req~q.compatibility~1), reproduced by hand here since this test starts
    from the CLICK, not from a prior render."""
    interaction = {
        "type": "block_actions", "user": {"id": user_id},
        "channel": {"id": channel_id}, "team": {"id": team_id},
        "trigger_id": trigger_id,
        "actions": [{"action_id": action_id, "value": value}],
    }
    return urllib.parse.urlencode(
        {"payload": json.dumps(interaction)}).encode("utf-8")


def _buttons(payload: dict) -> list[dict]:
    """Every action button in a delivered Slack payload, or [] if the prompt
    carried no `blocks` at all (an inverted guard's narrowed-to-nothing
    prompt renders no buttons — see the "no longer playable" branch of
    `presentation.render_turn_prompt`)."""
    return [button for block in payload.get("blocks", ())
            if block["type"] == "actions" for button in block["elements"]]


def test_pick_command_delivers_a_turn_prompt_narrowed_to_the_picked_rank_over_the_boundary() -> None:
    """A signed `pick` interaction (rank "5") delivers U7's own TURN_PROMPT
    narrowed to rank 5 ONLY — proving the `command.verb == "pick"` half of the
    guard: `pick`'s emitted rank arg DOES narrow its own re-rendered prompt.

    U7's seeded hand (`_seed_active_game`, {5: 1, 9: 2}) has three legal
    plays on the open pile spanning two ranks (5:1, 9:1, 9:2) — all three fit
    under MAX_PROMPT_ACTIONS, so an UN-narrowed prompt would offer all three,
    across both ranks. Only the narrowed prompt offers exactly the one rank-5
    play, which is what this test asserts.
    """
    sent: list[dict] = []
    config = h.build_config()
    adapter = h.slack_adapter(sent=sent)
    repo = _QueryRepo(config)
    repo.existing_channel = _seed_active_game()
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        request = h.slack_request(_interaction_body(
            user_id="U7", channel_id="C1", team_id="T_QUERY_PICK",
            action_id="pick:5", value="5", trigger_id="trig-pick-1"))
        response = handle(request, config, {"slack": adapter}, "POST",
                          "/slack/interactions")

        assert response.status == 200
        ack = json.loads(response.body)
        assert ack["text"] == "✅ Choose how many."

        assert sent, "the narrowed prompt must actually reach the transport"
        delivered = sent[-1]["payload"]
        assert delivered["user"] == "U7", (
            "pick's own re-rendered prompt is addressed to the picker")
        action_ids = [b["action_id"] for b in _buttons(delivered)]
        assert action_ids, (
            "rank 5 has a legal play (5:1) in U7's seeded hand, so the "
            "narrowed prompt must not come back empty")
        assert all(a.startswith("play:5") for a in action_ids), (
            f"pick must narrow to rank 5 ONLY, got {action_ids!r} -- a "
            "prompt still carrying rank-9 buttons means the picked rank "
            "was not applied")
        assert "play:9:1" not in action_ids and "play:9:2" not in action_ids

        # A query never commits -- pick's narrowing happens on RE-RENDER of
        # the already-loaded record, not through a mutation.
        assert repo.commit_calls == 0
    finally:
        commands.bind_repository(prior)


def test_play_command_does_not_narrow_the_next_seats_turn_prompt_over_the_boundary() -> None:
    """A signed `play` interaction (U7 leads rank 5, count 1 -- its args carry
    `rank="5"` exactly like a pick's args carry a rank) delivers seat 1's
    (U8's) NEXT turn prompt un-narrowed -- proving the companion half of the
    guard: `play`'s rank arg must NOT narrow anyone's prompt.

    U8's hand ({2: 1}) holds no rank-5 cards at all, so an inverted guard
    (one that narrowed on ANY verb's rank arg, not just pick's) would filter
    U8's one legal reply (2:1, since rank 2 beats the pile U7 just led at
    rank 5) down to nothing -- the delivered prompt would carry zero buttons
    and say "is no longer playable". The correct, un-narrowed prompt carries
    exactly that one legal reply.
    """
    sent: list[dict] = []
    config = h.build_config()
    adapter = h.slack_adapter(sent=sent)
    repo = _PlayThroughRepo(config)
    repo.existing_channel = GameRecord("G-query", 5, Variant.GREAT_DALMUTI,
                                       "active", {
        "variant": "great-dalmuti", "seats": ["U7", "U8"],
        "hands": {"0": {"5": 1, "9": 1}, "1": {"2": 1}},
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
        "trick_state": "trick_open", "current_seat": 0,
        "seats_holding_cards": [0, 1], "consecutive_passes": 0,
        "last_seat_to_play": None, "finish_order": [],
    })
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        request = h.slack_request(_interaction_body(
            user_id="U7", channel_id="C1", team_id="T_QUERY_PLAY",
            action_id="play:5:1", value="5:1", trigger_id="trig-play-1"))
        response = handle(request, config, {"slack": adapter}, "POST",
                          "/slack/interactions")

        assert response.status == 200
        ack = json.loads(response.body)
        # The ack names the set and what seat 0 has left — the whole point of
        # driving this through `handle`: `_confirmation` reads the post-play
        # hand off the Dispatch the router just produced, so a break in that
        # wiring shows up here as a play whose ack cannot say what was played.
        assert ack["text"] == "✅ You played `5`. You have left `9`."

        # Sanity: the play actually committed and advanced the turn -- if it
        # didn't, the rest of this test would be exercising nothing.
        assert repo.existing_channel.state["current_seat"] == 1
        assert repo.existing_channel.state["pile"]["rank"] == 5

        assert sent, ("the next seat's prompt must actually reach the "
                      "transport, not just exist as an undelivered GameView")
        # index 0, not -1: every committed turn now also delivers the public
        # board (C10) AFTER the next seat's prompt, so the prompt is first,
        # not last, in the delivery log.
        delivered = sent[0]["payload"]
        assert delivered["user"] == "U8", (
            "the next-seat prompt goes to U8, whose turn it now is")
        assert "no longer playable" not in delivered["text"], (
            "an inverted guard narrows this prompt to rank 5 -- which U8 "
            "does not hold -- and renders this exact fallback text")
        action_ids = [b["action_id"] for b in _buttons(delivered)]
        assert action_ids, (
            "U8 has a legal reply (rank 2 beats the led rank 5); a guard "
            "that narrowed this prompt to rank 5 would deliver zero buttons"
        )
        assert "play:2:1" in action_ids, (
            f"U8's own legal reply must be offered, got {action_ids!r}")
        assert not any(a.startswith("play:5") for a in action_ids), (
            "must not be narrowed to rank 5 -- the rank U7's play just "
            "carried in its args, not U8's own legal ranks")
    finally:
        commands.bind_repository(prior)


def test_an_off_turn_pick_offers_no_clickable_plays() -> None:
    """A player who is not on turn gets no live-looking prompt to click.

    `render_view`'s TURN_PROMPT branch never consulted `current_seat`, so an
    off-turn `pick` rendered a prompt indistinguishable from a live one --
    "Your turn:" (or "Rank N -- choose how many:") with genuinely clickable
    play buttons. Clicking any of them is refused by `authorize`'s CURRENT_SEAT
    check, so the player is offered controls that exist only to deny them.

    U8 (seat 1) picks while U7 (seat 0) holds the turn. The prompt must carry
    zero actions and must not claim it is U8's turn.
    """
    sent: list[dict] = []
    config = h.build_config()
    adapter = h.slack_adapter(sent=sent)
    repo = _QueryRepo(config)
    repo.existing_channel = _seed_active_game()   # current_seat == 0 == U7
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        request = h.slack_request(_interaction_body(
            user_id="U8", channel_id="C1", team_id="T_QUERY_OFFTURN",
            action_id="pick:9", value="9", trigger_id="trig-pick-offturn"))
        response = handle(request, config, {"slack": adapter}, "POST",
                          "/slack/interactions")
        assert response.status == 200

        assert sent, "the off-turn player must still get an answer"
        delivered = sent[-1]["payload"]
        assert delivered["user"] == "U8"
        assert _buttons(delivered) == [], (
            f"an off-turn prompt must offer nothing to click, got "
            f"{[b['action_id'] for b in _buttons(delivered)]!r} -- every one of "
            "them is denied by authorize's CURRENT_SEAT check"
        )
        assert "Your turn" not in delivered["text"], (
            f"the text must not claim it is U8's turn, got {delivered['text']!r}")
    finally:
        commands.bind_repository(prior)
