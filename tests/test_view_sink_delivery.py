"""The scheduler's view sink (app._build_view_sink) actually reaches the
channel through the real render + deliver + board-bookkeeping tail -- not a
lambda that only counts views, which is what every scheduler test substituted
before this task (see tests/test_gate_dom_stall_handling.py). Combined with a
bare `except Exception: continue` in the sink itself, nothing proved the
scheduler's headline claim -- that its output reaches the channel -- for
anything but the reminder path (tests/test_reminder_delivery.py).

Proves what this task's review fixed: a scheduler-caused board view updates
the SAME stored message in place, carrying the message_ref a prior delivery
recorded, rather than posting a duplicate every tick; and a host-escalation
announcement carries real, distinguishing words naming the stalled seat and
that host controls are claimable, rather than the board's own text (which
names neither, since escalation mutates only `host_seat`, a field the board
render never reads).

# oft: test -> req~dom.dalmuti4.stall-handling~1
# oft: test -> req~ux.presentation~1
"""

from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Iterator
from dataclasses import replace

from dalmuti4 import app as app_module
from dalmuti4 import commands, http_api
from dalmuti4.contracts import GameRecord, GameView, Surface, Variant
from dalmuti4.pacing import notify_host_escalated
from dalmuti4.store import BoardMessage


def _record() -> GameRecord:
    """One active game, seat 1 holding the lead -- enough state for the real
    board/announcement renderers to run without a KeyError."""
    return GameRecord(
        "g1", 5, Variant.GREAT_DALMUTI, "active",
        {"variant": "great-dalmuti", "seats": ["p0", "p1"], "current_seat": 1,
         "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
         "hands": {"0": {"5": 1}, "1": {"6": 1}}},
    )


class _FakeRepo:
    """A repo with one game and a board-message store -- enough for the real
    http_api._deliver_views_for_channel tail (load, stale-guard, render,
    deliver, board save) that _build_view_sink now shares with the HTTP
    delivery path to run without a database."""

    def __init__(self) -> None:
        self.record = _record()
        self.board: BoardMessage | None = None

    def load_game(self, game_id: str) -> GameRecord | None:
        return self.record

    def load_board_message(self, game_id: str) -> BoardMessage | None:
        return self.board

    def upsert_board_message(self, board: BoardMessage) -> None:
        self.board = board

    def delete_board_message(self, game_id: str) -> None:
        """The recovery half of the board store: the shared delivery tail calls
        this when a platform says the stored board post is gone. Without it here
        the fake diverges from the real Repository on the one path this file
        exists to prove end to end — the sink would take the clear branch and
        die on AttributeError inside http_api's best-effort wrapper, which
        swallows it, so the divergence would be invisible."""
        self.board = None


class _Adapter:
    """Records every delivered intent instead of posting over a network."""

    def __init__(self) -> None:
        self.delivered: list[dict] = []

    def deliver(self, intent):
        self.delivered.append({
            "kind": intent.kind, "text": intent.text,
            "channel": intent.channel_id, "ref": intent.message_ref,
        })
        return type("R", (), {"delivered": True, "message_ref": "MSG-NEW"})()


@contextmanager
def _bound(repo: _FakeRepo) -> Iterator[None]:
    """Bind `repo` as the process-wide repository the shared delivery helper
    loads/saves through (`commands._require_repository()`), restoring the
    prior binding after -- the same borrow-and-restore pattern
    test_http_api_handle.py's `bound_fake_repo` fixture uses, so the
    process-wide binding never leaks into another test."""
    prior = commands._repository
    commands.bind_repository(repo)  # type: ignore[arg-type]
    try:
        yield
    finally:
        commands.bind_repository(prior)


def test_view_sink_updates_the_stored_board_in_place_not_a_duplicate() -> None:
    """A board view the scheduler causes (e.g. an auto-pass's committed turn)
    must reuse the stored message_ref and record the delivery's new one -- the
    same update-in-place bookkeeping the HTTP path already had. A sink that
    skipped this would post a NEW board every tick while the stored row keeps
    pointing at an ever-staler message (the defect this task's finding 2
    fixed)."""
    repo = _FakeRepo()
    repo.board = BoardMessage(game_id="g1", channel_id="C1",
                              message_ref="MSG-OLD", game_version=4)
    adapter = _Adapter()

    with _bound(repo):
        sink = app_module._build_view_sink({"slack": adapter})
        views = (GameView(game_id="g1", game_version=5, audience_id="channel",
                          surface=Surface.BOARD),)
        sink(views, "C1")

    assert len(adapter.delivered) == 1, "exactly one board delivered, not a duplicate"
    posted = adapter.delivered[0]
    assert posted["channel"] == "C1", "the view must be sunk to the game's own channel"
    assert posted["ref"] == "MSG-OLD", (
        "the delivered intent must carry the PRIOR message_ref so the "
        "adapter edits the existing board in place instead of posting a new one")
    assert repo.board is not None and repo.board.game_version == 5, (
        "a successful delivery must record the NEW game_version so the next "
        "tick keeps updating the SAME message in place")


def test_view_sink_keeps_the_board_row_unless_the_message_is_gone() -> None:
    """A failed board update forgets the stored message ONLY when the platform
    says that message no longer exists.

    Both adapters report a transport timeout, a rate limit and a deleted post
    identically -- `delivered=False` -- so a condition that reads only that
    flag treats a blip as a deletion: it clears the row, and the next tick
    posts a SECOND board while the first is still sitting in the channel. The
    scheduler is the worst place for that, since it delivers a board on every
    tick with no user action to notice it. Both directions are asserted here,
    because keeping the row on everything would resurrect the opposite defect
    (a deleted board that can never be re-posted). The repo resolves
    ownership to the delivering platform: since v47's ownership gate, only
    the owning platform's not-found may delete the shared row, so the clear
    legs of this pin run against the resolved-owner shape."""

    class _OwnedBySlack(_FakeRepo):
        def platform_of(self, game_id: str) -> str | None:
            return "slack"

    for error, survives in (("transport error: timed out", True),
                            ("ratelimited", True),
                            ("message_not_found", False),
                            ("channel_not_found", False)):
        repo = _OwnedBySlack()
        repo.board = BoardMessage(game_id="g1", channel_id="C1",
                                  message_ref="MSG-OLD", game_version=4)

        class _Refusing:
            # Bound in the class body, which evaluates once per iteration, so
            # each fake reports ITS OWN error. Reading `error` from inside
            # `deliver` would close over the loop variable and resolve it at
            # call time -- harmless while the call happens in the same
            # iteration, and silently wrong the moment anyone defers it.
            refused_with = error

            def deliver(self, intent):
                return type("R", (), {"delivered": False, "message_ref": None,
                                      "error": self.refused_with})()

        with _bound(repo):
            sink = app_module._build_view_sink({"slack": _Refusing()})
            sink((GameView(game_id="g1", game_version=5, audience_id="channel",
                           surface=Surface.BOARD),), "C1")

        assert (repo.board is not None) is survives, (
            f"{error!r}: the stored board row must "
            f"{'survive' if survives else 'be cleared'}")


def test_view_sink_delivers_a_real_escalation_announcement() -> None:
    """The escalation view the scheduler causes (pacing.notify_host_escalated)
    must carry real, distinguishing words once it reaches the channel -- not
    the board's own text, which names nothing about the escalation (this
    task's finding 1: the announcement used to be Surface.BOARD, rendering
    character-for-character identical to the board already in the channel)."""
    repo = _FakeRepo()
    adapter = _Adapter()

    with _bound(repo):
        sink = app_module._build_view_sink({"slack": adapter})
        views = notify_host_escalated(repo.record)
        sink(views, "C1")

    assert len(adapter.delivered) == 1
    posted = adapter.delivered[0]
    assert posted["channel"] == "C1"
    assert posted["kind"] == "announcement", (
        "escalation must render as its own ANNOUNCEMENT, not a bare board refresh")
    text = posted["text"].lower()
    assert "host" in text and "claim" in text, (
        f"escalation text must name host controls becoming claimable, got {text!r}")
    assert "p1" in posted["text"], (
        f"escalation text must name the stalled seat (p1), got {posted['text']!r}")

    # The discovery half: this announcement is the ONLY place a player is told
    # the controls became claimable, and it carries no button (actions=()), so
    # a text that stopped short of naming the verb would leave the reader to
    # guess the command. Checked against the ROUTER's own verb rather than a
    # literal, so renaming the handler fails here instead of silently leaving
    # the channel with an instruction that no longer works.
    from dalmuti4 import commands

    verb = "claim_host"
    assert commands.resolve_handler(verb) is not None, (
        f"premise: {verb!r} must be a verb the router actually serves, or the "
        f"announcement would be advertising a command that does not exist")
    assert verb in posted["text"], (
        f"escalation text must name the verb that acts on it ({verb!r}), got "
        f"{posted['text']!r}")


def test_a_board_goes_only_to_the_platform_that_owns_the_game() -> None:
    """In a two-platform deployment the board must not fan out to both.

    `_build_view_sink` looped EVERY configured adapter, and `build_app` always
    inserts Slack first. For a Mattermost-hosted game in a `slack,mattermost`
    deployment: Slack's `chat.update` answers `channel_not_found` (Slack has no
    such channel), that matches `_MESSAGE_GONE_MARKERS`, the SHARED
    `board_messages` row -- keyed by game_id alone, with no platform column --
    is deleted, and Mattermost then posts a fresh duplicate board. Every
    scheduler board view, forever.

    Unreachable on today's `ENABLED_PLATFORMS=mattermost`, and one env-var edit
    away from being armed with no code review.

    Resolve the owning platform through `games.installation_id ->
    installations.platform` and deliver only there. The row must SURVIVE and
    Mattermost must get the in-place update.
    """
    class _OwnedByMattermost(_FakeRepo):
        def platform_of(self, game_id: str) -> str | None:
            return "mattermost"

    class _Refusing:
        """Slack, which has never heard of this channel."""

        def __init__(self) -> None:
            self.calls = 0

        def deliver(self, intent):
            self.calls += 1
            return type("R", (), {"delivered": False,
                                  "error": "channel_not_found"})()

    repo = _OwnedByMattermost()
    repo.board = BoardMessage(game_id="g1", channel_id="C1",
                              message_ref="MSG-OLD", game_version=4)
    slack, mattermost = _Refusing(), _Adapter()

    board_view = GameView(game_id="g1", game_version=5, audience_id="channel",
                          surface=Surface.BOARD)
    with _bound(repo):
        sink = app_module._build_view_sink(
            {"slack": slack, "mattermost": mattermost})
        sink((board_view,), "C1")

    assert slack.calls == 0, (
        "the non-owning platform must not be called at all -- its refusal is "
        "what deleted the shared board row"
    )
    assert repo.board is not None, (
        "the board_messages row must survive; deleting it is what makes the "
        "owning platform post a duplicate on the next view"
    )
    assert len(mattermost.delivered) == 1
    assert mattermost.delivered[0]["ref"] == "MSG-OLD", (
        "the owning platform must UPDATE in place, not post anew")
    assert repo.board.message_ref == "MSG-NEW"


def test_an_unresolvable_platform_falls_back_to_delivering_everywhere() -> None:
    """A repo that cannot name the owning platform keeps today's behaviour.

    The resolution is a best-effort narrowing, not a new precondition: a repo
    with no `platform_of`, or one that returns None (an installation row that
    has gone missing), must still deliver rather than going silent. Silence
    would be a worse failure than the fanout this narrowing exists to prevent.
    """
    class _Unresolvable(_FakeRepo):
        def platform_of(self, game_id: str) -> str | None:
            return None

    board_view = GameView(game_id="g1", game_version=5, audience_id="channel",
                          surface=Surface.BOARD)

    for repo in (_FakeRepo(), _Unresolvable()):   # no method at all, then None
        adapter = _Adapter()
        with _bound(repo):
            sink = app_module._build_view_sink({"slack": adapter})
            sink((board_view,), "C1")
        assert len(adapter.delivered) == 1, (
            f"{type(repo).__name__} must still deliver, not go silent")


def test_an_unresolved_owners_not_found_never_deletes_the_shared_row() -> None:
    """The fan-out fallback stays, but the destructive half is gated: with
    ownership unresolvable the board still goes to every platform, and the
    non-owner's `channel_not_found` (Slack has never heard of a Mattermost
    channel) must NOT delete the shared board row — the owning platform's
    in-place update then lands on the row that survived (codex v47 F47-02).
    """
    class _Unresolvable(_FakeRepo):
        def platform_of(self, game_id: str) -> str | None:
            return None

    class _Refusing:
        """Slack, which has never heard of this channel."""

        def __init__(self) -> None:
            self.calls = 0

        def deliver(self, intent):
            self.calls += 1
            return type("R", (), {"delivered": False,
                                  "error": "channel_not_found"})()

    repo = _Unresolvable()
    repo.board = BoardMessage(game_id="g1", channel_id="C1",
                              message_ref="MSG-OLD", game_version=4)
    slack, mattermost = _Refusing(), _Adapter()

    board_view = GameView(game_id="g1", game_version=5, audience_id="channel",
                          surface=Surface.BOARD)
    with _bound(repo):
        sink = app_module._build_view_sink(
            {"slack": slack, "mattermost": mattermost})
        sink((board_view,), "C1")

    assert slack.calls == 1, (
        "the unresolved fan-out fallback is deliberate and stays — the board "
        "still goes to every platform when ownership cannot be resolved")
    assert repo.board is not None and repo.board.message_ref == "MSG-NEW", (
        "the non-owner's not-found must not delete the shared row; the "
        f"owner's update then records its ref — got {repo.board!r}")
    assert mattermost.delivered[0]["ref"] == "MSG-OLD"


def test_a_claim_save_that_landed_behind_gets_an_inplace_correction() -> None:
    """codex v54's cell: the claim winner's board delivered at version N while
    the `start` commit bumped the game to N+1 mid-POST — the save resolves
    behind the live game, so one immediate correction updates the post in
    place to the current state. The correction's version check re-reads the
    game at save time (the loop's fresh read predates the raced call)."""
    class _AdvancingRepo(_FakeRepo):
        """v5 at the delivery's fresh read; v6 once the commit landed."""

        def __init__(self) -> None:
            super().__init__()
            self.loads = 0

        def load_game(self, game_id: str) -> GameRecord | None:
            self.loads += 1
            # The delivery loop reads twice per view (the batch-cache prime,
            # then the guard's fresh read) — the commit lands after BOTH, so
            # the correction's re-read is the first to see v6.
            return (self.record if self.loads <= 2
                    else replace(self.record, version=6))

    repo = _AdvancingRepo()
    adapter = _Adapter()
    winner = GameView(game_id="g1", game_version=5, audience_id="channel",
                      surface=Surface.BOARD)
    with _bound(repo):
        http_api._deliver_views_for_channel(adapter, (winner,), "C1")

    posts = [d for d in adapter.delivered if d["ref"] is None]
    updates = [d for d in adapter.delivered if d["ref"] == "MSG-NEW"]
    assert posts and updates, (
        "the winner posts, then the correction updates that post in place: "
        f"{adapter.delivered!r}")
    assert repo.board is not None and repo.board.game_version == 6, (
        f"the row lands at the live version, not the stale one: "
        f"{repo.board!r}")

def test_a_correction_does_not_cross_a_round_reset() -> None:
    """A round boundary deletes the stored board so the next board posts
    fresh, the ended round's post frozen in scrollback — a delivery whose
    save lands after that delete must NOT update the frozen post with
    new-round content: the correction proves row ownership (the stored row
    still names the ref it delivered on) and stands down when it does not
    (codex v56)."""
    from dataclasses import replace as _replace

    class _AdvancingRepo(_FakeRepo):
        """v5 at the delivery's reads; v6 once the round-over commit landed."""

        def __init__(self) -> None:
            super().__init__()
            self.loads = 0

        def load_game(self, game_id: str) -> GameRecord | None:
            self.loads += 1
            return (self.record if self.loads <= 2
                    else _replace(self.record, version=6))

    adapter = _Adapter()
    view = GameView(game_id="g1", game_version=5, audience_id="channel",
                    surface=Surface.BOARD)

    class _DeletedRepo(_AdvancingRepo):
        """The round-over commit's delete: the row is gone by save time."""

        def __init__(self) -> None:
            super().__init__()
            self.saved = False

        def upsert_board_message(self, board: BoardMessage) -> None:
            self.saved = True  # the save runs (and is SQL-blocked in prod);
            self.board = board  # the fake records it — simulate the block by
            # leaving the row nameless afterwards
            self.board = None

        def load_board_message(self, game_id: str) -> BoardMessage | None:
            if self.saved:
                return None  # the round-over delete outran the save
            return super().load_board_message(game_id)

    repo = _DeletedRepo()
    with _bound(repo):
        http_api._deliver_views_for_channel(adapter, (view,), "C1")

    updates = [d for d in adapter.delivered if d["ref"] == "MSG-NEW"]
    assert not updates, (
        "the correction must not update a post the row no longer names — "
        f"the ended round's post stays frozen: {adapter.delivered!r}")

def test_the_clear_gate_requires_the_owning_platforms_verdict() -> None:
    """The gate's truth table, unit-pinned: only the resolved owner's
    not-found may delete the row — never an unresolved repo's, and never a
    cross-platform HTTP delivery's (a Slack command naming a Mattermost game
    must not retire its board row)."""
    from dalmuti4 import http_api

    class _OwnedByMattermost(_FakeRepo):
        def platform_of(self, game_id: str) -> str | None:
            return "mattermost"

    class _Unresolvable(_FakeRepo):
        def platform_of(self, game_id: str) -> str | None:
            return None

    with _bound(_OwnedByMattermost()):
        assert not http_api._clear_is_the_owners_verdict("g1", "slack")
        assert http_api._clear_is_the_owners_verdict("g1", "mattermost")
        assert not http_api._clear_is_the_owners_verdict("g1", None), (
            "a nameless verdict is never the owner's — the scheduler sink "
            "names every target, so None means a caller that cannot prove "
            "ownership (codex F48-01: the transient-fault fan-out cell)")
    with _bound(_Unresolvable()):
        assert not http_api._clear_is_the_owners_verdict("g1", None)
    with _bound(_FakeRepo()):  # no platform_of at all
        assert not http_api._clear_is_the_owners_verdict("g1", "slack")

def test_a_transient_ownership_faults_verdict_never_deletes_the_shared_row() -> None:
    """The transient cell of codex F48-01: the ownership lookup faults at
    DELIVERY time (the fan-out fallback fires and the board rides to a
    non-owner), then SUCCEEDS at clear time — and the non-owner's
    channel_not_found still must not delete the shared row, because the sink
    now names every target's platform and a nameless-or-non-owner verdict is
    never the owner's."""
    class _FlakyOwner(_FakeRepo):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0
            self.deletes = 0

        def platform_of(self, game_id: str) -> str | None:
            self.calls += 1
            if self.calls == 1:
                raise ConnectionError("ownership lookup down at delivery")
            return "mattermost"

        def delete_board_message(self, game_id: str) -> None:
            self.deletes += 1
            super().delete_board_message(game_id)

    class _Refusing:
        """Slack, which has never heard of this channel."""

        def __init__(self) -> None:
            self.calls = 0

        def deliver(self, intent):
            self.calls += 1
            return type("R", (), {"delivered": False,
                                  "error": "channel_not_found"})()

    repo = _FlakyOwner()
    repo.board = BoardMessage(game_id="g1", channel_id="C1",
                              message_ref="MSG-OLD", game_version=4)
    slack, mattermost = _Refusing(), _Adapter()

    board_view = GameView(game_id="g1", game_version=5, audience_id="channel",
                          surface=Surface.BOARD)
    with _bound(repo):
        sink = app_module._build_view_sink(
            {"slack": slack, "mattermost": mattermost})
        sink((board_view,), "C1")

    assert slack.calls == 1, "the transient fault still fans the board out"
    assert repo.deletes == 0, (
        "the clear-time lookup succeeding must not re-attribute the "
        "non-owner's verdict — nothing deletes the shared row")
    assert repo.board is not None, (
        "the row survives; the owner's own delivery then updates it "
        f"normally — got {repo.board!r}")

def test_two_overlapping_first_boards_post_only_once() -> None:
    """When no board exists yet, only the delivery that wins the claim posts.

    Both deliveries read None from `_load_board`, both render with no
    `message_ref`, and before the claim both POSTED -- leaving two boards in
    the channel for the rest of the game. Unlike the version regression this
    does not self-heal: every later board updates one of them in place and the
    other sits there stale forever. A version floor cannot help, since the two
    are at the same version with no row to compare against.

    Reachable in a lobby: the first board comes from the first `join`, and a
    second `join` can land a few hundred ms later.
    """
    class _RacingRepo(_FakeRepo):
        """Both racers READ before either WRITES -- which is the whole race.

        `load_board_message` stays None throughout, standing in for two
        deliveries whose reads both landed before the winner's save. The claim
        mirrors the real store: the first caller wins, every later one loses.
        """

        def __init__(self) -> None:
            super().__init__()
            self.claimed = False

        def load_board_message(self, game_id: str) -> BoardMessage | None:
            return None

        def claim_board_slot(self, game_id: str, channel_id: str,
                         game_version: int) -> bool:
            if self.claimed:
                return False
            self.claimed = True
            return True

    repo = _RacingRepo()
    adapter = _Adapter()
    board_view = GameView(game_id="g1", game_version=5, audience_id="channel",
                          surface=Surface.BOARD)

    with _bound(repo):
        sink = app_module._build_view_sink({"slack": adapter})
        sink((board_view,), "C1")     # wins the claim
        sink((board_view,), "C1")     # loses it

    assert len(adapter.delivered) == 1, (
        f"exactly one first board may be posted, got {adapter.delivered!r}")
    assert adapter.delivered[0]["ref"] is None, (
        "the winner posts anew rather than updating a message that does not "
        "exist yet")


def test_a_repo_that_cannot_claim_still_posts_its_board() -> None:
    """The claim fails OPEN: a duplicate board beats no board at all.

    A repository without `claim_board_slot`, or one whose claim raises, must
    still deliver. A cosmetic duplicate is recoverable; a silently missing
    board removes the game's only public surface.
    """
    class _RaisingClaim(_FakeRepo):
        def claim_board_slot(self, game_id: str, channel_id: str,
                         game_version: int) -> bool:
            raise RuntimeError("board store down")

    board_view = GameView(game_id="g1", game_version=5, audience_id="channel",
                          surface=Surface.BOARD)
    for repo in (_FakeRepo(), _RaisingClaim()):   # no method at all, then raising
        adapter = _Adapter()
        with _bound(repo):
            app_module._build_view_sink({"slack": adapter})((board_view,), "C1")
        assert len(adapter.delivered) == 1, (
            f"{type(repo).__name__} must still post its board, not go silent")


def test_a_delivery_reading_a_live_claim_sentinel_posts_nothing() -> None:
    """The read-absent race one step later: the loser loads the SENTINEL.

    Delivery A claimed the slot and is inside its platform POST; delivery B
    loads the sentinel row (empty ref, stamped with the claiming view's game
    version). Without the explicit live-claim guard, B would attach the empty
    ref and POST a second first board, which the version floor would orphan: the
    row kept A's ref, so B's message sat in the channel stale for the life of
    the game. A sentinel is someone else's LIVE claim, so B posts nothing;
    whether the claim is instead abandoned is the store's atomic call
    (`take_over_board_claim`), never a local guess from the row's shape.
    """
    class _FreshClaimRepo(_FakeRepo):
        def __init__(self) -> None:
            super().__init__()
            self.board = BoardMessage(game_id="g1", channel_id="C1",
                                      message_ref="", game_version=4)
            self.adoption_asked = 0

        def take_over_board_claim(self, game_id: str) -> bool:
            self.adoption_asked += 1
            return False  # the claim is fresh: its owner is mid-POST

    repo = _FreshClaimRepo()
    adapter = _Adapter()
    board_view = GameView(game_id="g1", game_version=5, audience_id="channel",
                          surface=Surface.BOARD)

    with _bound(repo):
        app_module._build_view_sink({"slack": adapter})((board_view,), "C1")

    assert adapter.delivered == [], (
        f"a delivery reading a live claim must post nothing; "
        f"got {adapter.delivered!r}")
    assert repo.adoption_asked == 1, (
        "suppression must be the store's atomic answer, not a local guess")

    # A repository that cannot answer at all fails CLOSED here -- the
    # opposite direction from the absent-board claim, because a sentinel
    # proves some delivery claimed moments ago and the next commit's board
    # view retries anyway.
    silent = _FakeRepo()   # no take_over_board_claim at all
    silent.board = BoardMessage(game_id="g1", channel_id="C1",
                                message_ref="", game_version=4)
    mute_adapter = _Adapter()
    with _bound(silent):
        app_module._build_view_sink({"slack": mute_adapter})((board_view,), "C1")
    assert mute_adapter.delivered == []


def test_an_abandoned_board_claim_is_adopted_and_posted() -> None:
    """A claimer that died between claiming and saving must not strand the
    game boardless forever -- the self-heal the sentinel's empty ref has
    always existed for, now routed through the store's age check instead of
    letting every reader post concurrently.
    """
    class _AbandonedClaimRepo(_FakeRepo):
        def __init__(self) -> None:
            super().__init__()
            self.board = BoardMessage(game_id="g1", channel_id="C1",
                                      message_ref="", game_version=4)

        def take_over_board_claim(self, game_id: str) -> bool:
            return True  # the claim aged past the takeover window

    repo = _AbandonedClaimRepo()
    adapter = _Adapter()
    board_view = GameView(game_id="g1", game_version=5, audience_id="channel",
                          surface=Surface.BOARD)

    with _bound(repo):
        app_module._build_view_sink({"slack": adapter})((board_view,), "C1")

    assert len(adapter.delivered) == 1, (
        f"the adopter must post the missing board; got {adapter.delivered!r}")
    assert adapter.delivered[0]["ref"] is None, (
        "an adopted claim posts anew -- there is no message to update")
    assert repo.board is not None and repo.board.message_ref == "MSG-NEW", (
        "the adopter's save must resolve the sentinel into a real board row")


def test_a_takeover_that_landed_behind_gets_an_inplace_correction() -> None:
    """The takeover cell of the landed-behind class (codex v55 / kimi v55 #1 /
    qwen v55 #1): an abandoned claim's adopter re-arms the sentinel and POSTs;
    a commit landing mid-POST has its board suppressed by the re-armed
    sentinel and consumed; the adopter's save resolves one version behind —
    and the correction must fire exactly as for a fresh claim, because the
    suppression consumed the view that would otherwise re-ask."""
    class _AdvancingTakeoverRepo(_FakeRepo):
        def __init__(self) -> None:
            super().__init__()
            self.board = BoardMessage(game_id="g1", channel_id="C1",
                                      message_ref="", game_version=5)
            self.loads = 0

        def load_game(self, game_id: str) -> GameRecord | None:
            self.loads += 1
            return (self.record if self.loads <= 2
                    else replace(self.record, version=6))

        def take_over_board_claim(self, game_id: str) -> bool:
            return True  # the claim aged past the takeover window

    repo = _AdvancingTakeoverRepo()
    adapter = _Adapter()
    board_view = GameView(game_id="g1", game_version=5, audience_id="channel",
                          surface=Surface.BOARD)

    with _bound(repo):
        app_module._build_view_sink({"slack": adapter})((board_view,), "C1")

    posts = [d for d in adapter.delivered if d["ref"] is None]
    updates = [d for d in adapter.delivered if d["ref"] == "MSG-NEW"]
    assert posts and updates, (
        "the adopter posts, then the correction updates that post in place: "
        f"{adapter.delivered!r}")
    assert repo.board is not None and repo.board.game_version == 6, (
        f"the row lands at the live version: {repo.board!r}")

def test_a_stale_queued_turn_prompt_is_discarded_not_missigned() -> None:
    """A queued actionable prompt whose game has moved must not be delivered.

    Delivery loads the CURRENT record, so a prompt queued at version N and
    delivered after a version-N+1 commit rendered current-looking controls
    while stamping N into `ViewIntent.game_version` — the value Mattermost
    signs into every button — so each control answered `stale_capability` the
    moment it was pressed: dead buttons, guaranteed at render time. The
    advancing commit queues the awaited seat's own fresh prompt for the
    typed-turn and escalation shapes, so the stale one is discarded outright,
    exactly as the board guard discards a stale board render; a multi-seat
    taxation window's sibling pickers have nothing queued and recover by the
    stale-press reissue, a typed `tax`, the window reminder, or the stall
    default. A prompt whose version still matches delivers untouched.
    """
    repo = _FakeRepo()   # its record sits at version 5
    adapter = _Adapter()
    stale = GameView(game_id="g1", game_version=4, audience_id="p1",
                     surface=Surface.TURN_PROMPT)
    with _bound(repo):
        app_module._build_view_sink({"slack": adapter})((stale,), "C1")
    assert adapter.delivered == [], (
        f"a prompt for a version the game has left must be discarded; "
        f"got {adapter.delivered!r}")

    current = GameView(game_id="g1", game_version=5, audience_id="p1",
                       surface=Surface.TURN_PROMPT)
    with _bound(repo):
        app_module._build_view_sink({"slack": adapter})((current,), "C1")
    assert len(adapter.delivered) == 1, (
        "a version-matched prompt must still deliver")


class _RecapRepo(_FakeRepo):
    """The view-sink repo plus the two play-log reads the recap surface needs,
    so the shared delivery loop's delivery-time expansion has a non-empty
    window to render."""

    def plays_from(self, game_id: str, round_number: int,
                   from_sequence: int, limit: int = 12) -> tuple:
        from dalmuti4.store import Play
        plays = (
            Play("g1", 1, 1, 0, "play", 7, 2, "2026-01-01T00:00:00Z"),
            Play("g1", 1, 2, 1, "lead", 6, 1, "2026-01-01T00:00:01Z"),
        )
        kept = tuple(p for p in plays if p.sequence > from_sequence)
        return kept[:limit], len(kept) > limit

    def lead_sequences(self, game_id: str, round_number: int):
        return (2,)


def test_a_turn_prompt_batch_delivers_its_recap_dm_first() -> None:
    """Delivery-time expansion (PLAN-2026-08-22-recap-separate-message): a
    TURN_PROMPT view whose window is non-empty delivers the recap DM
    IMMEDIATELY BEFORE the prompt — never after, never without it — so the
    player reads what the table did before they are asked to act on it."""
    repo = _RecapRepo()
    adapter = _Adapter()
    view = GameView(game_id="g1", game_version=5, audience_id="p1",
                    surface=Surface.TURN_PROMPT)
    with _bound(repo):
        app_module._build_view_sink({"slack": adapter})((view,), "C1")

    kinds = [d["kind"] for d in adapter.delivered]
    assert kinds == ["recap", "turn_prompt"], (
        f"the recap DM must precede its prompt, one per view; got {kinds!r}")
    assert "What you missed" in adapter.delivered[0]["text"], (
        f"the recap must carry the window; got {adapter.delivered[0]!r}")


class _AuditingRecapRepo(_RecapRepo):
    """`_RecapRepo` that also keeps whatever reaches the audit log."""

    def __init__(self) -> None:
        super().__init__()
        self.audits: list = []

    def write_audit(self, event) -> None:
        self.audits.append(event)


class _RaisingAdapter(_Adapter):
    """A platform whose transport RAISES rather than answering
    `delivered=False` — the failure shape an adapter did not convert."""

    def deliver(self, intent):
        if intent.kind == "turn_prompt":
            raise RuntimeError("socket died mid-post")
        return super().deliver(intent)


def test_a_prompt_whose_delivery_raises_is_recorded_like_a_refusal() -> None:
    """req~dom.dalmuti4.notifications~1's obstacle does not distinguish a
    refusal from a raised transport: both are a notification that could not
    be delivered, and both "shall be recorded".

    The wiring first landed only in the `delivered is False` branch, so the
    scheduler's reminder sink recorded both shapes while this — the PRIMARY
    HTTP loop — recorded only one. The same lost prompt was auditable or not
    depending on which loop happened to deliver it (PR #14 panel review,
    GPT + Kimi).
    """
    repo = _AuditingRecapRepo()
    adapter = _RaisingAdapter()
    view = GameView(game_id="g1", game_version=5, audience_id="p1",
                    surface=Surface.TURN_PROMPT)
    with _bound(repo):
        app_module._build_view_sink({"slack": adapter})((view,), "C1")

    assert len(repo.audits) == 1, (
        f"a raised transport loses the prompt exactly as a refusal does, and "
        f"is recorded the same; got {repo.audits!r}")
    assert repo.audits[0].outcome == "delivery_failed", repo.audits[0]
    assert repo.audits[0].actor_id == "p1", (
        f"the row names the player whose prompt was lost; got "
        f"{repo.audits[0].actor_id!r}")


def test_a_fault_after_the_prompt_landed_is_not_a_lost_notification() -> None:
    """The `except` on that loop spans the bookkeeping that follows a
    delivery, not just the delivery. A prompt the player HAS, whose row could
    not be saved afterwards, must not be recorded as one they never got — the
    audit log would then name lost prompts that were delivered."""
    repo = _AuditingRecapRepo()
    adapter = _Adapter()          # delivers fine
    view = GameView(game_id="g1", game_version=5, audience_id="p1",
                    surface=Surface.TURN_PROMPT)

    import dalmuti4.http_api as http_api_mod
    prior = http_api_mod._save_prompt

    def boom(*a, **k):
        raise RuntimeError("prompt row store unreachable")

    http_api_mod._save_prompt = boom  # type: ignore[assignment]
    try:
        with _bound(repo):
            app_module._build_view_sink({"slack": adapter})((view,), "C1")
    finally:
        http_api_mod._save_prompt = prior  # type: ignore[assignment]

    assert [d["kind"] for d in adapter.delivered] == ["recap", "turn_prompt"], (
        f"the prompt did reach the player; got {adapter.delivered!r}")
    assert repo.audits == [], (
        f"a post-delivery bookkeeping fault is not a lost notification; got "
        f"{repo.audits!r}")


def test_a_stale_prompt_never_delivers_its_recap_dm() -> None:
    """A discarded stale prompt takes its recap down with it: the expansion
    rides the prompt's own freshness validation, so a window the game has
    left is never delivered — no duplicate recap beside the newer commit's
    own."""
    repo = _RecapRepo()
    adapter = _Adapter()
    stale = GameView(game_id="g1", game_version=4, audience_id="p1",
                     surface=Surface.TURN_PROMPT)
    with _bound(repo):
        app_module._build_view_sink({"slack": adapter})((stale,), "C1")

    assert adapter.delivered == [], (
        f"a discarded stale prompt must deliver no recap either; got "
        f"{adapter.delivered!r}")
