"""Cancelling an ACTIVE game end to end: abandonment recovery and strict host.

Drives a real game through route() against real PostgreSQL, then proves the
FIX B recovery: an ACTIVE game whose host was unset by escalation (host_seat
None, deadline cleared) can be cancelled by any SEATED player, which frees the
channel so a fresh create succeeds. Also proves the host may cancel their own
active game, a non-host may NOT while a host is present, and join/leave/start
stay refused on an active game.

Before FIX B a host-abandoned active game wedged the channel forever: cancel
was denied in authorize (scoped to an OPEN lobby) AND rejected by the engine's
lobby branch (any lobby verb on a non-open state), so no routed verb could
recover it.

# oft: test -> req~dom.dalmuti4.lobby~1
# oft: test -> req~dom.dalmuti4.command-router~1
"""

from __future__ import annotations

import itertools
import os
from collections.abc import Iterator

import pytest

from dalmuti4.contracts import AuditEvent, GameRecord
from support import game_driver as gd

DB = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives active-game cancel through route() against real "
           "PostgreSQL (D-002)",
)


@pytest.fixture
def bound_repo(postgres: object) -> Iterator[object]:
    yield gd.setup_repo(postgres)


def _abandon_active_game(repo: object, game_id: str) -> None:
    """Simulate host-escalation on a stalled ACTIVE game: unset host_seat and
    clear the deadline, exactly as pacing._escalate_to_host does (the lobby's
    `host_inactive` started-branch), leaving the game active with no host and no
    pending deadline — the wedge FIX B must be able to clear."""
    from dalmuti4.store import EventReceipt

    rec = repo.load_game(game_id)  # type: ignore[attr-defined]
    assert rec.status == "active" and rec.state["host_seat"] is not None
    state = dict(rec.state)
    state["host_seat"] = None
    abandoned = GameRecord(rec.game_id, rec.version, rec.variant, rec.status, state)
    repo.commit_turn(  # type: ignore[attr-defined]
        abandoned, rec.version,
        EventReceipt("system", f"{game_id}:abandon", game_id, "escalated", ""),
        (AuditEvent("stall.escalated", game_id, "system",
                    "escalated_to_host", {}),))
    repo.clear_deadline(game_id)  # type: ignore[attr-defined]


@DB
def test_seated_player_cancels_abandoned_active_game_and_frees_channel(
        bound_repo: object) -> None:
    """A SEATED non-host cancels a host-abandoned active game: status becomes
    'cancelled', the deadline is cleared, load_by_channel returns None, and a
    fresh create in the channel SUCCEEDS."""
    from dalmuti4 import commands as c

    repo = bound_repo
    events = itertools.count()
    game_id, _ = gd.create_join_start(repo, "great-dalmuti", 2, events)  # host p0

    _abandon_active_game(repo, game_id)
    after = repo.load_game(game_id)  # type: ignore[attr-defined]
    assert after.status == "active" and after.state["host_seat"] is None
    assert repo.load_deadline(game_id) is None, (  # type: ignore[attr-defined]
        "escalation cleared the deadline")

    # A seated non-host (p1) cancels the abandoned active game.
    cancelled = c.route(gd.cmd("cancel", "p1", events))
    assert cancelled.denial is None, (
        f"a seated player must be able to cancel an abandoned active game, got "
        f"{cancelled.denial!r}")

    dead = repo.load_game(game_id)  # type: ignore[attr-defined]
    assert dead.status == "cancelled", "the abandoned active game persists cancelled"
    assert repo.load_deadline(game_id) is None, (  # type: ignore[attr-defined]
        "cancel clears any pending deadline")
    assert repo.load_by_channel("C1") is None, (  # type: ignore[attr-defined]
        "the cancelled game is no longer the channel's live game")

    # The channel is free: a brand-new create succeeds.
    recreated = c.route(gd.cmd("create", "p9", events, variant="president",
                               workspace_id="W1"))
    assert recreated.denial is None, (
        f"the freed channel must accept a new create, got {recreated.denial!r}")
    fresh = repo.load_by_channel("C1")  # type: ignore[attr-defined]
    assert fresh is not None and fresh.status == "lobby"
    assert fresh.game_id != game_id, "a new game id, not the cancelled one"


@DB
def test_host_cancels_own_active_game(bound_repo: object) -> None:
    """The host may cancel their own ACTIVE game (not just an open lobby).

    PR-047a (derived, D-005): "a session ends when the host ends it ..." —
    the host-ends-it half of that ruling, proved by the status becoming
    "cancelled" below. See test_e2e_refusals.py::test_round_limit_is_honored_exactly
    for the other half (the round limit is reached)."""
    from dalmuti4 import commands as c

    repo = bound_repo
    events = itertools.count()
    game_id, _ = gd.create_join_start(repo, "great-dalmuti", 2, events)  # host p0

    cancelled = c.route(gd.cmd("cancel", "p0", events))
    assert cancelled.denial is None, (
        f"the host may cancel their own active game, got {cancelled.denial!r}")
    assert repo.load_game(game_id).status == "cancelled"  # type: ignore[attr-defined]
    assert repo.load_by_channel("C1") is None  # type: ignore[attr-defined]


@DB
def test_non_host_cannot_cancel_active_game_while_host_present(
        bound_repo: object) -> None:
    """A non-host cannot cancel an ACTIVE game while a host is still seated; the
    game stays live and active (strict host)."""
    from dalmuti4 import commands as c

    repo = bound_repo
    events = itertools.count()
    gd.create_join_start(repo, "great-dalmuti", 2, events)  # host p0 present

    denied = c.route(gd.cmd("cancel", "p1", events))
    assert denied.denial is not None, "a non-host cancel must be refused"
    assert "host" in denied.denial.lower(), (
        f"the denial should cite the host role, got {denied.denial!r}")
    still = repo.load_by_channel("C1")  # type: ignore[attr-defined]
    assert still is not None and still.status == "active", (
        "a refused cancel leaves the active game live")
    assert still.state["host_seat"] == 0, "the host still holds seat 0"


@DB
def test_join_leave_start_still_refused_on_active_game(bound_repo: object) -> None:
    """join/leave/start remain refused on an ACTIVE game — only cancel was
    widened; you cannot join, leave, or (re)start a game in progress."""
    from dalmuti4 import commands as c

    repo = bound_repo
    events = itertools.count()
    gd.create_join_start(repo, "great-dalmuti", 2, events)  # p0..p3, active

    joined = c.route(gd.cmd("join", "p9", events))
    assert joined.denial is not None, "join on an active game must be refused"

    left = c.route(gd.cmd("leave", "p1", events))
    assert left.denial is not None, "leave on an active game must be refused"

    restart = c.route(gd.cmd("start", "p0", events))
    assert restart.denial is not None, (
        "start on an already-active game must be refused")

    still = repo.load_by_channel("C1")  # type: ignore[attr-defined]
    assert still is not None and still.status == "active", (
        "the refused roster verbs left the active game untouched")


@DB
def test_cancelling_delivers_an_announcement_the_channel_can_see(
        bound_repo: object) -> None:
    """A cancel must produce channel-visible text, not just an ephemeral ack to
    the actor. `render_board` reads only `public_projection`, which omits
    `lobby_state`, so the trailing board after a cancel is byte-identical to
    the one before it (req~dom.dalmuti4.lobby~1, must)."""
    from dalmuti4 import commands as c
    from dalmuti4.contracts import Audience
    from support.fake_adapter import FakeAdapter

    repo = bound_repo
    events = itertools.count()
    gd.create_join_start(repo, "great-dalmuti", 2, events)  # host p0, active

    dispatch = c.route(gd.cmd("cancel", "p0", events))
    assert dispatch.denial is None, dispatch.denial

    sink = FakeAdapter()
    for view in dispatch.views:
        sink.deliver(view, hand={})

    channel_texts = [p.text for p in sink.sent if p.audience is Audience.PUBLIC]
    assert any("cancel" in t.lower() for t in channel_texts), (
        f"no channel-visible cancellation text was delivered; got {channel_texts!r}")
