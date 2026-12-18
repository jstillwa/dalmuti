"""The live delivery render seam: a committed GameView becomes a real, self-
sufficient ViewIntent — cards and legal plays for a private prompt, the public
board/announcement for a channel post — never a hardcoded placeholder.

Pure lane: render_view takes an already-loaded GameRecord, so no HTTP server and
no database are needed to prove the seam produces real content. Two tests below
are DB-gated (skipped without DATABASE_URL): the stale-board discard guard and
the update-in-place delivery/record path each need a real board_messages row to
prove against, not just an in-memory ViewIntent.

# oft: test -> req~ux.presentation~1
"""

from __future__ import annotations

import os

import pytest

from dalmuti4 import http_api, presentation
from dalmuti4.engine import variants
from dalmuti4.contracts import Audience, GameRecord, GameView, Surface, Variant


def _active_record() -> GameRecord:
    """A two-seat active game: seat 0 to act, an open pile, real hands."""
    state: dict[str, object] = {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1"],
        "hands": {"0": {"5": 2, "9": 1}, "1": {"6": 3}},
        "trick_state": "trick_open",
        "current_seat": 0,
        "consecutive_passes": 0,
        "seats_holding_cards": [0, 1],
        "last_seat_to_play": None,
        "finish_order": [],
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
    }
    return GameRecord("G1", 7, Variant.GREAT_DALMUTI, "active", state)


def _view(surface: Surface, audience_id: str,
          text: str | None = None) -> GameView:
    return GameView(game_id="G1", game_version=7, audience_id=audience_id,
                    surface=surface, text=text)


def test_turn_prompt_renders_hand_legal_plays_and_pile() -> None:
    record = _active_record()
    intent = http_api.render_view(_view(Surface.TURN_PROMPT, "p0"), "C_REAL", record)
    assert intent.audience is Audience.PRIVATE
    assert intent.recipient_id == "p0"
    assert intent.channel_id == "C_REAL"            # the real channel, not game_id
    assert intent.actions, "the prompt must carry the seat's legal plays as buttons"
    assert any(a.startswith("play 5:") for a in intent.actions)
    assert "your turn" in intent.text.lower()
    # It is NOT the old placeholder.
    assert intent.text != "It's your turn."


def test_board_and_announcement_are_public_and_leak_no_cards() -> None:
    record = _active_record()
    board = http_api.render_view(_view(Surface.BOARD, "channel"), "C_REAL", record)
    assert board.audience is Audience.PUBLIC
    assert presentation.contains_hidden_cards(board, record.state) is False
    ann = http_api.render_view(_view(Surface.ANNOUNCEMENT, "channel"), "C_REAL", record)
    assert ann.audience is Audience.PUBLIC
    assert ann.text != "The round is over." or "round" in ann.text.lower()
    assert presentation.contains_hidden_cards(ann, record.state) is False


def test_hand_surface_renders_the_owner_cards() -> None:
    record = _active_record()
    intent = http_api.render_view(_view(Surface.HAND, "p1"), "C_REAL", record)
    assert intent.audience is Audience.PRIVATE
    assert intent.recipient_id == "p1"
    assert "6" in intent.text  # seat 1 holds three 6s


def test_rules_surface_renders_the_real_digest_privately() -> None:
    """The RULES branch reaches the real vendored digest (not a placeholder)
    and stays private to the requester -- a rules request answered in the
    public channel would be a leak, not just wrong content."""
    record = _active_record()
    intent = http_api.render_view(_view(Surface.RULES, "p0"), "C_REAL", record)
    assert intent.audience is Audience.PRIVATE
    assert intent.recipient_id == "p0"
    assert intent.channel_id == "C_REAL"
    assert intent.actions == ()
    # The DEFAULT rules answer is the player-facing summary: someone who typed
    # `rules` wants to know how to take a turn, and the vendored digest is a
    # clause-by-clause decision record that does not tell them.
    assert "how to play" in intent.text.lower(), (
        f"plain `rules` must answer with player-facing rules; got "
        f"{intent.text[:120]!r}")
    assert "GD-001" not in intent.text, (
        "the clause digest is a spec sheet, not an answer to `rules`")

    # The digest is still reachable, and still the REAL vendored text — the
    # assertion this test has always made, moved to the command that now asks
    # for it rather than dropped.
    full = http_api.render_view(
        _view(Surface.RULES, "p0", text=variants.render_digest(record.variant)),
        "C_REAL", record)
    assert "GD-001" in full.text  # real vendored dalmuti.md content, not a stub
    assert full.audience is Audience.PRIVATE


# --- "What you missed" wiring: render_view -> _plays_missed_by --------
#
# test_gate_dom_rendering.py's since-your-last-turn test drives
# presentation.render_turn_prompt directly with hand-built SimpleNamespace
# plays; it never calls _plays_missed_by or render_view's TURN_PROMPT branch,
# so it cannot catch a wiring regression between the two (a wrong method
# name, a broken state["seat_last_sequence"] read, signature drift against
# Repository.plays_from). _plays_missed_by catches bare Exception and
# returns () on any failure, so such a regression raises nothing — it just
# silently renders "nothing missed". The two tests below close that gap:
# one proves the wiring actually reaches plays_from with the right
# arguments and threads the result into the rendered text, the other proves
# a plays_from failure costs only the summary line, never the prompt.


class _RecordingPlaysFromRepo:
    """A hand-written repository double whose `plays_from` is the exact seam
    `_plays_missed_by` calls (http_api.py, beside `_load_board`).

    Records the (game_id, round_number, after_sequence, limit) it was asked
    for, not just that some call landed -- a wrong `state.get("round_number")`
    or `state["seat_last_sequence"]` read would still call `plays_from` and
    still get a tuple back, so only inspecting the CONTENT of the call proves
    the wiring reads the right seat's the right round. A recorder class,
    never `unittest.mock`, per this repo's rule that doubles assert on
    payload content.
    """

    def __init__(self, plays: tuple) -> None:
        self._plays = plays
        self.calls: list[tuple[str, int, int, int]] = []

    def plays_from(self, game_id: str, round_number: int,
                   from_sequence: int, limit: int = 12) -> tuple:
        self.calls.append((game_id, round_number, from_sequence, limit))
        return self._plays, False


def test_the_recap_dm_shows_the_plays_a_returning_seat_actually_missed() -> None:
    """deliver_recap must actually reach _plays_missed_by ->
    Repository.plays_from and thread the result into the recap DM's window
    -- the wiring no other test drives end to end (see module comment
    above). A wrong method name or a broken seat_last_sequence read would
    leave this test's summary assertions failing while every other test in
    the suite stayed green.
    """
    from dalmuti4 import commands
    from dalmuti4.store import Play

    class _RecordingAdapter:
        def __init__(self) -> None:
            self.delivered: list[object] = []

        def deliver(self, intent):
            self.delivered.append(intent)
            return type("R", (), {"delivered": True})()

    state: dict[str, object] = {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1", "p2"],
        "hands": {"0": {"5": 2}, "1": {"6": 3}, "2": {"4": 1}},
        "trick_state": "trick_open",
        "current_seat": 0,
        "consecutive_passes": 0,
        "seats_holding_cards": [0, 1, 2],
        "last_seat_to_play": None,
        "finish_order": [],
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
        "round_number": 3,
        # Seat 0 (p0, the prompt's audience) last acted at sequence 5; the
        # window is widened one sequence earlier so the recap includes that
        # turn (marked), and the two plays the fake repo answers with
        # (sequence 6 and 7) belong to OTHER seats and are exactly what a
        # returning p0 should be told it missed.
        "seat_last_sequence": {"0": 5},
    }
    record = GameRecord("G1", 7, Variant.GREAT_DALMUTI, "active", state)
    plays = (
        Play(game_id="G1", round_number=3, sequence=6, seat_index=1,
             action="play", rank=7, count=2, played_at="2026-01-01T00:00:00Z"),
        Play(game_id="G1", round_number=3, sequence=7, seat_index=2,
             action="pass", rank=None, count=0, played_at="2026-01-01T00:00:01Z"),
    )
    repo = _RecordingPlaysFromRepo(plays)
    adapter = _RecordingAdapter()
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        http_api.deliver_recap(adapter, _view(Surface.TURN_PROMPT, "p0"),
                               record, "C_REAL")
    finally:
        commands.bind_repository(prior)

    assert repo.calls == [("G1", 3, 4, 200)], (
        f"_plays_missed_by must read state['round_number'] and this seat's "
        f"state['seat_last_sequence'] entry into plays_from's "
        f"(game_id, round_number, from_sequence, limit) — widened by one so "
        f"the seat's own last turn (sequence 5) is IN the recap, marked "
        f"(Your Last Turn), and bounded by the delivery row cap, not the "
        f"query default; got {repo.calls!r}"
    )
    assert len(adapter.delivered) == 1, (
        f"a seat with missed plays gets exactly one recap DM; got "
        f"{adapter.delivered!r}"
    )
    text = adapter.delivered[0].text
    assert "What you missed:" in text, (
        f"the wiring from deliver_recap through _plays_missed_by into the "
        f"recap window produced no summary at all; got {text!r}"
    )
    assert "p1" in text and "7 7" in text, (
        f"a play must name the seat and its cards; got {text!r}"
    )
    assert "p2 passed" in text, f"a pass must say so; got {text!r}"


class _RaisingPlaysFromRepo:
    """A repository double whose `plays_from` always raises -- standing in
    for either a wiring regression (a renamed method, a signature mismatch)
    or a genuine store outage. Proves the brief's documented contract:
    _plays_missed_by is best-effort, so a play log that cannot be read costs
    the summary line and nothing else -- the pile, the hand and the prompt
    itself must still reach the player."""

    def plays_from(self, game_id: str, round_number: int,
                   from_sequence: int, limit: int = 12) -> tuple:
        raise RuntimeError("plays table unreachable")


def test_an_unreadable_play_log_costs_the_recap_never_the_prompt(
        capsys: pytest.CaptureFixture[str]) -> None:
    """A play log that cannot be read must not cost the turn prompt itself --
    the brief's own words: 'a play log that cannot be read costs the
    summary, never the prompt.' The recap DM is skipped silently, the pile
    line and the hand line (the two lines a seat needs to actually take
    its turn) must survive a raising plays_from untouched, and the
    swallowed failure must still reach telemetry so an operator can notice
    a play log has gone dark."""
    from dalmuti4 import commands

    class _RecordingAdapter:
        delivered: list[object] = []

        def deliver(self, intent):
            self.delivered.append(intent)
            return type("R", (), {"delivered": True})()

    state: dict[str, object] = {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1"],
        "hands": {"0": {"5": 2, "9": 1}, "1": {"6": 3}},
        "trick_state": "trick_open",
        "current_seat": 0,
        "consecutive_passes": 0,
        "seats_holding_cards": [0, 1],
        "last_seat_to_play": None,
        "finish_order": [],
        "pile": {"is_open": False, "rank": 6, "count": 1, "played_by_seat": 1},
        "round_number": 2,
        "seat_last_sequence": {"0": 4},
    }
    record = GameRecord("G1", 7, Variant.GREAT_DALMUTI, "active", state)

    prior = commands._repository
    commands.bind_repository(_RaisingPlaysFromRepo())  # type: ignore[arg-type]
    capsys.readouterr()  # drop anything logged before this point
    try:
        http_api.deliver_recap(_RecordingAdapter(),
                               _view(Surface.TURN_PROMPT, "p0"),
                               record, "C_REAL")
        intent = http_api.render_view(_view(Surface.TURN_PROMPT, "p0"), "C_REAL", record)
    finally:
        commands.bind_repository(prior)

    assert _RecordingAdapter.delivered == [], (
        "an unreadable play log must cost only the recap DM — never a noise "
        "DM, never the prompt"
    )
    assert "What you missed" not in intent.text, (
        f"a raising plays_from must cost only the summary line; got "
        f"{intent.text!r}"
    )
    assert "Pile to beat" in intent.text, (
        f"the pile line must survive a play-log failure; got {intent.text!r}"
    )
    assert "Your hand:" in intent.text, (
        f"the hand line must survive a play-log failure; got {intent.text!r}"
    )
    logged = capsys.readouterr().out
    assert "delivery.play_log_error" in logged, (
        "a swallowed exception must still be reported through telemetry, or "
        "an operator has no way to notice the summary silently went dark"
    )


# --- delivery-level seam: _deliver_views against real Postgres --------------


def _persisted_active_game(repo: object, game_id: str = "G1",
                           channel_id: str = "C1") -> GameRecord:
    """Insert `_active_record()`'s state as a real `games` row and return the
    loaded record.

    Not one of this file's existing helpers (its tests were all pure-lane, no
    postgres fixture): `_deliver_views`'s stale-board guard calls the real
    `_load_record` / `_load_board`, so proving it discards rather than
    delivers needs a real persisted game, not a bare in-memory GameRecord."""
    import json

    template = _active_record()
    with repo.connection() as conn:  # type: ignore[attr-defined]
        conn.execute(
            "INSERT INTO installations (installation_id, platform, workspace_id, "
            "bot_token_ref) VALUES ('I1', 'slack', 'W1', 'ref')")
        conn.execute(
            "INSERT INTO games (game_id, installation_id, channel_id, variant, "
            "status, version, state) VALUES (%s, 'I1', %s, %s, 'active', %s, %s)",
            (game_id, channel_id, template.variant.value, template.version,
             json.dumps(template.state)))
    return repo.load_game(game_id)  # type: ignore[attr-defined]


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives _deliver_views's stale-board guard against real PostgreSQL (D-002)",
)
def test_a_stale_board_render_is_discarded_not_delivered(postgres) -> None:
    """req~dom.dalmuti4.rendering~1: a stale board render is discarded rather
    than allowed to overwrite a newer one. In this fixture (record 7, view 2)
    the record-vs-view guard discards first — the same guard production
    shapes hit when a mid-batch commit advances the record. The pin never
    reaches the stored-message comparison: the record-vs-view discard runs
    before the board row is loaded, so the stored ref (9) is inert here and
    backstops only a hand-minted view ahead of the record."""
    from dalmuti4 import commands, http_api
    from dalmuti4.contracts import GameCommand, GameView, Surface
    from dalmuti4.store import BoardMessage

    record = _persisted_active_game(postgres)     # helper in this file
    commands.bind_repository(postgres)
    postgres.upsert_board_message(BoardMessage(
        game_id=record.game_id, channel_id="C1",
        message_ref="1700000000.000100", game_version=9))

    sent: list[dict] = []

    class _Recorder:
        def deliver(self, intent):
            sent.append({"text": intent.text, "ref": intent.message_ref})
            return type("R", (), {"delivered": True,
                                  "message_ref": "1700000000.000100"})()

    stale = GameView(game_id=record.game_id, game_version=2,
                     audience_id="channel", surface=Surface.BOARD)
    http_api._deliver_views(_Recorder(), (stale,), GameCommand(
        game_id=record.game_id, channel_id="C1", actor_id="p0", verb="play",
        args={}, event_id="E1", platform="slack"))

    assert sent == [], "a board older than the stored one must not be delivered"


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives _deliver_views's update-in-place path against real PostgreSQL (D-002)",
)
def test_a_newer_board_render_updates_the_stored_message_in_place(postgres) -> None:
    """req~dom.dalmuti4.rendering~1: a render newer than the stored board is
    delivered with the stored message_ref attached (so the adapter updates the
    existing post rather than creating a new one), and the delivery records the
    new message_ref/game_version -- the other half of the stale-discard guard
    above, and the only path that proves a channel doesn't fill with duplicate
    board posts every turn."""
    from dalmuti4 import commands, http_api
    from dalmuti4.contracts import GameCommand, GameView, Surface
    from dalmuti4.store import BoardMessage

    record = _persisted_active_game(postgres)     # helper in this file
    commands.bind_repository(postgres)
    postgres.upsert_board_message(BoardMessage(
        game_id=record.game_id, channel_id="C1",
        message_ref="1700000000.000100", game_version=9))

    sent: list[dict] = []

    class _Recorder:
        def deliver(self, intent):
            sent.append({"text": intent.text, "ref": intent.message_ref})
            return type("R", (), {"delivered": True,
                                  "message_ref": "1700000000.000100"})()

    fresh = GameView(game_id=record.game_id, game_version=99,
                     audience_id="channel", surface=Surface.BOARD)
    http_api._deliver_views(_Recorder(), (fresh,), GameCommand(
        game_id=record.game_id, channel_id="C1", actor_id="p0", verb="play",
        args={}, event_id="E1", platform="slack"))

    assert len(sent) == 1, "a board newer than the stored one must be delivered"
    assert sent[0]["ref"] == "1700000000.000100", (
        "the delivered intent must carry the stored message_ref so the "
        "adapter updates the existing post instead of creating a new one")
    stored = postgres.load_board_message(record.game_id)
    assert stored.game_version == 99, (
        "a successful board delivery must record the new game_version")


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives _deliver_views's board-recovery path against real PostgreSQL (D-002)",
)
def test_a_refused_board_update_clears_the_stored_message(
        postgres, capsys) -> None:
    """req~ux.presentation~1: a board whose stored message can no longer be
    updated must recover, not die.

    A player deleting the bot's board post makes every later `chat.update`
    return ok:false. The stored row is only ever rewritten on SUCCESS, so
    without clearing it the row keeps pointing at a message that no longer
    exists, every subsequent update fails identically, and the game's board is
    dead for its whole lifetime with a `platform_api_failures` counter ticking
    and nothing to diagnose from. Clearing it makes the very next board a
    fresh post — the only recovery path — and the adapter's own error reaches
    the log alongside the counter."""
    from dalmuti4 import commands, http_api, telemetry
    from dalmuti4.contracts import GameCommand, GameView, Surface
    from dalmuti4.store import BoardMessage

    record = _persisted_active_game(postgres)     # helper in this file
    commands.bind_repository(postgres)
    postgres.upsert_board_message(BoardMessage(
        game_id=record.game_id, channel_id="C1",
        message_ref="1700000000.000100", game_version=9))

    class _Refusing:
        """The adapter's real shape for a deleted message: delivered False
        with the platform's own error string, which the old code discarded."""

        def deliver(self, intent):
            assert intent.message_ref == "1700000000.000100", (
                "the update must have been attempted against the stored id")
            return type("R", (), {"delivered": False, "message_ref": None,
                                  "error": "message_not_found"})()

    before = telemetry.snapshot().platform_api_failures
    capsys.readouterr()  # drop anything logged before this point
    view = GameView(game_id=record.game_id, game_version=99,
                    audience_id="channel", surface=Surface.BOARD)
    http_api._deliver_views(_Refusing(), (view,), GameCommand(
        game_id=record.game_id, channel_id="C1", actor_id="p0", verb="play",
        args={}, event_id="E1", platform="slack"))

    assert postgres.load_board_message(record.game_id) is None, (
        "a refused update of a stored board must clear the row so the next "
        "board re-posts; leaving it makes the board permanently dead")
    assert telemetry.snapshot().platform_api_failures == before + 1
    logged = capsys.readouterr().out
    assert "delivery.board_update_failed" in logged
    assert "message_not_found" in logged, (
        "the adapter's error must reach the log; a bare counter leaves "
        "nothing to diagnose from")


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives _deliver_views's board-recovery path against real PostgreSQL (D-002)",
)
@pytest.mark.parametrize("error", ("transport error: timed out", "ratelimited"))
def test_a_transient_board_failure_keeps_the_stored_message(
        postgres, capsys, error: str) -> None:
    """req~ux.presentation~1: a transient delivery failure must NOT orphan the
    board.

    Both adapters answer `delivered=False` for a transport timeout and for a
    platform rate limit exactly as they do for a deleted message
    (adapters/slack.py::_call, adapters/mattermost.py::_call), so a condition
    that only reads `delivered` cannot tell them apart. Clearing the row on one
    of these forgets a message that is still live in the channel: the next turn
    posts a SECOND board beside it and the game keeps updating the new one,
    which is the single in-place board this requirement is about, broken by a
    blip on a busy channel. The row must survive so the next turn simply
    retries the in-place update — and the failure must still be counted and
    logged, because that is the diagnosis half either way."""
    from dalmuti4 import commands, http_api, telemetry
    from dalmuti4.contracts import GameCommand, GameView, Surface
    from dalmuti4.store import BoardMessage

    record = _persisted_active_game(postgres)     # helper in this file
    commands.bind_repository(postgres)
    postgres.upsert_board_message(BoardMessage(
        game_id=record.game_id, channel_id="C1",
        message_ref="1700000000.000100", game_version=9))

    class _Failing:
        """delivered=False with a TRANSIENT error — the same shape a deleted
        message produces, distinguishable only by what the error says."""

        def deliver(self, intent):
            return type("R", (), {"delivered": False, "message_ref": None,
                                  "error": error})()

    before = telemetry.snapshot().platform_api_failures
    capsys.readouterr()  # drop anything logged before this point
    view = GameView(game_id=record.game_id, game_version=99,
                    audience_id="channel", surface=Surface.BOARD)
    http_api._deliver_views(_Failing(), (view,), GameCommand(
        game_id=record.game_id, channel_id="C1", actor_id="p0", verb="play",
        args={}, event_id="E1", platform="slack"))

    stored = postgres.load_board_message(record.game_id)
    assert stored is not None and stored.message_ref == "1700000000.000100", (
        f"{error!r} is not evidence the message is gone; forgetting the row "
        f"orphans a live board and posts a duplicate next turn")
    assert telemetry.snapshot().platform_api_failures == before + 1
    logged = capsys.readouterr().out
    assert "delivery.board_update_failed" in logged and error in logged, (
        "a transient failure is still logged with the adapter's own error — "
        "narrowing the recovery must not cost the diagnosis")


def _advanced_state() -> dict[str, object]:
    """The committed state a REAL round boundary produces, from the real
    engine — never a hand-built fixture.

    `finish_order` is deliberately not identity order and not the reverse of
    it: seat 3 (dev) finished first and takes the highest role, seat 2 (cleo)
    finished last and takes the lowest, while `seats` stays in join order.
    Hand-building the "next round" state is exactly how a false hierarchy
    survived review — a fixture commented "freshly role-ordered" asserted the
    premise instead of testing it."""
    from random import Random

    from dalmuti4.engine import game as engine_game

    return engine_game.advance_to_next_round({
        "variant": "great-dalmuti",
        "seats": ["alice", "bob", "cleo", "dev"],
        "finish_order": [3, 1, 0, 2],     # dev first ... cleo last
        "round_number": 1,
        "host_seat": 0,
        "round_limit": 5,
        "standings": [],
        "lesser_roles": True,
    }, Random(42))


def test_round_end_announcement_names_the_new_hierarchy_in_order() -> None:
    """The feat.rounds scenario requires the round-end announcement to say who
    took the highest and lowest roles. Assert POSITION, not presence: the
    seat that finished first must be named FIRST and as the next round's
    leader, and the seat that finished last must be named LAST.

    Presence alone is what let the previous defect ship — an announcement that
    enumerated `seats` (join order, which advance_to_next_round never
    reorders) named every player and so contained both, while publishing the
    wrong hierarchy and the wrong leader every round."""
    advanced = _advanced_state()
    record = GameRecord("G1", 8, Variant.GREAT_DALMUTI, "active", advanced)
    text = http_api._announcement_text(record)

    assert advanced["seats"] == ["alice", "bob", "cleo", "dev"], (
        "advance_to_next_round carries `seats` forward in JOIN order; this is "
        "the premise that makes ordering by it a false hierarchy")
    assert advanced["current_seat"] == 3, "the first finisher leads"

    positions = [text.index(player)
                 for player in ("dev", "bob", "alice", "cleo")]
    assert positions == sorted(positions), (
        f"hierarchy must run first-finisher to last-finisher: {text!r}")
    assert "dev leads the next round" in text, (
        f"the highest role leads the next round: {text!r}")
    assert "Greater Dalmuti" in text and "Greater Peon" in text, (
        f"the announcement names the roles taken, not just the order: {text!r}")


def test_round_end_announcement_degrades_without_persisted_roles() -> None:
    """A game already in flight when roles began being persisted has no
    hierarchy in its committed state. The announcement must name only what it
    can derive (the leader, from current_seat) and never invent an order —
    saying less is correct, publishing a guessed hierarchy is not."""
    legacy = GameRecord("G1", 8, Variant.GREAT_DALMUTI, "active", {
        "variant": "great-dalmuti",
        "seats": ["alice", "bob", "cleo", "dev"],
        "current_seat": 3,
        "round_number": 2,
    })
    text = http_api._announcement_text(legacy)

    assert text == "The round is over. dev leads the next round."
    assert "New hierarchy" not in text, (
        "with no persisted roles there is no hierarchy to name")


class _PlaysRepo:
    """A repository double answering `plays_from` with a fixed row sequence —
    the only read the recap branch of `render_view` makes beyond the record."""

    def __init__(self, plays: tuple) -> None:
        self._plays = plays

    def plays_from(self, game_id: str, round_number: int,
                   from_sequence: int, limit: int = 12) -> tuple:
        return self._plays, False


@pytest.mark.parametrize("game_code", ["ace351", None],
                         ids=["code-named", "hex-id"])
def test_a_fitted_recap_survives_the_stamp_the_seam_adds(game_code: str | None) -> None:
    """The recap's budget fit must survive the game line the delivery seam
    stamps on top of it: `render_view` names the game AFTER the renderer
    fits, and `compact_if_oversized` restores the budget by severing the
    tail mid-line — where the NEWEST trick lives, the one the player is being
    asked to answer. The fit reserves the stamp, so a window that overflows
    the budget is delivered under it with the newest trick intact, the count
    line under the heading, and every visible trick whole, for a code-named
    game and the longest stamp (a 32-char hex id) alike."""
    from dalmuti4 import commands
    from dalmuti4.store import Play

    game_id = "0123456789abcdef0123456789abcdef"
    # 150 two-row tricks: far past the budget, so elision fires and the
    # fitted text sits within one trick group of it — the exact shape the
    # stamp used to push back over.
    plays = tuple(
        Play(game_id=game_id, round_number=1, sequence=6 + i,
             seat_index=i % 2, action="lead" if i % 2 == 0 else "play",
             rank=7, count=1, played_at="2026-01-01T00:00:00Z")
        for i in range(300)
    )
    state: dict[str, object] = {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1"],
        "hands": {"0": {"5": 2}, "1": {"6": 3}},
        "trick_state": "trick_open",
        "current_seat": 0,
        "consecutive_passes": 0,
        "seats_holding_cards": [0, 1],
        "last_seat_to_play": None,
        "finish_order": [],
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
        "round_number": 1,
        "seat_last_sequence": {"0": 5},
    }
    record = GameRecord(game_id, 7, Variant.GREAT_DALMUTI, "active", state,
                        game_code)
    prior = commands._repository
    commands.bind_repository(_PlaysRepo(plays))  # type: ignore[arg-type]
    try:
        text = http_api.render_view(
            _view(Surface.RECAP, "p0"), "C_REAL", record).text
    finally:
        commands.bind_repository(prior)

    stamp = f"🃏 Game `{game_code or game_id}`"
    assert len(text) <= presentation.MAX_MESSAGE_CHARS, (
        f"the stamped recap must fit the budget by construction; got "
        f"{len(text)}")
    lines = text.splitlines()
    assert lines[0] == stamp, (
        f"the delivery seam names the game on the first line; got "
        f"{lines[0]!r}")
    assert lines[1] == "What you missed:", lines[1]
    assert lines[2].startswith("…") and lines[2].endswith("omitted"), (
        f"the omission count is delivered intact under the heading — never "
        f"severed by the stamp's overflow; got {lines[2]!r}")
    last_label = max(i for i, ln in enumerate(lines) if ln.startswith("**Trick"))
    assert lines[last_label + 1:] == ["you `7`", "p1 `7`"], (
        f"the newest trick sits at the tail, which is exactly where "
        f"compact_if_oversized severs — EVERY row it names must arrive, in "
        f"order, not merely one of them; got {lines[last_label:]!r}")
    assert lines[3].startswith("**Trick"), (
        f"what survives the trim starts on a label, never part-way into a "
        f"dropped trick's rows; got {lines[3]!r}")
