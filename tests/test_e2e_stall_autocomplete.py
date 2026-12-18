"""Stall -> auto-pass -> the game still completes, end to end -- plus the
game-identity guard that closes the stale-deadline hazard the scheduler half
of this file exercises.

Two DB-lane tests drive a real game through route() until a seat holds the
turn mid-trick, then let that seat STALL by writing a past-due deadline and
run the real `Scheduler.tick_once`. Asserts the scheduler's guarantees against
real PostgreSQL:

  * a stalled mid-trick seat is auto-passed exactly once — the version advances
    by one per tick and the turn pointer moves on;
  * a re-tick over the same (already-advanced) turn is IDEMPOTENT — the stall
    event_id's receipt short-circuits route(), so nothing is double-applied and
    the version does not advance again; and
  * a game that suffered an auto-pass still progresses to a clean status
    "complete".

The auto-pass path requires a live trick where the awaited seat is NOT leading
(a lead cannot be auto-played — it is a discretionary card choice, which
escalates to the host instead). So the driver first has the dealt leader
(round one's randomly-drawn seat, D-031) lead a real card, leaving the first
seat holding a legal reply awaited mid-trick-live — exactly the auto-passable
case.

Three PURE tests follow, none of which opens a connection: a hand-built fake
repository stands in for PostgreSQL. They assert `route`'s game-identity
guard -- a synthetic command carrying a dead game's id cannot be applied to
its successor. The last of the three assembles the full hazard (a scan that
returned a game which died before the dispatch reached it, a failed
`clear_deadline`, a channel that has moved on to a new live game, and a seat
index that happens to coincide) and drives it through the real
`Scheduler.tick_once`. The fake repositories feed that dead record in directly,
which is what makes these tests independent of the store's own
`g.status IN ('lobby','active')` predicate: they pin the LAST line of defence,
not the first.

# oft: test -> req~dom.dalmuti4.scheduler~1
# oft: test -> req~dom.dalmuti4.stall-handling~1
"""

from __future__ import annotations

import itertools
import os
from collections.abc import Iterator

import pytest

from support import game_driver as gd

DB = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives the real Scheduler over a routed game against PostgreSQL (D-002)",
)

PAST = "2026-07-01T00:00:00Z"      # a deadline already overdue
NOW = "2026-07-21T00:00:00Z"       # the tick clock, well past PAST


@pytest.fixture
def bound_repo(postgres: object) -> Iterator[object]:
    yield gd.setup_repo(postgres)


def _weakest_lead(state: dict, seat: int) -> tuple[str, dict]:
    """The seat's WEAKEST legal lead — fewest cards, then highest (weakest)
    rank — chosen so another seat most plausibly holds a genuine reply."""
    from dalmuti4.contracts import Variant
    from dalmuti4.engine.validation import enumerate_legal_plays

    variant = Variant("great-dalmuti")
    hand = gd.int_hand(state["hands"][str(seat)])
    legal = enumerate_legal_plays(variant, hand, gd.pile_of(state), seat)
    assert legal, "a seat holding cards always has a legal lead"
    weakest = min(legal, key=lambda p: (p.count + p.wilds, -p.rank))
    return "play", {"seat": str(seat), "rank": str(weakest.rank),
                    "count": str(weakest.count), "wilds": str(weakest.wilds)}


def _lead_into_live_trick(repo: object, game_id: str,
                          events: "itertools.count[int]") -> tuple[object, int]:
    """Lead weakest sets until the trick stands LIVE with a seat genuinely
    awaited, and return `(record, awaited_seat)`.

    The awaited seat is the first one the post-commit auto-pass cascade
    STOPPED on — a seat holding a legal reply, which is exactly the shape a
    stall needs. If nobody could beat a lead, the cascade sweeps the trick
    closed and the leader leads again; the loop bounds that at 60 leads.
    Seat arithmetic is read from state, never assumed, because round one's
    leader is a random draw (D-031).
    """
    from dalmuti4 import commands as c

    for _ in range(60):
        rec = repo.load_game(game_id)  # type: ignore[attr-defined]
        state = rec.state
        seat = int(state["current_seat"])  # type: ignore[arg-type]
        if state["trick_state"] == "trick_live":
            return rec, seat
        _, args = _weakest_lead(state, seat)
        dispatch = c.route(gd.cmd("play", str(state["seats"][seat]), events,
                                  **args))
        assert dispatch.denial is None, dispatch.denial
    raise AssertionError("no seat ever held a genuine reply to a lead")


def _stall_deadline(game_id: str, version: int, seat: int) -> object:
    """A past-due deadline naming (version, seat) — as if the seat let its turn
    lapse."""
    from dalmuti4.contracts import Deadline

    return Deadline(game_id=game_id, game_version=version, awaiting_seat=seat,
                    reminder_due_at=PAST, stall_due_at=PAST, reminders_sent=1)


@DB
def test_stall_auto_pass_advances_once_and_is_idempotent(bound_repo: object) -> None:
    """A stalled mid-trick seat is auto-passed exactly once; a re-tick over the
    same turn version applies nothing (the stall receipt short-circuits it)."""
    from dalmuti4 import pacing

    repo = bound_repo
    events = itertools.count()
    game_id, _ = gd.create_join_start(repo, "great-dalmuti", 2, events)

    led, stalled_seat = _lead_into_live_trick(repo, game_id, events)
    version_before = led.version  # the awaited seat is stalled at this version

    # The awaited seat stalls: overwrite the turn's deadline with an overdue one.
    repo.upsert_deadline(_stall_deadline(game_id, version_before, stalled_seat))  # type: ignore[attr-defined]

    sched = pacing.Scheduler(repo.config, repo)  # type: ignore[attr-defined]
    work = sched.tick_once(NOW)

    assert len(work) == 1 and work[0].action is pacing.AutoAction.AUTO_PASS, (
        f"the overdue mid-trick seat must be auto-passed, got {work}")
    advanced = repo.load_game(game_id)  # type: ignore[attr-defined]
    assert advanced.version > version_before, (
        "the auto-pass commits — the stall's own pass and any cascade it "
        "forces each bump the version")
    assert advanced.state["current_seat"] != stalled_seat, (
        "the stalled seat no longer holds the turn")
    current = advanced.state["current_seat"]
    if current is not None:
        # route() wrote the next awaited seat's deadline in the same commit.
        nxt = repo.load_deadline(game_id)  # type: ignore[attr-defined]
        assert nxt is not None and nxt.awaiting_seat == current

    # Idempotency: simulate a concurrent/overlapping tick that had loaded the
    # PRE-advance deadline (same version, same seat) by putting it back overdue.
    repo.upsert_deadline(_stall_deadline(game_id, version_before, stalled_seat))  # type: ignore[attr-defined]
    sched.tick_once(NOW)

    replayed = repo.load_game(game_id)  # type: ignore[attr-defined]
    assert replayed.version == advanced.version, (
        "the second tick's auto-pass carried the same (game, version) stall "
        "event id, so route() replayed the receipt and applied nothing")
    assert replayed.state["current_seat"] == advanced.state["current_seat"], (
        "no double-advance")


@DB
def test_stalled_game_still_completes(bound_repo: object) -> None:
    """After a real auto-pass, the game remains fully playable and is driven to a
    clean status 'complete' with a winner named."""
    from dalmuti4 import pacing
    from dalmuti4.contracts import Variant

    repo = bound_repo
    events = itertools.count()
    game_id, _ = gd.create_join_start(repo, "great-dalmuti", 2, events)

    led, stalled_seat = _lead_into_live_trick(repo, game_id, events)
    repo.upsert_deadline(_stall_deadline(game_id, led.version, stalled_seat))  # type: ignore[attr-defined]

    sched = pacing.Scheduler(repo.config, repo)  # type: ignore[attr-defined]
    work = sched.tick_once(NOW)
    assert work and work[0].action is pacing.AutoAction.AUTO_PASS
    assert repo.load_game(game_id).version > led.version  # type: ignore[attr-defined]

    # The game survived the auto-pass and plays through to completion.
    final = gd.play_to_game_over(repo, game_id, Variant("great-dalmuti"), events)
    assert final.status == "complete", "the game completes despite the stall"
    standings = final.state["standings"]
    assert {s["player_id"] for s in standings} == set(final.state["seats"])
    for s in standings:
        assert s["rounds_played"] == 2, "both rounds finished for every player"


def _record(game_id: str = "G2", status: str = "active",
           state: dict[str, object] | None = None) -> object:
    """A minimal GameRecord for the identity-guard tests below. This file has
    no existing `_record` helper (unlike test_gate_dom_repository.py's), so
    this one is local and unit-scoped: it never touches PostgreSQL. `state`
    defaults to seatless so `authorize` denies CURRENT_SEAT predictably when a
    test does not care about the specific denial."""
    from dalmuti4.contracts import GameRecord, Variant

    return GameRecord(
        game_id=game_id,
        version=1,
        variant=Variant.GREAT_DALMUTI,
        status=status,
        state=state if state is not None else {},
    )


def test_route_refuses_a_command_naming_a_game_the_channel_no_longer_holds(
        monkeypatch) -> None:
    """A synthetic command carrying a dead game's id cannot write to its
    successor.

    The scheduler names the game from the record it SCANNED while `route` loads
    by CHANNEL, so the two can disagree: a deadline belonging to game G1 in
    channel C -- where C has since acquired live game G2 -- produced a command
    carrying G1's actor and seat that was routed against G2. The receipt key is
    `{G1_id}:{version}:stall`, so idempotency does not stop it: it names G1.

    A `record.status` guard in `classify_due_action` does NOT fix this. G2 is
    active. Only comparing the two game ids does.
    """
    from dalmuti4 import commands
    from dalmuti4.contracts import GameCommand

    loaded = _record(game_id="G2", status="active")

    class _Repo:
        def find_event_receipt(self, platform, event_id):
            return None

        def load_by_channel(self, channel_id):
            assert channel_id == "C"
            return loaded

        def write_audit(self, event):
            self.audits.append(event)

        audits: list = []

    repo = _Repo()
    repo.audits = []
    monkeypatch.setattr(commands, "_repository", repo)

    stale = GameCommand(
        game_id="G1",              # the cancelled game the deadline belonged to
        channel_id="C",
        actor_id="U1",
        verb="auto_pass",
        args={"seat": "0"},
        platform="slack",
        event_id="G1:7:stall",
    )

    dispatch = commands.route(stale, now="2026-07-31T00:00:00Z")

    assert dispatch.denial == (
        "that game is no longer the live game in this channel"), (
        f"a command naming G1 was routed against G2: denial={dispatch.denial!r}")
    assert dispatch.views == (), "a refused cross-game command must emit nothing"
    # AuditEvent has no `.action` field (it is event/game_id/actor_id/outcome/
    # detail) -- `.outcome` is the field the guard stamps "game_mismatch" into.
    assert [a.outcome for a in repo.audits] == ["game_mismatch"], (
        f"expected one game_mismatch audit, got "
        f"{[a.outcome for a in repo.audits]}")


def test_route_admits_a_command_naming_the_loaded_game(monkeypatch) -> None:
    """The guard fires on a MISMATCH, not on every command carrying a game id.

    Without this control the test above passes against a `route` that refuses
    every synthetic command outright, which would break the scheduler's
    auto-pass entirely while reading green.
    """
    from dalmuti4 import commands
    from dalmuti4.contracts import GameCommand

    loaded = _record(game_id="G2", status="active")

    class _Repo:
        def find_event_receipt(self, platform, event_id):
            return None

        def load_by_channel(self, channel_id):
            return loaded

        def write_audit(self, event):
            pass

    monkeypatch.setattr(commands, "_repository", _Repo())

    matching = GameCommand(
        game_id="G2",              # the game the channel actually holds
        channel_id="C",
        actor_id="U1",
        verb="auto_pass",
        args={"seat": "0"},
        platform="slack",
        event_id="G2:1:stall",
    )

    dispatch = commands.route(matching, now="2026-07-31T00:00:00Z")

    assert dispatch.denial != (
        "that game is no longer the live game in this channel"), (
        "the identity guard refused a command naming the loaded game")


def _config() -> object:
    """The AppConfig the Scheduler needs to classify due work. Values mirror
    test_gate_dom_scheduler.py's; only the two pacing intervals are read on this
    path, and both deadline instants are already absolute and overdue."""
    from dalmuti4.contracts import AppConfig

    return AppConfig(
        database_url="postgresql://localhost/dalmuti4_test",
        port=8123,
        enabled_platforms=("slack",),
        reminder_interval_hours=24,
        stall_threshold_hours=48,
        lobby_expiry_days=7,
        scheduler_tick_seconds=300,
    )


def _trick_live_state(seats: list[str], current_seat: int) -> dict[str, object]:
    """A mid-trick state where `current_seat` is awaited and NOT leading — the
    one shape `classify_due_action` answers with AUTO_PASS and the one
    `trick.apply_pass` accepts (a standing pile played by another seat)."""
    return {
        "variant": "great-dalmuti",
        "seats": list(seats),
        "current_seat": current_seat,
        "trick_state": "trick_live",
        "consecutive_passes": 0,
        "seats_holding_cards": [0, 1, 2, 3],
        "last_seat_to_play": 3,
        "finish_order": [],
        "pile": {"is_open": False, "rank": 5, "count": 1, "played_by_seat": 3},
        "hands": {"0": {"5": 3}, "1": {"6": 1}, "2": {"7": 1}, "3": {"8": 1}},
        "round_limit": 2,
    }


def test_a_stale_deadline_cannot_be_routed_against_a_successor_game(
        monkeypatch) -> None:
    """The full hazard, assembled and refused, driven through the scheduler.

    Every precondition at once: `clear_deadline` failed for cancelled game G1,
    so G1's deadline is still due; the scan handed G1 back (it was live when
    read, and died before the dispatch reached it -- the window the store's
    status predicate cannot close); channel C now holds live game G2; the same
    actor is seated in G2; and the seat index G1 named is G2's current seat, so every
    downstream refusal (`authorize`'s CURRENT_SEAT check, `trick.apply_pass`'s
    `current_seat != seat_index` guard) would let it through. Only the
    `authorize` half is asserted below, via a direct `commands.authorize` call
    against the loaded G2 record. `trick.apply_pass` never executes on this
    green path -- the identity guard fires before route() reaches the engine
    -- so that half rests on the one-time mutation run described next, not on
    an assertion in this test.

    The receipt key is `{G1_id}:{version}:stall`, so idempotency does not stop
    it either: it names G1, and G2 has never seen that key.

    Nothing but the game-identity comparison stands between the tick and a
    cross-game write. Verified by commenting the comparison out: the tick then
    auto-passes G2's current seat and commits version 2.
    """
    from dataclasses import replace as _replace

    from dalmuti4 import commands, pacing

    seats = ["U1", "U2", "U3", "U4"]
    # G1 died mid-trick with seat 0 awaited; its deadline outlived it.
    dead = _replace(
        _record(game_id="G1", status="cancelled",
                state=_trick_live_state(seats, current_seat=0)),
        version=7,
    )
    # C's successor game: same roster, and seat 0 — G1's awaited seat, whose
    # occupant U1 becomes the synthetic command's actor — holds G2's turn.
    live = _record(game_id="G2", status="active",
                   state=_trick_live_state(seats, current_seat=0))
    stale = _stall_deadline("G1", 7, 0)   # survived a failed clear_deadline

    class _Repo:
        """A repository that WOULD accept the cross-game write. `commit_turn`
        bumps the version the channel holds exactly as the real store does, so
        the version assertion below fails if anything commits against G2."""

        def __init__(self) -> None:
            self.config = _config()
            self.live = live
            self.audits: list = []
            self.commits: list = []
            self.cleared: list[str] = []

        def games_with_due_deadlines(self, now):
            # The record as the scan read it, before G1 died. The real store now
            # filters dead games out, which closes the steady state but not this
            # window -- so the guard downstream still has to hold.
            return (dead,)

        def load_deadline(self, game_id):
            return stale if game_id == "G1" else None

        def channel_of(self, game_id):
            return "C"

        def load_by_channel(self, channel_id):
            assert channel_id == "C"
            return self.live         # the channel holds G1's SUCCESSOR now

        def find_event_receipt(self, platform, event_id):
            return None              # the key names G1; G2 has never seen it

        def write_audit(self, event):
            self.audits.append(event)

        def clear_deadline(self, game_id):
            self.cleared.append(game_id)

        def commit_turn(self, record, expected_version, receipt, audits,
                        deadline=None, play=None, retire_board=False):
            self.commits.append(record)
            self.audits.extend(audits)
            committed = _replace(record, version=record.version + 1)
            self.live = committed
            return committed

    repo = _Repo()
    monkeypatch.setattr(commands, "_repository", repo)

    # A recording passthrough over the REAL route: the scheduler discards the
    # Dispatch, and the denial string is part of the contract this test pins.
    # `route` still runs in full — this only keeps what it returned.
    routed: list = []
    real_route = commands.route

    def _recording_route(command, now=None):
        dispatch = real_route(command, now=now)
        routed.append(dispatch)
        return dispatch

    monkeypatch.setattr(commands, "route", _recording_route)

    sched = pacing.Scheduler(repo.config, repo)
    work = sched.tick_once(NOW)

    # The tick really did reach route with the auto-pass: without this the
    # assertions below would also hold for a tick that classified nothing.
    assert len(work) == 1 and work[0].action is pacing.AutoAction.AUTO_PASS, (
        f"the stale deadline must still classify as an auto-pass, got {work}")
    assert len(routed) == 1, "the tick must have routed exactly one command"
    command = routed[0].command
    assert command.game_id == "G1", "the command carries the DEAD game's id"
    assert command.actor_id == "U1" and command.args["seat"] == "0"
    assert command.event_id == "G1:7:stall", (
        "the receipt key names G1, so idempotency cannot stop this")

    # The hazard is fully assembled: authorization against the game actually
    # loaded (G2) ALLOWS this command. Every downstream refusal would let it
    # through, so the identity guard is the only thing left.
    handler = commands.resolve_handler("auto_pass")
    assert commands.authorize(handler, command, live) is None, (
        "the test does not assemble the hazard: G2 would have refused this "
        "command anyway, so it proves nothing about the identity guard")

    assert routed[0].denial == (
        "that game is no longer the live game in this channel"), (
        f"a command naming G1 was routed against G2: "
        f"denial={routed[0].denial!r}")
    assert routed[0].views == (), "a refused cross-game command emits nothing"

    # Both halves of the audit contract: a rename of either string would leave
    # the guard's own unit tests green while breaking what this test consumes.
    assert [(a.event, a.outcome) for a in repo.audits] == [
        ("command.game_mismatch", "game_mismatch")], (
        f"the tick wrote to G2 on a deadline belonging to G1: "
        f"audits={[(a.event, a.outcome) for a in repo.audits]}")
    assert repo.audits[0].detail["loaded_game_id"] == "G2"

    # G2 was never written to. `commit_turn` above bumps `self.live`, so this
    # is a real observation of the successor's version, not a restatement of
    # `_record`'s constant: a single commit would make it 2.
    assert repo.commits == [], (
        f"the tick committed against the successor game: {repo.commits}")
    assert repo.load_by_channel("C").version == 1, (
        "G2's version was bumped by a command naming G1")

    # Residual 2(a) from the follow-ups findings, recorded in code rather than
    # left as dead scaffolding: on a guard refusal, `_apply_auto_action`
    # returns WITHOUT clearing the deadline, so G1's stale row is never
    # cleared here and would re-fire on every subsequent tick. Not a
    # regression -- pre-guard the same row re-fired writing `command.denied`
    # instead -- but if this assertion ever fails, the per-tick residual has
    # been fixed and the findings document should be updated alongside it.
    assert repo.cleared == [], (
        f"clear_deadline was called on a refused stale deadline: "
        f"{repo.cleared}")
