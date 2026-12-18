"""Lobby edge cases end to end: cancellation, host absence, seat compaction,
and host succession.

Drives the lobby verb set through the real command router against real
PostgreSQL and asserts the specific persisted outcome of each edge:

  * a host cancelling an open lobby moves it to status "cancelled" and FREES the
    channel — a fresh create then succeeds, because load_by_channel returns only
    live (lobby/active) games;
  * a non-host cannot cancel while the host is present, but CAN once the host is
    absent (an absent host never strands a lobby — cancel is claimable by any
    seated player when host_seat is None);
  * a leave compacts seat indices and, when the departing player was the host,
    clears host_seat so no stale reference survives; and
  * host SUCCESSION: once host_seat is None, the lobby engine's claim_host lets a
    remaining seated player take the controls and start the game.

A NOTE on succession's reachability through route(): claim_host IS a routable
verb (Finding 3's fix registered it in commands.HANDLERS and wired it into the
engine facade's lobby branch), so a host-abandoned STARTED game now has a
route()-surfaced recovery beyond cancel + recreate: a seated player may claim
the host controls directly. The succession path below still exercises the
engine/lobby layer, which remains the layer route()'s lobby branch dispatches
to.

# oft: test -> req~dom.dalmuti4.lobby~1
# oft: test -> req~dom.dalmuti4.command-router~1
"""

from __future__ import annotations

import itertools
import os
from collections.abc import Iterator

import pytest

from support import game_driver as gd

DB = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives the lobby verb set through route() against real "
           "PostgreSQL (D-002)",
)


@pytest.fixture
def bound_repo(postgres: object) -> Iterator[object]:
    yield gd.setup_repo(postgres)


def _open_lobby(repo: object, events: "itertools.count[int]", *,
                n_players: int = 3, channel: str = "C1") -> str:
    """create by p0 (host) + join to `n_players`, all OPEN (no start). Returns
    the game_id."""
    from dalmuti4 import commands as c

    roster = gd.players(n_players)
    created = c.route(gd.cmd("create", roster[0], events, channel=channel,
                             variant="great-dalmuti", workspace_id="W1"))
    assert created.denial is None, created.denial
    for player in roster[1:]:
        joined = c.route(gd.cmd("join", player, events, channel=channel))
        assert joined.denial is None, joined.denial
    return repo.load_by_channel(channel).game_id  # type: ignore[attr-defined]


@DB
def test_host_cancel_frees_the_channel(bound_repo: object) -> None:
    """A host cancelling an open lobby persists status 'cancelled' and frees the
    channel: load_by_channel returns None and a fresh create succeeds."""
    from dalmuti4 import commands as c

    repo = bound_repo
    events = itertools.count()
    game_id = _open_lobby(repo, events, n_players=3)

    cancelled = c.route(gd.cmd("cancel", "p0", events))
    assert cancelled.denial is None, cancelled.denial

    dead = repo.load_game(game_id)  # type: ignore[attr-defined]
    assert dead.status == "cancelled", "a cancelled lobby persists as cancelled"
    assert repo.load_by_channel("C1") is None, (  # type: ignore[attr-defined]
        "a cancelled game is no longer the channel's live game")

    # The channel is free: a brand-new create succeeds where the partial unique
    # index would have refused a second live game.
    recreated = c.route(gd.cmd("create", "p9", events, variant="president",
                               workspace_id="W1"))
    assert recreated.denial is None, (
        f"the freed channel must accept a new create, got {recreated.denial!r}")
    fresh = repo.load_by_channel("C1")  # type: ignore[attr-defined]
    assert fresh is not None and fresh.status == "lobby"
    assert fresh.state["variant"] == "president", "the new game is the freshly created one"
    assert fresh.game_id != game_id, "a new game id, not the cancelled one"


@DB
def test_non_host_cannot_cancel_while_host_present(bound_repo: object) -> None:
    """A seated non-host cannot cancel while the host holds the seat; the lobby
    stays live and open."""
    from dalmuti4 import commands as c

    repo = bound_repo
    events = itertools.count()
    _open_lobby(repo, events, n_players=3)

    denied = c.route(gd.cmd("cancel", "p1", events))
    assert denied.denial is not None, "a non-host cancel must be refused"
    assert "host" in denied.denial.lower(), (
        f"the denial should cite the host role, got {denied.denial!r}")

    still = repo.load_by_channel("C1")  # type: ignore[attr-defined]
    assert still is not None and still.status == "lobby", (
        "a refused cancel leaves the lobby live and open")
    assert still.state["lobby_state"] == "open"
    assert still.state["host_seat"] == 0, "the host still holds seat 0"


@DB
def test_non_host_can_cancel_when_host_absent(bound_repo: object) -> None:
    """Once the host leaves (host_seat None), a remaining seated player CAN
    cancel — an absent host never strands a lobby — and the channel is freed."""
    from dalmuti4 import commands as c

    repo = bound_repo
    events = itertools.count()
    game_id = _open_lobby(repo, events, n_players=3)

    # The host (p0) leaves the open lobby, clearing host_seat.
    left = c.route(gd.cmd("leave", "p0", events))
    assert left.denial is None, left.denial
    after_leave = repo.load_game(game_id)  # type: ignore[attr-defined]
    assert after_leave.state["host_seat"] is None, (
        "when the host leaves, host_seat is cleared")

    # A now-seated non-host (p1, compacted to seat 0) cancels the host-absent
    # lobby — permitted precisely because host_seat is None.
    cancelled = c.route(gd.cmd("cancel", "p1", events))
    assert cancelled.denial is None, (
        f"a seated player may cancel a host-absent lobby, got {cancelled.denial!r}")
    assert repo.load_by_channel("C1") is None, (  # type: ignore[attr-defined]
        "the host-absent lobby was cancelled and the channel freed")


@DB
def test_leave_compacts_seats_and_clears_host_on_host_departure(
        bound_repo: object) -> None:
    """A leave compacts seat indices; a non-host leave preserves the host's
    identity at its new index, while the host leaving clears host_seat."""
    from dalmuti4 import commands as c

    repo = bound_repo
    events = itertools.count()
    game_id = _open_lobby(repo, events, n_players=4)  # p0(host),p1,p2,p3

    # A non-host (p1) leaves: seats compact to [p0, p2, p3] and the host stays p0
    # at seat 0.
    left = c.route(gd.cmd("leave", "p1", events))
    assert left.denial is None, left.denial
    rec = repo.load_game(game_id)  # type: ignore[attr-defined]
    assert rec.state["seats"] == ["p0", "p2", "p3"], "the seat is released and compacted"
    assert rec.state["host_seat"] == 0 and rec.state["seats"][0] == "p0", (
        "a non-host leave keeps the host at its (still-correct) index")

    # Now the host (p0) leaves: seats compact to [p2, p3] and host_seat clears.
    left2 = c.route(gd.cmd("leave", "p0", events))
    assert left2.denial is None, left2.denial
    rec2 = repo.load_game(game_id)  # type: ignore[attr-defined]
    assert rec2.state["seats"] == ["p2", "p3"], "the host's seat is released and compacted"
    assert rec2.state["host_seat"] is None, "the departed host leaves no stale host_seat"


@DB
def test_host_succession_via_claim_host_then_start_at_engine_layer(
        bound_repo: object) -> None:
    """Host SUCCESSION: from a host-absent open lobby produced through route(), a
    remaining seated player claims the host controls and starts the game.

    claim_host IS a routable verb as of the Finding 3 fix; this test proves the
    succession at the lobby engine layer (the same layer route()'s lobby branch
    dispatches to) fed the exact host-absent state route() persisted, in
    addition to the routable-verb coverage in
    tests/test_gate_dom_lobby_dispatch.py.
    """
    from dalmuti4 import commands as c
    from dalmuti4.engine import lobby, variants
    from dalmuti4.contracts import Variant

    repo = bound_repo
    events = itertools.count()
    # Five seats so that after the host leaves, four remain — still at/above the
    # minimum, so the reclaimed host's start is not refused for want of players.
    game_id = _open_lobby(repo, events, n_players=5)

    # claim_host IS routable as of the Finding 3 fix: a seated player inherits
    # the controls of a game whose host went absent, which is what
    # pacing.notify_host_escalated announces to the channel.
    assert c.resolve_handler("claim_host") is not None

    # The host (p0) leaves through route(); host_seat is cleared and persisted.
    assert c.route(gd.cmd("leave", "p0", events)).denial is None
    state = repo.load_game(game_id).state  # type: ignore[attr-defined]
    assert state["host_seat"] is None and state["seats"] == ["p1", "p2", "p3", "p4"]

    # A start by a seated player is still refused through route() while
    # host_seat is None — `start` remains strictly HOST-gated; only
    # `claim_host` (exercised next, at the engine layer) fills the vacancy.
    refused = c.route(gd.cmd("start", "p1", events))
    assert refused.denial is not None and "host" in refused.denial.lower(), (
        "with no host seated, route() cannot start the game")

    # Engine-layer succession: reconstruct the persisted host-absent lobby, claim
    # the host as p1, and start — proving the lobby machine supports succession.
    status = lobby.LobbyStatus(
        state=lobby.LobbyState(str(state["lobby_state"])),
        variant=Variant(str(state["variant"])),
        channel_id="C1",
        seats=tuple(state["seats"]),
        host_seat=state["host_seat"],
        round_limit=state.get("round_limit"),
    )
    claimed = lobby.claim_host(status, "p1")
    assert claimed.denial is None, "a seated player may claim a host-absent lobby"
    assert claimed.status.host_seat == 0 and claimed.status.seats[0] == "p1", (
        "p1 takes the host controls at its compacted seat")

    ruleset = variants.resolve(str(state["variant"]))
    started = lobby.start_game(claimed.status, "p1", ruleset.min_players)
    assert started.denial is None and started.game_started, (
        "the reclaimed host can start the game (4 seated meets the minimum)")
    assert started.status.state is lobby.LobbyState.STARTED


@DB
def test_an_inactive_open_lobby_expires_and_the_channel_is_told(
        bound_repo: object) -> None:
    """req~dom.dalmuti4.lobby~1's "absent host" obstacle (must): an open lobby
    auto-cancels once the host has taken no action past the configured
    inactivity threshold. Before this, `AppConfig.lobby_expiry_days` was
    parsed by the composition root and referenced nowhere else in `src/`."""
    from datetime import datetime, timedelta, timezone

    from dalmuti4 import pacing
    from dalmuti4.contracts import Audience
    from support.fake_adapter import FakeAdapter

    repo = bound_repo
    events = itertools.count()
    game_id = _open_lobby(repo, events, n_players=3)

    deadline_at_creation = repo.load_deadline(game_id)  # type: ignore[attr-defined]
    assert deadline_at_creation is not None, (
        "an open lobby gets a deadline at creation, so a lobby nobody ever "
        "touches still comes due")

    # Advance the clock well past `lobby_expiry_days` (7, per the test
    # config) and run exactly one tick.
    tick_now = (datetime.now(timezone.utc) + timedelta(days=8)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    delivered_views: list = []
    sched = pacing.Scheduler(  # type: ignore[attr-defined]
        repo.config, repo,
        view_sink=lambda views, channel: delivered_views.extend(views))
    work = sched.tick_once(tick_now)
    assert any(w.action is pacing.AutoAction.EXPIRE_LOBBY for w in work), (
        f"the overdue open lobby must classify as EXPIRE_LOBBY, got {work}")

    rec = repo.load_game(game_id)  # type: ignore[attr-defined]
    assert rec.state["lobby_state"] == "cancelled"
    assert rec.status == "cancelled"
    assert repo.load_deadline(game_id) is None, (  # type: ignore[attr-defined]
        "the expiry clears the deadline so a later tick never re-fires it")

    sink = FakeAdapter()
    for view in delivered_views:
        sink.deliver(view, hand={})
    channel_texts = [p.text for p in sink.sent if p.audience is Audience.PUBLIC]
    assert any("cancel" in t.lower() for t in channel_texts), (
        f"no channel-visible expiry announcement was delivered; got "
        f"{channel_texts!r}")


@DB
def test_an_abandoned_hostless_lobby_still_expires(bound_repo: object) -> None:
    """The same auto-cancel, for the lobby that most needs it: one whose host
    has LEFT.

    `test_an_inactive_open_lobby_expires_and_the_channel_is_told` covers the
    host-present path — a host who is merely idle. This covers the host-absent
    one, and it was unreachable: `lobby.leave` unsets `host_seat` when the host
    departs, `next_deadline`'s open-lobby branch copies that None into
    `awaiting_seat`, and `classify_due_action` opened with a null-seat guard
    that returned NONE before the expiry branch was ever consulted. So a lobby
    with an idle host expired and a lobby with NO host never did.

    The worst case is the one this recovers: a host who creates a lobby alone
    and then leaves produces an EMPTY open lobby. Nobody can cancel it —
    `authorize` requires a seated player once `host_seat` is None, and there
    are no seated players — so the channel's one-live-game slot is held
    forever, and every later `create` in that channel is refused. That is
    exactly the abandonment req~dom.dalmuti4.lobby~1's auto-cancel obstacle
    (must) exists to recover from.

    Three seated players here rather than one, so the assertions are about the
    EXPIRY and not about an empty-lobby special case; the defect is identical
    either way, because it turns on `host_seat` being None and not on how many
    seats remain.
    """
    from datetime import datetime, timedelta, timezone

    from dalmuti4 import commands as c
    from dalmuti4 import pacing
    from dalmuti4.contracts import Audience
    from support.fake_adapter import FakeAdapter

    repo = bound_repo
    events = itertools.count()
    game_id = _open_lobby(repo, events, n_players=3)

    # The host leaves. This is what makes the lobby hostless, and it is a
    # perfectly ordinary thing for a host to do.
    left = c.route(gd.cmd("leave", "p0", events))
    assert left.denial is None, left.denial
    abandoned = repo.load_game(game_id)  # type: ignore[attr-defined]
    assert abandoned.state["host_seat"] is None, (
        "the host leaving must clear host_seat — the precondition this test "
        "is about")
    assert abandoned.state["lobby_state"] == "open", (
        "the lobby is still OPEN and still holds the channel's game slot")

    deadline = repo.load_deadline(game_id)  # type: ignore[attr-defined]
    assert deadline is not None, (
        "the hostless lobby must still carry a deadline, or nothing would ever "
        "come due for it")
    assert deadline.awaiting_seat is None, (
        "with no host there is no awaited seat — which is precisely the state "
        "the classifier used to short-circuit on")

    tick_now = (datetime.now(timezone.utc) + timedelta(days=8)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    delivered_views: list = []
    sched = pacing.Scheduler(  # type: ignore[attr-defined]
        repo.config, repo,
        view_sink=lambda views, channel: delivered_views.extend(views))
    work = sched.tick_once(tick_now)
    assert any(w.action is pacing.AutoAction.EXPIRE_LOBBY for w in work), (
        f"an overdue open lobby must classify as EXPIRE_LOBBY whether or not "
        f"it still has a host; got {work}")

    rec = repo.load_game(game_id)  # type: ignore[attr-defined]
    assert rec.state["lobby_state"] == "cancelled"
    assert rec.status == "cancelled"
    assert repo.load_by_channel("C1") is None, (  # type: ignore[attr-defined]
        "the expiry must free the channel — holding the slot forever is the "
        "harm this recovers from")
    assert repo.load_deadline(game_id) is None, (  # type: ignore[attr-defined]
        "the expiry clears the deadline so a later tick never re-fires it")

    sink = FakeAdapter()
    for view in delivered_views:
        sink.deliver(view, hand={})
    channel_texts = [p.text for p in sink.sent if p.audience is Audience.PUBLIC]
    assert any("cancel" in t.lower() for t in channel_texts), (
        f"no channel-visible expiry announcement was delivered; got "
        f"{channel_texts!r}")
