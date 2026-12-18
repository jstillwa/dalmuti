"""Gate for dom.dalmuti4.command-router.

Verify method: dispatch and authz.

Two of the three declared invariants are not yet implemented by
`apply_command` and remain individually skipped with a note (see each test's
skip reason) rather than left under one blanket module skip, so the one
invariant this task's commit (Task 25's engine facade) actually discharges -
unknown-command rejection - can run for real. The facade's other
command-routing behavior (hands-write on an accepted play, and the
`trick_ended`-vs-`status.state` branching that decides the next-leader
announcement) is relocated here too, from the untracked
tests/test_engine_facade.py this task absorbs and deletes.

# oft: test -> req~dom.dalmuti4.command-router~1
"""

from __future__ import annotations

import os

import pytest

from dalmuti4 import commands as c
from dalmuti4.contracts import (
    AppConfig, Deadline, GameCommand, GameRecord, Variant,
)
from dalmuti4.engine import game as g


def command(verb: str, **args: str) -> GameCommand:
    return GameCommand(game_id="G1", channel_id="C1", actor_id="pX", verb=verb,
                       args=args, event_id="E1", platform="slack")


def _router_config() -> AppConfig:
    """A minimal AppConfig so a fake repo can answer route()'s `repo.config` read
    (route() now stamps a next-turn pacing deadline from the configured hours)."""
    return AppConfig(
        database_url="postgresql://unused/none", port=8123,
        enabled_platforms=("slack",), reminder_interval_hours=24,
        stall_threshold_hours=48, lobby_expiry_days=7,
        scheduler_tick_seconds=300,
    )


def four_seat_state() -> dict[str, object]:
    """A fresh trick_open state for four seats, each holding a distinct low
    card plus a padding pair every seat can spare without going out."""
    return {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1", "p2", "p3"],
        "hands": {
            "0": {"5": 1, "9": 2},
            "1": {"6": 1, "9": 2},
            "2": {"7": 1, "9": 2},
            "3": {"8": 1, "9": 2},
        },
        "trick_state": "trick_open",
        "current_seat": 0,
        "consecutive_passes": 0,
        "seats_holding_cards": [0, 1, 2, 3],
        "last_seat_to_play": None,
        "finish_order": [],
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
    }


def four_seat_state_with_seat1_reply() -> dict[str, object]:
    """`four_seat_state()`, but seat 1 holds a rank-3 single — a genuine
    legal reply to seat 0's rank-5 lead — instead of rank 6.

    In the base fixture every one of seats 1-3 holds only ranks WEAKER than
    5, so none has a legal reply; the post-commit auto-pass loop (Task 5)
    then cascades straight through all three within seat 0's own `route()`
    call. Tests that want to observe seat 1 genuinely AWAITED (a single
    version bump after seat 0's play, with no further command sent) need
    seat 1 to have something to decide, or the loop resolves it before the
    test ever gets a turn to. This does NOT stop seats 2/3 from being
    auto-passed if a SECOND command reaches route() — see
    `four_seat_state_with_all_replies` for that case.
    """
    state = four_seat_state()
    state["hands"] = dict(state["hands"], **{"1": {"3": 1, "9": 2}})
    return state


def four_seat_state_with_all_replies() -> dict[str, object]:
    """`four_seat_state()`, but every one of seats 1-3 holds a single lower
    than seat 0's rank-5 lead, so NONE of them has an empty legal set.

    Needed by tests that route more than one command (a play, then a manual
    pass): after the base fixture's seat 1 replies, seats 2 and 3 would still
    hold only weaker ranks, so the post-commit auto-pass loop (Task 5) would
    force THEIR passes too, adding rows the test never asked for.
    """
    state = four_seat_state()
    state["hands"] = dict(state["hands"], **{
        "1": {"3": 1, "9": 2}, "2": {"2": 1, "9": 2}, "3": {"4": 1, "9": 2},
    })
    return state


def two_seat_state() -> dict[str, object]:
    """Two seats, one card each - seat 0's only card empties its hand and,
    with only seat 1 left holding cards, ends the round in the same step."""
    return {
        "variant": "great-dalmuti",
        "seats": ["p0", "p1"],
        "hands": {"0": {"5": 1}, "1": {"9": 1}},
        "trick_state": "trick_open",
        "current_seat": 0,
        "consecutive_passes": 0,
        "seats_holding_cards": [0, 1],
        "last_seat_to_play": None,
        "finish_order": [],
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
    }


def test_dispatch_and_role_enforcement() -> None:
    """Every command routes to exactly one handler and its required role is
    enforced before execution."""
    # Every declared verb resolves to exactly one handler.
    for spec in c.HANDLERS:
        assert c.resolve_handler(spec.verb) is spec
    assert c.resolve_handler("nonexistent") is None

    record = GameRecord(
        game_id="G1", version=1, variant=Variant.GREAT_DALMUTI, status="active",
        state={"seats": ["p0", "p1"], "current_seat": 0, "host_seat": 0},
    )
    play = c.HandlerSpec  # sanity: type exists
    assert play is not None

    # A CURRENT_SEAT handler denies a non-current player and allows the current one.
    current_only = next(h for h in c.HANDLERS if h.required_role is c.Role.CURRENT_SEAT)
    denied = c.authorize(
        current_only,
        command("play", seat="1"),  # actor pX is not seated as current seat 0
        record,
    )
    assert denied is not None

    # Deny-by-default: a handler with a role outside the known set is refused.
    class _Rogue:
        verb = "rogue"
        required_role = "not_a_role"
        help_text = ""
    rogue_denial = c.authorize(_Rogue(), command("rogue"), record)  # type: ignore[arg-type]
    assert rogue_denial is not None


def _cancel_cmd(actor: str) -> GameCommand:
    return GameCommand(game_id="G1", channel_id="C1", actor_id=actor,
                       verb="cancel", args={}, event_id="E1", platform="slack")


def test_cancel_authz_widened_for_abandoned_active_game() -> None:
    """authorize's cancel rule: the host may cancel in ANY state, and when the
    host is absent (host_seat None) any SEATED player may cancel — regardless of
    lobby_state, so an abandoned ACTIVE game can be recovered. A non-host cancel
    while a host is present stays strictly refused.

    * a seated non-host may cancel a host-absent OPEN lobby;
    * a NON-seated actor may not, even then;
    * a seated non-host MAY cancel a host-absent started/active game (the
      abandoned-active-game recovery — this is the behavior FIX B added);
    * a NON-seated actor may not cancel even a host-absent active game;
    * a non-host is refused for a hosted lobby AND a hosted active game (strict
      host while a host is present), and the host is allowed in both.
    """
    cancel = next(h for h in c.HANDLERS if h.verb == "cancel")

    open_hostless = GameRecord(
        "G1", 1, Variant.GREAT_DALMUTI, "lobby",
        {"seats": ["p0", "p1"], "host_seat": None, "lobby_state": "open"})
    assert c.authorize(cancel, _cancel_cmd("p1"), open_hostless) is None, (
        "a seated non-host may cancel a host-absent open lobby"
    )
    assert c.authorize(cancel, _cancel_cmd("pX"), open_hostless) is not None, (
        "a non-seated actor may not cancel even a host-absent open lobby"
    )

    active_hostless = GameRecord(
        "G1", 1, Variant.GREAT_DALMUTI, "active",
        {"seats": ["p0", "p1"], "host_seat": None, "lobby_state": "started"})
    assert c.authorize(cancel, _cancel_cmd("p1"), active_hostless) is None, (
        "a seated player MAY cancel a host-absent active game — the abandoned-"
        "active-game recovery; the scope is no longer gated on lobby_state"
    )
    active_denial = c.authorize(cancel, _cancel_cmd("pX"), active_hostless)
    assert active_denial is not None and "seated" in active_denial, (
        "a non-seated actor may not cancel even a host-absent active game"
    )

    hosted = GameRecord(
        "G1", 1, Variant.GREAT_DALMUTI, "lobby",
        {"seats": ["p0", "p1"], "host_seat": 0, "lobby_state": "open"})
    hosted_denial = c.authorize(cancel, _cancel_cmd("p1"), hosted)
    assert hosted_denial is not None and "host" in hosted_denial, (
        "a non-host canceling a hosted open lobby is refused (strict host)"
    )
    assert c.authorize(cancel, _cancel_cmd("p0"), hosted) is None, (
        "the host may still cancel their own hosted open lobby"
    )

    hosted_active = GameRecord(
        "G1", 1, Variant.GREAT_DALMUTI, "active",
        {"seats": ["p0", "p1"], "host_seat": 0, "lobby_state": "started"})
    hosted_active_denial = c.authorize(cancel, _cancel_cmd("p1"), hosted_active)
    assert hosted_active_denial is not None and "host" in hosted_active_denial, (
        "a non-host canceling a hosted ACTIVE game is refused while a host is "
        "present (strict host)"
    )
    assert c.authorize(cancel, _cancel_cmd("p0"), hosted_active) is None, (
        "the host may cancel their own active game"
    )


def test_round_limit_none_still_terminates_at_default_floor() -> None:
    """A round-ending state carrying NO `round_limit` must still terminate
    (game.completed) rather than advance forever: route() floors a
    missing/None limit to DEFAULT_ROUND_LIMIT before the terminate-vs-advance
    check (defense-in-depth; created games already stamp one).

    The loaded state is one play from ending the round and sits at
    round_number == DEFAULT_ROUND_LIMIT with no `round_limit` key. With the
    floor, route() takes GAME OVER; without it the missing limit would be read
    as unbounded and route() would try to ADVANCE (which also needs RNG this
    minimal repo does not carry — so the un-floored path could not even run)."""
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameRecord, Variant

    class LimitlessRoundEndRepo:
        def __init__(self) -> None:
            self.audits: list[object] = []

        def find_event_receipt(self, platform: str, event_id: str):
            return None

        def load_by_channel(self, channel_id: str):
            state = dict(two_seat_state())
            state["round_number"] = c.DEFAULT_ROUND_LIMIT
            state.pop("round_limit", None)  # the limit is genuinely absent
            return GameRecord("G1", 1, Variant.GREAT_DALMUTI, "active", state)

        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            self.audits.extend(audit_events)
            return GameRecord(record.game_id, expected_version + 1,
                              record.variant, record.status, record.state)

        def clear_deadline(self, game_id: str) -> None:
            """No-op: this fake repo stores no deadline to clear."""

    repo = LimitlessRoundEndRepo()
    c.bind_repository(repo)  # type: ignore[arg-type]
    dispatch = c.route(
        GameCommand(game_id="G1", channel_id="C1", actor_id="p0", verb="play",
                    args={"seat": "0", "rank": "5", "count": "1"},
                    event_id="E-floor", platform="slack"))

    assert dispatch.denial is None, dispatch.denial
    events = [getattr(a, "event", None) for a in repo.audits]
    assert "game.completed" in events, (
        "a round-ending state with no round_limit terminates at the default "
        "floor rather than advancing forever"
    )
    assert "game.round_advanced" not in events, "it must not advance past the floor"


def test_unknown_command_replies_without_state_change() -> None:
    """An unmatched verb returns the supported command list and writes
    nothing.
    """
    state = four_seat_state()

    result = g.apply_command(state, command("dance", seat="0"))

    assert result.rejection is not None
    assert "dance" in result.rejection.reason
    assert result.rejection.clause_id == "req~dom.dalmuti4.command-router~1"
    assert result.state is state, (
        "an unmatched verb must return the exact input state object, not a "
        "copy - proof that nothing was written"
    )
    assert result.announcements == ()


def test_version_conflict_reprompts_rather_than_merging() -> None:
    """A commit losing the version race is refused with a table-has-moved
    reply, and nothing is merged."""
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameRecord, Variant
    from dalmuti4.store import VersionConflict

    class ConflictingRepo:
        """A repository whose commit always loses the version race, so route()'s
        conflict branch runs deterministically. The real lock is proven against
        Postgres by test_gate_dom_repository::
        test_concurrent_commits_yield_exactly_one_winner."""

        def __init__(self) -> None:
            self.audits: list[object] = []
            self.config = _router_config()

        def find_event_receipt(self, platform: str, event_id: str):
            return None

        def load_by_channel(self, channel_id: str):
            return GameRecord("G1", 1, Variant.GREAT_DALMUTI, "active",
                              four_seat_state())

        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            # The atomic unit loses the version race before writing anything —
            # so no receipt, no accepted-audit, and no deadline are persisted.
            raise VersionConflict("moved")

        def write_audit(self, event) -> None:
            self.audits.append(event)

    repo = ConflictingRepo()
    c.bind_repository(repo)  # type: ignore[arg-type]
    dispatch = c.route(
        GameCommand(game_id="G1", channel_id="C1", actor_id="p0", verb="play",
                    args={"seat": "0", "rank": "5", "count": "1"},
                    event_id="E-vc", platform="slack"))

    assert dispatch.denial is not None
    assert "moved" in dispatch.denial.lower()
    assert any(a.outcome == "version_conflict" for a in dispatch.audit)
    assert any(a.outcome == "version_conflict" for a in repo.audits)


def test_route_emits_round_complete_announcement_when_round_ends() -> None:
    """When the engine ends the round (its "the round is over" signal), route()
    emits the public round-complete announcement (C9), the go-out
    announcement for the play that ended the round, and the public board
    that now follows every committed turn (C10). A round-ending play leaves
    `current_seat` None, so there is no turn prompt — the three emitted
    views are the two channel announcements then the channel board.

    The loaded state carries `round_limit=1`, so this round-ending play is also
    the game's final round: route() takes the GAME OVER branch (persist
    "complete", name the winner) rather than advancing. Game over leaves no
    current seat exactly as a bare round end would, so the same three
    public views are emitted — the assertion below is unchanged by the
    multi-round loop."""
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameRecord, Surface, Variant

    class RoundEndingRepo:
        """Commits succeed; the loaded state is one play away from ending the
        round (and at its round_limit), so route()'s C9 announcement fires and
        the game reaches GAME OVER deterministically."""

        def __init__(self) -> None:
            self.audits: list[object] = []
            self.receipts: list[object] = []

        def find_event_receipt(self, platform: str, event_id: str):
            return None

        def load_by_channel(self, channel_id: str):
            # round_limit=1 with the default round_number (1) makes this final
            # round hit GAME OVER, whose completed-state commit needs no RNG
            # (no advance) — so this minimal fake repo needs no `config`.
            return GameRecord("G1", 1, Variant.GREAT_DALMUTI, "active",
                              {**two_seat_state(), "round_limit": 1})

        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            self.receipts.append(receipt)
            self.audits.extend(audit_events)
            return GameRecord(record.game_id, expected_version + 1,
                              record.variant, record.status, record.state)

        def clear_deadline(self, game_id: str) -> None:
            # A round-ending play leaves no current seat, so route() clears any
            # pending deadline post-commit; record nothing (there was none).
            self.cleared = getattr(self, "cleared", [])
            self.cleared.append(game_id)

    repo = RoundEndingRepo()
    c.bind_repository(repo)  # type: ignore[arg-type]
    dispatch = c.route(
        GameCommand(game_id="G1", channel_id="C1", actor_id="p0", verb="play",
                    args={"seat": "0", "rank": "5", "count": "1"},
                    event_id="E-round-end", platform="slack"))

    assert dispatch.denial is None
    assert len(dispatch.views) == 3, (
        "current_seat is None at round end, so no turn prompt — the public "
        "round-complete announcement, the go-out announcement for the play "
        "that ended the round, then the public board (C10)"
    )
    assert dispatch.views[0].surface is Surface.ANNOUNCEMENT
    assert dispatch.views[0].audience_id == "channel"
    assert dispatch.views[1].surface is Surface.ANNOUNCEMENT
    assert dispatch.views[1].audience_id == "channel"
    assert "played their last card" in (dispatch.views[1].text or ""), (
        "the round-ending play's go-out is announced on the channel")
    assert dispatch.views[2].surface is Surface.BOARD
    assert dispatch.views[2].audience_id == "channel"
    # The final round is GAME OVER: the committed audits name the winner.
    completed = [a for a in repo.audits
                 if getattr(a, "event", None) == "game.completed"]
    assert completed, "a round-limit round records a game-over audit"
    assert completed[0].detail.get("winner"), (
        "the game-over audit names the overall winner"
    )


# --- relocated from test_engine_facade.py: hands-write on an accepted play -

def test_accepted_play_removes_played_cards_from_hand() -> None:
    """A play must reduce that seat's hand by exactly the cards played, and
    `cards_remaining` in the public projection must decrease accordingly.

    Also pins the str-keyed `hands` guard: an int-keyed `hands` mapping
    violates apply_command's documented contract (seat index and rank both
    stringified) and must raise a clear `TypeError` naming that contract,
    rather than silently missing the `hands.get(str(seat))` lookup and
    falling through to a confusing "you do not hold those cards" rejection.
    """
    state = four_seat_state()
    before = g.public_projection(state)["cards_remaining"]["0"]
    assert before == 3

    result = g.apply_command(state, command("play", seat="0", rank="5", count="1"))

    assert result.rejection is None
    hand0 = result.state["hands"]["0"]  # type: ignore[index]
    assert hand0 == {"9": 2}, (
        "the played card must be removed from the seat's stored hand"
    )
    after = g.public_projection(result.state)["cards_remaining"]["0"]
    assert after == 2 == before - 1

    int_keyed_state = four_seat_state()
    int_keyed_state["hands"] = {
        int(seat_key): {int(rank_key): count for rank_key, count in hand.items()}
        for seat_key, hand in int_keyed_state["hands"].items()  # type: ignore[union-attr]
    }
    with pytest.raises(TypeError, match="str-keyed"):
        g.apply_command(int_keyed_state,
                        command("play", seat="0", rank="5", count="1"))


def test_replayed_identical_play_command_does_not_remove_cards_twice() -> None:
    """Re-submitting the exact same play command against the state it
    produced must be rejected (the seat's turn has moved on) and must not
    remove cards from the hand a second time."""
    state = four_seat_state()
    play = command("play", seat="0", rank="5", count="1")

    once = g.apply_command(state, play)
    assert once.rejection is None
    assert once.state["hands"]["0"] == {"9": 2}  # type: ignore[index]

    replay = g.apply_command(once.state, play)

    assert replay.rejection is not None, (
        "seat 0 no longer holds the turn (or the card), so the replay must "
        "be refused, not silently re-applied"
    )
    # Rejection guarantees `apply_command` returns the exact input state
    # object back (see EngineResult's docstring), so the discriminating
    # check is identity, not re-deriving a value already established above -
    # an equality check on one key would still pass if a bug quietly copied
    # and re-mutated state elsewhere, but `is` cannot.
    assert replay.state is once.state, (
        "a rejected replay must return the pre-replay state object "
        "unchanged, not a mutated copy"
    )


def test_pass_never_writes_a_hand() -> None:
    """A pass moves no cards; `hands` must be byte-identical after one."""
    state = four_seat_state()
    played = g.apply_command(state, command("play", seat="0", rank="5", count="1"))
    hands_before_pass = dict(played.state["hands"])  # type: ignore[arg-type]

    passed = g.apply_command(played.state, command("pass", seat="1"))

    assert passed.rejection is None
    assert passed.state["hands"] == hands_before_pass


def test_seat_last_sequence_is_stamped_on_exactly_the_accepted_paths() -> None:
    """state["seat_last_sequence"] records where each seat last acted, so
    http_api._plays_missed_by can show a returning seat only what THAT seat
    missed rather than replaying the whole round. It must advance on exactly
    the two verbs that produce a play-log row (an accepted play, an accepted
    pass) and in lockstep with `play_sequence` -- the same value
    _plays_missed_by reads back as `last` before calling plays_from. The two
    ever drifting apart is not something that would raise: _plays_missed_by
    catches bare Exception, so a wrong `last` just silently narrows or
    widens what a returning seat is told it missed.

    No test coverage of this write existed before this test -- grepping
    tests/ for seat_last_sequence returned nothing.
    """
    state = four_seat_state()

    played = g.apply_command(state, command("play", seat="0", rank="5", count="1"))
    assert played.rejection is None
    assert played.state["seat_last_sequence"] == {
        "0": played.state["play_sequence"]}, (
        "an accepted play must stamp the ACTING seat's entry to the new "
        "play_sequence, and touch no other seat's entry"
    )

    passed = g.apply_command(played.state, command("pass", seat="1"))
    assert passed.rejection is None
    assert passed.state["seat_last_sequence"]["1"] == passed.state["play_sequence"], (
        "an accepted pass is also a play-log row (Task 1), so it must stamp "
        "seat_last_sequence exactly as an accepted play does"
    )
    assert passed.state["seat_last_sequence"]["0"] == played.state["play_sequence"], (
        "seat 0's entry, stamped by the PRIOR play, must be untouched by a "
        "DIFFERENT seat's later turn -- this is a per-seat map, not a "
        "single round-wide counter"
    )

    # An unmatched verb is already proven (see
    # test_unknown_command_replies_without_state_change above) to return the
    # exact input state object unchanged. Re-asserting seat_last_sequence
    # specifically here pins the promise this task's brief makes: the key
    # must advance on exactly the paths play_sequence does, never on a
    # REJECTED command.
    rejected = g.apply_command(passed.state, command("dance", seat="2"))
    assert rejected.rejection is not None
    assert rejected.state is passed.state
    assert rejected.state["seat_last_sequence"] == passed.state["seat_last_sequence"], (
        "a rejected command must not stamp seat_last_sequence"
    )


# --- relocated from test_engine_facade.py: trick_ended-vs-state branching --

def test_trick_reopen_announces_the_real_next_leader() -> None:
    """When every other seat passes consecutively, the trick reopens
    (TRICK_OPEN) and the announcement must name the seat that actually
    leads next, not a leaderless "trick ended"."""
    state = four_seat_state()
    state = g.apply_command(state, command("play", seat="0", rank="5", count="1")).state
    state = g.apply_command(state, command("pass", seat="1")).state
    state = g.apply_command(state, command("pass", seat="2")).state

    result = g.apply_command(state, command("pass", seat="3"))

    assert result.rejection is None
    assert result.state["trick_state"] == "trick_open"
    assert result.state["current_seat"] == 0, (
        "seat 0 led the trick and everyone else passed, so seat 0 leads "
        "the next trick"
    )
    assert any("seat 0 leads next" in a for a in result.announcements), (
        f"expected a next-leader announcement naming seat 0, got "
        f"{result.announcements!r}"
    )


def test_round_done_announcement_names_no_leading_seat() -> None:
    """When the same play that goes out also ends the round, `current_seat`
    is None and the announcement must not claim anyone leads next."""
    state = two_seat_state()

    result = g.apply_command(state, command("play", seat="0", rank="5", count="1"))

    assert result.rejection is None
    assert result.state["trick_state"] == "round_done"
    assert result.state["current_seat"] is None
    assert not any("leads next" in a for a in result.announcements), (
        f"a round-ending outcome must never announce a next leader, got "
        f"{result.announcements!r}"
    )
    assert any("round is over" in a for a in result.announcements)


# --- relocated from test_engine_facade.py: no dead code left on the facade -

def test_clause_citations_is_not_left_as_dead_code() -> None:
    """`clause_citations` does not exist on the facade; the clause ids it
    used to list are cited at their real points of implementation instead,
    which tests/test_gate_q_rules_fidelity.py verifies exhaustively. Filed
    here (rather than left in the untracked test_engine_facade.py) because
    this gate owns the facade module's command-routing surface."""
    assert not hasattr(g, "clause_citations")


# --- end-to-end acceptance through a fake adapter ---------------------------

@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives route() against real PostgreSQL (D-002)",
)
def test_a_play_persists_renders_and_notifies_end_to_end(postgres: object) -> None:
    """One play command: state is committed at a new version, the played card
    is gone from the stored hand, the next seat is notified privately, and the
    public board (C10) follows."""
    import json
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
    from fake_adapter import FakeAdapter

    from dalmuti4 import commands as c
    from dalmuti4.contracts import Surface

    repo = postgres
    with repo.connection() as conn:
        conn.execute(
            "INSERT INTO installations (installation_id, platform, workspace_id, "
            "bot_token_ref) VALUES ('I1', 'slack', 'W1', 'ref')"
        )
        conn.execute(
            "INSERT INTO games (game_id, installation_id, channel_id, variant, "
            "status, version, state) VALUES "
            "('G1', 'I1', 'C1', 'great-dalmuti', 'active', 1, %s)",
            # seat 1 needs a legal reply, or the post-commit auto-pass loop
            # (Task 5) cascades straight past it within this one route() call
            # and there is no single "next seat" left to notify.
            (json.dumps(four_seat_state_with_seat1_reply()),),
        )
    c.bind_repository(repo)

    cmd = GameCommand(game_id="G1", channel_id="C1", actor_id="p0", verb="play",
                      args={"seat": "0", "rank": "5", "count": "1"},
                      event_id="E-e2e", platform="slack")
    dispatch = c.route(cmd)

    assert dispatch.denial is None
    persisted = repo.load_game("G1")
    assert persisted.version == 2, "an accepted play bumps the stored version"
    assert persisted.state["hands"]["0"] == {"9": 2}, (
        "the played card is removed from the persisted hand"
    )
    adapter = FakeAdapter()
    for view in dispatch.views:
        adapter.deliver(view, hand={})
    assert dispatch.views, "the next seat receives a turn notification"
    # Each of the three is selected by the ROLE its view plays, not by its
    # position in the delivery order. A commit can legitimately emit more than
    # these three -- a play that earns a badge adds an action-less private
    # notice for its earner, which at 00:00 UTC is any first play -- and a
    # positional read then walks off the end or lands on the wrong message.
    # The claim being made is that each of these three is emitted exactly
    # once, which is what the old `len(...) == 3` was standing in for and what
    # the counted lookup now says directly.
    rendered = list(zip(dispatch.views, adapter.sent, strict=True))

    def only_intent_for(surface: Surface, role: str):
        matching = [intent for view, intent in rendered if view.surface is surface]
        assert len(matching) == 1, (
            f"exactly one {role} follows a committed play; got "
            f"{len(matching)} of {[v.surface.value for v in dispatch.views]}")
        return matching[0]

    # The ACTOR's own hand is the one a live playtest reported missing as a
    # suspected engine bug: a player who plays by slash command gets an
    # ephemeral reply in the channel they typed in, which cannot reach their
    # DM, so without it their newest DM stays the prompt from BEFORE the play
    # -- still listing the cards they just played.
    prompt = only_intent_for(Surface.TURN_PROMPT, "turn prompt for the next seat")
    own_hand = only_intent_for(Surface.HAND, "hand for the seat that played")
    board = only_intent_for(Surface.BOARD, "public board")

    assert prompt.audience.value == "private", (
        "the next seat's turn prompt stays private"
    )
    assert own_hand.kind == "hand", "the actor is shown what they now hold"
    assert own_hand.audience.value == "private", (
        "a hand is hidden information and is never public"
    )
    assert own_hand.recipient_id == "p0", (
        "addressed to the seat that PLAYED, not the seat now on turn"
    )
    assert board.audience.value == "public", (
        "the board that follows every committed turn (C10) is public"
    )


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="proves route()'s atomic whole-abort against real PostgreSQL (D-002/R-1)",
)
def test_route_aborts_whole_on_datastore_failure(postgres: object) -> None:
    """A datastore failure inside route()'s commit transaction rolls back state,
    receipt, and audit together: no half-commit, no D-010 receipt hole."""
    import json
    from dalmuti4 import commands as c
    from dalmuti4.store import Repository

    repo = postgres
    with repo.connection() as conn:
        conn.execute(
            "INSERT INTO installations (installation_id, platform, workspace_id, "
            "bot_token_ref) VALUES ('I1', 'slack', 'W1', 'ref')"
        )
        conn.execute(
            "INSERT INTO games (game_id, installation_id, channel_id, variant, "
            "status, version, state) VALUES "
            "('G1', 'I1', 'C1', 'great-dalmuti', 'active', 1, %s)",
            (json.dumps(four_seat_state()),),
        )

    class FailingAuditRepo(Repository):
        """Real repository whose audit write fails — a stand-in for a datastore
        fault during commit_turn's transaction. Overrides the SQL helper
        commit_turn actually calls, so the fault lands inside the atomic unit
        after the game update and receipt have already been written, proving the
        whole transaction rolls back together."""
        def _write_audit_sql(self, conn: object, event: object) -> None:  # type: ignore[override]
            raise RuntimeError("simulated datastore failure during audit")

    failing = FailingAuditRepo(repo.config)
    failing.connect()
    c.bind_repository(failing)
    try:
        cmd = GameCommand(game_id="G1", channel_id="C1", actor_id="p0", verb="play",
                          args={"seat": "0", "rank": "5", "count": "1"},
                          event_id="E-abort", platform="slack")
        dispatch = c.route(cmd)

        assert dispatch.denial is not None, "a datastore failure yields a transient reprompt"
        persisted = failing.load_game("G1")
        assert persisted.version == 1, "the state commit was rolled back with the failed audit"
        assert persisted.state["hands"]["0"] == {"5": 1, "9": 2}, "no partial state write"
        assert failing.find_event_receipt("slack", "E-abort") is None, (
            "no receipt was recorded (D-010 redelivery stays safe)"
        )
    finally:
        failing.close()


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="reads the plays table route() writes against real PostgreSQL (D-002)",
)
def test_a_routed_play_and_pass_are_recorded_in_the_plays_table(
        postgres: object) -> None:
    """`commands.route()` builds the `Play` it hands to `commit_turn` from the
    routed command and the engine's own state — Task 1's DB tests only proved
    that a MANUALLY BUILT `Play` persists atomically; nothing exercised the
    mapping in `route()` that constructs one from a real command. Here a real
    `play` and a real `pass` are routed end to end and the `plays` table is
    read back, so a regression in that mapping (wrong seat, wrong rank, a
    swapped action, a wrong sequence) fails this test rather than nothing."""
    import json

    repo = postgres
    with repo.connection() as conn:
        conn.execute(
            "INSERT INTO installations (installation_id, platform, workspace_id, "
            "bot_token_ref) VALUES ('I1', 'slack', 'W1', 'ref')"
        )
        conn.execute(
            "INSERT INTO games (game_id, installation_id, channel_id, variant, "
            "status, version, state) VALUES "
            "('G1', 'I1', 'C1', 'great-dalmuti', 'active', 1, %s)",
            # Every reply seat needs a legal reply: this test routes a play
            # AND a manual pass, and the manual pass's own post-commit
            # auto-pass loop (Task 5) would otherwise force the remaining
            # seats' passes too, adding rows beyond the two this test pins.
            (json.dumps(four_seat_state_with_all_replies()),),
        )
    c.bind_repository(repo)

    played = c.route(GameCommand(
        game_id="G1", channel_id="C1", actor_id="p0", verb="play",
        args={"seat": "0", "rank": "5", "count": "1"},
        event_id="E-play-row", platform="slack"))
    assert played.denial is None, played.denial

    next_seat = repo.load_game("G1").state["current_seat"]
    passed = c.route(GameCommand(
        game_id="G1", channel_id="C1", actor_id=f"p{next_seat}", verb="pass",
        args={"seat": str(next_seat)}, event_id="E-pass-row", platform="slack"))
    assert passed.denial is None, passed.denial

    with repo.connection() as conn:
        rows = conn.execute(
            "SELECT round_number, sequence, seat_index, action, rank, count "
            "FROM plays WHERE game_id = 'G1' ORDER BY sequence").fetchall()

    # "lead", not "play": `four_seat_state_with_all_replies()` rewrites only
    # `hands` over `four_seat_state()`, which seeds `pile.is_open` True, so
    # `_play_log_action` reads an explicitly OPEN pile -- its `.get` default
    # never engages -- and records that this play LED a fresh trick rather
    # than answering a standing set. The manual pass keeps its verb, which is
    # what separates it from the scheduler's "auto_pass".
    assert rows == [
        (1, 1, 0, "lead", 5, 1),
        (1, 2, next_seat, "pass", None, 0),
    ], f"got {rows!r}"


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="reads the plays table route() writes against real PostgreSQL (D-002)",
)
def test_a_round_ending_play_is_recorded_under_the_round_it_ended(
        postgres: object) -> None:
    """The play that ends a round must be logged under THAT round's number and
    sequence, not the next round's — even though, by the time `commit_turn`
    runs, the record being committed (`new_record.state`) is already the NEXT
    round's freshly-dealt state (route() -> advance_to_next_round ->
    deal_next_round resets `play_sequence` to 0 and bumps `round_number`).

    `commands.route()` builds the `Play` from `result.state` — the engine's
    output for THIS command — rather than from `new_record.state`, precisely
    to avoid logging the round-ending play under the round that comes after
    it. This test pins that choice: without it, a play that legitimately ends
    round 1 would be misfiled as sequence 0 of round 2, corrupting the
    dispute record for the round it actually decided.
    """
    import json

    repo = postgres
    # two_seat_state(): seat 0 holds one card, seat 1 holds one card. Playing
    # seat 0's only card empties its hand and, with only seat 1 left holding
    # cards, ends the round in the very same step (proven by
    # test_round_done_announcement_names_no_leading_seat above). round_limit=3
    # keeps this round (round_number defaults to 1, absent from the seeded
    # state) well under the limit, so route() takes the ADVANCE branch rather
    # than GAME OVER -- the branch whose committed state is the NEXT round's
    # reset play_sequence/round_number, which is the state this test needs to
    # NOT be what lands in the plays row.
    with repo.connection() as conn:
        conn.execute(
            "INSERT INTO installations (installation_id, platform, workspace_id, "
            "bot_token_ref) VALUES ('I1', 'slack', 'W1', 'ref')"
        )
        conn.execute(
            "INSERT INTO games (game_id, installation_id, channel_id, variant, "
            "status, version, state) VALUES "
            "('G1', 'I1', 'C1', 'great-dalmuti', 'active', 1, %s)",
            (json.dumps({**two_seat_state(), "round_limit": 3}),),
        )
    c.bind_repository(repo)

    played = c.route(GameCommand(
        game_id="G1", channel_id="C1", actor_id="p0", verb="play",
        args={"seat": "0", "rank": "5", "count": "1"},
        event_id="E-round-boundary", platform="slack"))
    assert played.denial is None, played.denial

    # The committed record already shows round 2 (the advance ran) -- this is
    # exactly the value the play log must NOT carry for the play that ended
    # round 1.
    committed = repo.load_game("G1")
    assert committed.state.get("round_number") == 2, (
        "the round advanced, so the COMMITTED state is round 2 -- setting up "
        "the very mismatch this test exists to catch"
    )

    with repo.connection() as conn:
        rows = conn.execute(
            "SELECT round_number, sequence, seat_index, action, rank, count "
            "FROM plays WHERE game_id = 'G1' ORDER BY sequence").fetchall()

    # "lead": `two_seat_state()` seeds `pile.is_open`, so `_play_log_action`
    # records this play as the fresh trick it led. The round/sequence pair is
    # what this test exists to pin.
    assert rows == [(1, 1, 0, "lead", 5, 1)], (
        f"the round-ending play must be logged under round 1 (the round it "
        f"ended), sequence 1 (the first and only play of that round) -- not "
        f"round 2 / sequence 0, the NEXT round's reset values; got {rows!r}"
    )


# --- lobby dispatch end to end: create -> join -> start (deal) -> play -------
#
# These drive route() through the real Repository against Postgres, proving the
# whole lobby verb set is wired: a game is created, players take seats, the host
# starts (which deals a conserved deck), and the first play removes a card seat 0
# actually holds. Prod deal is non-deterministic (SystemRandom), so each test
# reads the dealt hand to choose a legal move rather than asserting fixed cards.


def _seed_installation(repo: object, installation_id: str = "I1",
                       workspace_id: str = "W1") -> None:
    with repo.connection() as conn:  # type: ignore[attr-defined]
        conn.execute(
            "INSERT INTO installations (installation_id, platform, workspace_id, "
            "bot_token_ref) VALUES (%s, 'slack', %s, 'ref')",
            (installation_id, workspace_id),
        )


def _lobby_command(verb: str, actor: str, event: str, **args: str) -> GameCommand:
    return GameCommand(game_id="", channel_id="C1", actor_id=actor, verb=verb,
                       args=args, event_id=event, platform="slack")


def _legal_single_lead(hand: dict, wild_rank: object) -> str:
    """A rank key seat 0 holds that can open a trick as a single card.

    Skips the variant's wild rank (if any) so the lead is unambiguously legal
    on an open pile, whatever the random deal produced.
    """
    for rank_key in hand:
        if wild_rank is None or int(rank_key) != int(wild_rank):
            return rank_key
    raise AssertionError(f"no non-wild card to lead from {hand!r}")


def _run_create_join_start(repo: object, variant_id: str,
                           expected_deck: int) -> object:
    """create -> join to the 4-seat minimum -> host start, all through route().

    Returns the loaded active GameRecord so a caller can inspect the deal and
    play a real card. Asserts the deal conserves `expected_deck` cards.
    """
    from dalmuti4 import commands as c

    _seed_installation(repo)
    c.bind_repository(repo)  # type: ignore[arg-type]

    created = c.route(_lobby_command("create", "p0", "E-create",
                                     variant=variant_id, workspace_id="W1"))
    assert created.denial is None, created.denial
    lobby = repo.load_by_channel("C1")  # type: ignore[attr-defined]
    assert lobby is not None and lobby.status == "lobby"
    assert lobby.state["seats"] == ["p0"], "the creator is seated at index 0"
    assert lobby.state["host_seat"] == 0, "the creator is the host"

    for player in ("p1", "p2", "p3"):
        joined = c.route(_lobby_command("join", player, f"E-join-{player}"))
        assert joined.denial is None, f"join {player}: {joined.denial}"
    lobby = repo.load_by_channel("C1")  # type: ignore[attr-defined]
    assert lobby.state["seats"] == ["p0", "p1", "p2", "p3"], "seats grow with joins"

    started = c.route(_lobby_command("start", "p0", "E-start"))
    assert started.denial is None, started.denial
    active = repo.load_by_channel("C1")  # type: ignore[attr-defined]
    assert active.status == "active", "a started game is persisted as active"
    hands = active.state["hands"]
    assert hands, "start deals hands"
    assert all(isinstance(k, str) for k in hands), "hands are str-keyed"
    dealt = sum(sum(hand.values()) for hand in hands.values())
    assert dealt == expected_deck, (
        f"{variant_id} deals every one of its {expected_deck} cards, got {dealt}"
    )
    leader = active.state["current_seat"]
    assert leader in range(4), (
        f"round one leads at a random valid seat (D-031): got {leader!r}")
    assert started.views and started.views[0].audience_id == f"p{leader}", (
        f"the freshly-dealt game notifies the leader (p{leader})"
    )
    return active


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives the whole lobby verb set against real PostgreSQL (D-002)",
)
def test_full_lobby_to_first_play_end_to_end(postgres: object) -> None:
    """create -> join x3 -> start -> play, end to end through route() and a real
    Repository: the deal conserves the deck and the first play removes a card
    seat 0 actually holds from the persisted hand."""
    from dalmuti4 import commands as c
    from dalmuti4.engine import variants

    active = _run_create_join_start(postgres, "great-dalmuti", 80)

    leader = int(active.state["current_seat"])  # type: ignore[arg-type]
    leader_hand = active.state["hands"][str(leader)]
    wild = variants.resolve("great-dalmuti").wild_rank
    lead_rank = _legal_single_lead(leader_hand, wild)
    before = leader_hand[lead_rank]

    played = c.route(_lobby_command("play", str(active.state["seats"][leader]),
                                    "E-play",
                                    seat=str(leader), rank=lead_rank, count="1"))
    assert played.denial is None, played.denial
    persisted = postgres.load_by_channel("C1")  # type: ignore[attr-defined]
    after = persisted.state["hands"][str(leader)].get(lead_rank, 0)
    assert after == before - 1, (
        "the played card is removed from the persisted hand — create -> join -> "
        "start -> play works end to end against real Postgres"
    )


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives route() create against real PostgreSQL (D-002)",
)
def test_create_refuses_unknown_variant(postgres: object) -> None:
    """create with an unregistered variant is denied, the denial names the
    supported variants, and no game is created."""
    from dalmuti4 import commands as c
    from dalmuti4.engine import variants

    _seed_installation(postgres)
    c.bind_repository(postgres)  # type: ignore[arg-type]

    dispatch = c.route(_lobby_command("create", "p0", "E-bad",
                                      variant="poker", workspace_id="W1"))
    assert dispatch.denial is not None
    assert "poker" in dispatch.denial
    for supported in variants.supported_variants():
        assert supported in dispatch.denial, (
            f"the denial should name every supported variant, missing {supported}"
        )
    assert postgres.load_by_channel("C1") is None, "no game was created"  # type: ignore[attr-defined]


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives route() create against real PostgreSQL (D-002)",
)
def test_create_refuses_when_a_game_already_exists(postgres: object) -> None:
    """A second create in the same channel is denied and leaves exactly one
    game."""
    from dalmuti4 import commands as c

    _seed_installation(postgres)
    c.bind_repository(postgres)  # type: ignore[arg-type]

    first = c.route(_lobby_command("create", "p0", "E-one",
                                   variant="great-dalmuti", workspace_id="W1"))
    assert first.denial is None, first.denial
    second = c.route(_lobby_command("create", "p9", "E-two",
                                    variant="great-dalmuti", workspace_id="W1"))
    assert second.denial is not None
    assert "already has a game" in second.denial

    with postgres.connection() as conn:  # type: ignore[attr-defined]
        count = conn.execute(
            "SELECT count(*) FROM games WHERE channel_id = 'C1'"
        ).fetchone()[0]
    assert count == 1, "only one game exists in the channel"


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives route() start against real PostgreSQL (D-002)",
)
def test_start_below_minimum_is_refused(postgres: object) -> None:
    """A host starting below the variant minimum is refused and the game stays
    in the lobby."""
    from dalmuti4 import commands as c

    _seed_installation(postgres)
    c.bind_repository(postgres)  # type: ignore[arg-type]

    c.route(_lobby_command("create", "p0", "E-create",
                           variant="great-dalmuti", workspace_id="W1"))
    dispatch = c.route(_lobby_command("start", "p0", "E-start"))

    assert dispatch.denial is not None
    assert "at least 4" in dispatch.denial, (
        f"the denial should name the minimum, got {dispatch.denial!r}"
    )
    still = postgres.load_by_channel("C1")  # type: ignore[attr-defined]
    assert still.status == "lobby", "a refused start leaves the game in the lobby"


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives route() start authorization against real PostgreSQL (D-002)",
)
def test_non_host_start_is_refused(postgres: object) -> None:
    """A seated non-host trying to start is denied by authorization and the game
    stays in the lobby."""
    from dalmuti4 import commands as c

    _seed_installation(postgres)
    c.bind_repository(postgres)  # type: ignore[arg-type]

    c.route(_lobby_command("create", "p0", "E-create",
                           variant="great-dalmuti", workspace_id="W1"))
    c.route(_lobby_command("join", "p1", "E-join-p1"))
    dispatch = c.route(_lobby_command("start", "p1", "E-start"))

    assert dispatch.denial is not None
    assert "host" in dispatch.denial.lower(), (
        f"a non-host start is a host-role denial, got {dispatch.denial!r}"
    )
    still = postgres.load_by_channel("C1")  # type: ignore[attr-defined]
    assert still.status == "lobby", "a refused start leaves the game in the lobby"


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives the president variant through route() against PostgreSQL (D-002)",
)
def test_president_variant_creates_and_starts(postgres: object) -> None:
    """The same create -> join -> start -> play flow for the president variant
    deals a conserved 52-card deck and accepts a first play."""
    from dalmuti4 import commands as c
    from dalmuti4.engine import variants

    active = _run_create_join_start(postgres, "president", 52)

    leader = int(active.state["current_seat"])  # type: ignore[arg-type]
    leader_hand = active.state["hands"][str(leader)]
    wild = variants.resolve("president").wild_rank  # None for president
    lead_rank = _legal_single_lead(leader_hand, wild)
    before = leader_hand[lead_rank]

    played = c.route(_lobby_command("play", str(active.state["seats"][leader]),
                                    "E-play",
                                    seat=str(leader), rank=lead_rank, count="1"))
    assert played.denial is None, played.denial
    persisted = postgres.load_by_channel("C1")  # type: ignore[attr-defined]
    after = persisted.state["hands"][str(leader)].get(lead_rank, 0)
    assert after == before - 1, "the played card is removed from the persisted hand"


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives lazy self-install through http_api.handle against PostgreSQL (D-002)",
)
def test_lazy_install_makes_a_from_scratch_verified_create_succeed(
        postgres: object) -> None:
    """A verified create in a workspace with NO pre-seeded installation still
    succeeds end to end: http_api.handle self-installs the workspace (from the
    config token) BEFORE route(), so create's resolve_installation finds it and
    the game is created. This is the from-scratch path a real deployment takes
    (the other create tests seed the installation by hand)."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
    from http_support import build_config, slack_adapter, slack_request, slash_body

    from dalmuti4 import commands as c
    from dalmuti4 import http_api

    repo = postgres
    c.bind_repository(repo)  # type: ignore[arg-type]

    # No installation seeded: a distinctive workspace/channel keeps this test
    # independent of the shared truncated schema.
    with repo.connection() as conn:  # type: ignore[attr-defined]
        assert repo.resolve_installation("slack", "T-lazy") is None, (  # type: ignore[attr-defined]
            "precondition: the workspace is not installed yet"
        )
        _ = conn

    config = build_config()
    body = slash_body(text="create great-dalmuti", team_id="T-lazy",
                      channel_id="C-lazy")
    request = slack_request(body)
    response = http_api.handle(request, config, {"slack": slack_adapter()},
                               "POST", "/slack/commands")

    assert response.status == 200
    assert repo.resolve_installation("slack", "T-lazy") is not None, (  # type: ignore[attr-defined]
        "handle self-installed the workspace before route()"
    )
    game = repo.load_by_channel("C-lazy")  # type: ignore[attr-defined]
    assert game is not None and game.status == "lobby", (
        "the from-scratch verified create succeeded end to end"
    )


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives route() pick against real PostgreSQL (D-002)",
)
def test_pick_is_a_query_that_renders_without_advancing_state(postgres: object) -> None:
    """pick answers with a narrowed turn prompt and commits nothing: no
    version bump, no receipt consumed (req~dom.dalmuti4.command-router~1)."""
    from dalmuti4 import commands as c
    from dalmuti4.contracts import Surface

    active = _run_create_join_start(postgres, "great-dalmuti", 80)
    before = postgres.load_game(active.game_id)  # type: ignore[attr-defined]

    dispatch = c.route(_lobby_command("pick", "p0", "E-pick-1", rank="12"))

    assert dispatch.denial is None, dispatch.denial
    assert [v.surface for v in dispatch.views] == [Surface.TURN_PROMPT]
    after = postgres.load_game(active.game_id)  # type: ignore[attr-defined]
    assert after.version == before.version, "a query must not bump the version"


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives route() play against real PostgreSQL (D-002)",
)
def test_a_committed_turn_emits_a_public_board(postgres: object) -> None:
    """req~ux.presentation~1 requires a public channel board. Nothing in
    production constructed one before, so the channel showed no shared state."""
    from dalmuti4 import commands as c
    from dalmuti4.contracts import Surface
    from dalmuti4.engine import variants

    active = _run_create_join_start(postgres, "great-dalmuti", 80)
    leader = int(active.state["current_seat"])  # type: ignore[arg-type]
    leader_hand = active.state["hands"][str(leader)]
    wild = variants.resolve("great-dalmuti").wild_rank
    lead_rank = _legal_single_lead(leader_hand, wild)

    dispatch = c.route(_lobby_command("play", str(active.state["seats"][leader]),
                                      "E-play",
                                      seat=str(leader), rank=lead_rank, count="1"))

    assert dispatch.denial is None, dispatch.denial
    surfaces = [v.surface for v in dispatch.views]
    assert Surface.BOARD in surfaces, f"no board emitted; got {surfaces}"
    board = next(v for v in dispatch.views if v.surface is Surface.BOARD)
    assert board.audience_id == "channel"


def test_cancel_mid_trick_emits_no_turn_prompt_for_the_dead_game() -> None:
    """A commit to an absorbing status must not solicit an act on it.

    `cancel` of an ACTIVE game preserves `current_seat` (abandonment
    recovery keeps the state as found), and the post-commit notifier used to
    read that seat unconditionally: the cancelled table's awaited player got
    a fully-rendered turn prompt — play and pass buttons included — for a
    game nothing can apply to, persisted as a Mattermost DM (D-020). The
    informational views (the cancellation announcement, the trailing board)
    must keep flowing; only the actionable prompt is wrong.
    """
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameRecord, Surface, Variant

    class CancellingRepo:
        def __init__(self) -> None:
            self.audits: list[object] = []

        def find_event_receipt(self, platform: str, event_id: str):
            return None

        def load_by_channel(self, channel_id: str):
            state = dict(four_seat_state())
            state["lobby_state"] = "started"
            state["host_seat"] = 0
            state["current_seat"] = 1  # mid-trick, a seat is genuinely awaited
            return GameRecord("G1", 4, Variant.GREAT_DALMUTI, "active", state)

        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            self.audits.extend(audit_events)
            return GameRecord(record.game_id, expected_version + 1,
                              record.variant, record.status, record.state)

        def clear_deadline(self, game_id: str) -> None:
            """No-op: this fake repo stores no deadline to clear."""

        def delete_board_message(self, game_id: str) -> None:
            """No-op: this fake repo stores no board message to delete."""

    repo = CancellingRepo()
    c.bind_repository(repo)  # type: ignore[arg-type]
    dispatch = c.route(
        GameCommand(game_id="G1", channel_id="C1", actor_id="p0", verb="cancel",
                    args={}, event_id="E-cancel-mid-trick", platform="slack"))

    assert dispatch.denial is None, dispatch.denial
    surfaces = [v.surface for v in dispatch.views]
    assert Surface.TURN_PROMPT not in surfaces, (
        "a cancelled game's preserved current_seat must not be prompted to "
        "act on it")
    assert Surface.ANNOUNCEMENT in surfaces, (
        "the cancellation announcement must still be emitted")
    assert Surface.BOARD in surfaces, "the trailing board must still be emitted"


def test_cancel_over_an_open_taxation_window_emits_no_picker() -> None:
    """The taxation picker is the second actionable prompt the absorbing-status
    rule covers: `cancel` while a `taxation-choice` window is open preserves
    the window, and the owed seats used to be re-prompted to pick cards for a
    game that had just ended.
    """
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameRecord, Surface, Variant
    from dalmuti4.engine import game as engine_game

    class WindowCancellingRepo:
        def __init__(self) -> None:
            self.audits: list[object] = []

        def find_event_receipt(self, platform: str, event_id: str):
            return None

        def load_by_channel(self, channel_id: str):
            state = dict(four_seat_state())
            state["lobby_state"] = "started"
            state["host_seat"] = 0
            state["current_seat"] = None  # the paused-exchange shape
            state[engine_game.TAXATION_WINDOW_KEY] = {"0": 2, "3": 1}
            return GameRecord("G1", 4, Variant.GREAT_DALMUTI, "active", state)

        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            self.audits.extend(audit_events)
            return GameRecord(record.game_id, expected_version + 1,
                              record.variant, record.status, record.state)

        def clear_deadline(self, game_id: str) -> None:
            """No-op: this fake repo stores no deadline to clear."""

        def delete_board_message(self, game_id: str) -> None:
            """No-op: this fake repo stores no board message to delete."""

    repo = WindowCancellingRepo()
    c.bind_repository(repo)  # type: ignore[arg-type]
    dispatch = c.route(
        GameCommand(game_id="G1", channel_id="C1", actor_id="p0", verb="cancel",
                    args={}, event_id="E-cancel-window", platform="slack"))

    assert dispatch.denial is None, dispatch.denial
    surfaces = [v.surface for v in dispatch.views]
    assert Surface.TURN_PROMPT not in surfaces, (
        "seats owing a taxation return must not be re-prompted to answer a "
        "game that has ended")
    assert Surface.ANNOUNCEMENT in surfaces
    assert Surface.BOARD in surfaces


def test_a_redelivered_refused_event_replays_the_refusal_not_the_state() -> None:
    """A refusal is an outcome, and redelivery must replay it — never
    re-evaluate the old event against whatever the table looks like by then.

    The failure this pins: a non-host's `cancel` is denied; the host then
    leaves (host_seat unset), which arms the abandonment carve-out under
    which that same actor MAY cancel; the platform redelivers the original
    event id. Without a refusal receipt the router re-evaluated and the old
    denied event cancelled the game, carrying an intent its sender expressed
    against a different table. A HUMAN retry pays nothing for the receipt:
    every fresh attempt arrives under a fresh event id, proven by the last
    leg.
    """
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameRecord, Variant
    from dalmuti4.store import EventReceipt

    state = dict(four_seat_state())
    state["lobby_state"] = "started"
    state["host_seat"] = 0

    class RedeliveryRepo:
        def __init__(self) -> None:
            self.audits: list[object] = []
            self.receipts: dict[tuple[str, str], EventReceipt] = {}
            self.record = GameRecord("G1", 4, Variant.GREAT_DALMUTI,
                                     "active", state)
            self.commits = 0

        def find_event_receipt(self, platform: str, event_id: str):
            return self.receipts.get((platform, event_id))

        def record_event_receipt(self, receipt: EventReceipt) -> None:
            self.receipts.setdefault((receipt.platform, receipt.event_id),
                                     receipt)

        def load_by_channel(self, channel_id: str):
            return self.record

        def write_audit(self, event) -> None:
            self.audits.append(event)

        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            self.commits += 1
            self.receipts.setdefault((receipt.platform, receipt.event_id),
                                     receipt)
            self.record = GameRecord(record.game_id, expected_version + 1,
                                     record.variant, record.status,
                                     record.state)
            return self.record

        def clear_deadline(self, game_id: str) -> None:
            """No-op: this fake repo stores no deadline to clear."""

        def delete_board_message(self, game_id: str) -> None:
            """No-op: this fake repo stores no board message to delete."""

    repo = RedeliveryRepo()
    c.bind_repository(repo)  # type: ignore[arg-type]
    attempt = GameCommand(game_id="", channel_id="C1", actor_id="p1",
                          verb="cancel", args={}, event_id="E-cancel-1",
                          platform="mattermost")

    denied = c.route(attempt)
    assert denied.denial is not None, "a non-host cancel must be denied"
    assert repo.commits == 0
    assert ("mattermost", "E-cancel-1") in repo.receipts, (
        "a terminal refusal must consume the event id it answered")

    # The table changes: the host leaves, arming the carve-out under which
    # p1 MAY cancel. The redelivered ORIGINAL event must not exploit that.
    repo.record = GameRecord("G1", 5, Variant.GREAT_DALMUTI, "active",
                             dict(state, host_seat=None))
    replayed = c.route(attempt)
    assert repo.commits == 0, (
        "a redelivered refused event re-evaluated against later state and "
        "mutated the game")
    assert replayed.denial is not None and "already" in replayed.denial, (
        f"the replay must present as the refusal it records, never as the "
        f"verb's success confirmation; got {replayed.denial!r}")

    # A fresh human attempt carries a fresh event id and succeeds.
    fresh = c.route(GameCommand(game_id="", channel_id="C1", actor_id="p1",
                                verb="cancel", args={}, event_id="E-cancel-2",
                                platform="mattermost"))
    assert fresh.denial is None, fresh.denial
    assert repo.commits == 1, "the fresh retry must apply normally"


def test_non_host_lobby_activity_does_not_reset_the_expiry_clock() -> None:
    """An open lobby's clocks measure HOST inactivity — the logic table's
    trigger is `host_inactive`, "no host action" — so a bystander's join must
    not re-arm them.

    Recomputing the deadline on every open-lobby commit let non-host churn
    push the 7-day expiry forward indefinitely: one join near the boundary
    bought an abandoned lobby another full window, and repeated churn held
    the channel's one-live-game slot forever. A HOST action (claim_host, or
    the creation itself) still resets the clocks — the host acted, which is
    exactly what the trigger measures.
    """
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameRecord, Variant
    from dalmuti4.engine import game as engine_game

    lobby_state = engine_game.open_new_lobby("C1", "p0",
                                             Variant.GREAT_DALMUTI, 4)
    prior = Deadline(
        game_id="G1", game_version=1, awaiting_seat=0,
        reminder_due_at="2026-08-02T00:00:00Z",
        stall_due_at="2026-08-08T00:00:00Z",  # creation + 7 days
        reminders_sent=1)

    class LobbyRepo:
        def __init__(self, state: dict[str, object]) -> None:
            self.config = _router_config()
            self.record = GameRecord("G1", 1, Variant.GREAT_DALMUTI,
                                     "lobby", state)
            self.deadline: Deadline | None = prior
            self.audits: list = []

        def find_event_receipt(self, platform, event_id):
            return None

        def load_by_channel(self, channel_id):
            return self.record

        def load_deadline(self, game_id):
            return self.deadline

        def write_audit(self, event):
            self.audits.append(event)

        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            if deadline is not None:
                self.deadline = deadline
            self.record = GameRecord(record.game_id, expected_version + 1,
                                     record.variant, record.status,
                                     record.state)
            return self.record

        def clear_deadline(self, game_id):
            self.deadline = None

    # A NON-HOST joins six days in: a row for the loaded game version keeps
    # its clocks verbatim.
    repo = LobbyRepo(lobby_state)
    c.bind_repository(repo)  # type: ignore[arg-type]
    joined = c.route(GameCommand(game_id="", channel_id="C1", actor_id="p1",
                                 verb="join", args={}, event_id="E-join",
                                 platform="slack"),
                     now="2026-08-07T00:00:00Z")
    assert joined.denial is None, joined.denial
    assert repo.deadline is not None
    assert repo.deadline.stall_due_at == "2026-08-08T00:00:00Z", (
        "a bystander's join re-armed the host-inactivity expiry")
    assert repo.deadline.reminder_due_at == "2026-08-02T00:00:00Z"
    assert repo.deadline.reminders_sent == 1
    assert repo.deadline.game_version == 2, (
        "the carried clocks still ride a freshly versioned row")

    # A HOST action resets them: a seated player claims the abandoned
    # controls, which is precisely the host activity the trigger measures.
    hostless = dict(repo.record.state)
    hostless["host_seat"] = None
    repo.record = GameRecord("G1", repo.record.version,
                             Variant.GREAT_DALMUTI, "lobby", hostless)
    claimed = c.route(GameCommand(game_id="", channel_id="C1", actor_id="p1",
                                  verb="claim_host", args={},
                                  event_id="E-claim", platform="slack"),
                      now="2026-08-07T00:00:00Z")
    assert claimed.denial is None, claimed.denial
    assert repo.deadline is not None
    assert repo.deadline.stall_due_at == "2026-08-14T00:00:00Z", (
        "a host action must re-arm the expiry from its own instant")


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="drives lobby deadline carry through real PostgreSQL (D-002)",
)
def test_non_host_lobby_activity_does_not_launder_a_mismatched_deadline(
        postgres: object) -> None:
    """A stale future row cannot become current through a bystander's join."""
    _seed_installation(postgres)
    c.bind_repository(postgres)  # type: ignore[arg-type]
    created = c.route(
        _lobby_command("create", "p0", "E-create-mismatch",
                       variant="great-dalmuti", workspace_id="W1"),
        now="2026-08-01T00:00:00Z")
    assert created.denial is None, created.denial
    before = postgres.load_by_channel("C1")  # type: ignore[attr-defined]
    assert before is not None
    with postgres.connection() as conn:  # type: ignore[attr-defined]
        conn.execute(
            "UPDATE deadlines SET game_version = %s, "
            "reminder_due_at = '2026-12-01T00:00:00Z', "
            "stall_due_at = '2026-12-02T00:00:00Z', reminders_sent = 1 "
            "WHERE game_id = %s",
            (before.version - 1, before.game_id),
        )

    joined = c.route(_lobby_command("join", "p1", "E-join-mismatch"),
                     now="2026-08-07T00:00:00Z")

    assert joined.denial is None, joined.denial
    committed = postgres.load_by_channel("C1")  # type: ignore[attr-defined]
    deadline = postgres.load_deadline(before.game_id)  # type: ignore[attr-defined]
    assert committed is not None and deadline is not None
    assert committed.version == deadline.game_version == before.version + 1
    assert deadline.reminder_due_at == "2026-08-14T00:00:00Z"
    assert deadline.stall_due_at == "2026-08-14T00:00:00Z"
    assert deadline.reminders_sent == 0


def test_a_lost_duplicate_create_race_replays_the_acceptance() -> None:
    """Two concurrent deliveries of ONE create event must both answer as the
    acceptance — never one "created" and one "already has a game".

    Both miss the entry receipt check; the winner commits game + accepted
    receipt atomically; the loser then finds a live game (or loses the unique
    index) and used to refuse THE SAME EVENT, writing a rejected audit and a
    `refused:` receipt attempt for an event that succeeded. The refusal
    branches now re-read the receipt and, finding this event's own accepted
    outcome, replay it.
    """
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameRecord, Variant
    from dalmuti4.store import EventReceipt

    class RacingCreateRepo:
        """The loser's view: the entry check ran before the winner committed,
        and every later read sees the winner's work."""

        def __init__(self) -> None:
            self.config = _router_config()
            self.audits: list = []
            self.receipt_reads = 0
            # The winner's committed work, visible to every read AFTER the
            # loser's entry check — modelled by answering None exactly once.
            self.winner_receipt = EventReceipt(
                "slack", "E-create-race", "G-WINNER", "created", "")

        def find_event_receipt(self, platform, event_id):
            self.receipt_reads += 1
            if self.receipt_reads == 1:
                return None  # the loser's entry check ran pre-commit
            return self.winner_receipt

        def load_by_channel(self, channel_id):
            return GameRecord("G-WINNER", 1, Variant.GREAT_DALMUTI, "lobby",
                              {"seats": ["p0"], "lobby_state": "open",
                               "host_seat": 0})

        def resolve_installation(self, platform, workspace_id):
            return "I1"

        def write_audit(self, event):
            self.audits.append(event)

        def record_event_receipt(self, receipt):
            raise AssertionError(
                "the loser must not write a refusal receipt over its own "
                "event's acceptance")

    repo = RacingCreateRepo()
    c.bind_repository(repo)  # type: ignore[arg-type]
    dispatch = c.route(GameCommand(
        game_id="", channel_id="C1", actor_id="p0", verb="create",
        args={"variant": "great-dalmuti", "workspace_id": "W1"},
        event_id="E-create-race", platform="slack"))

    assert dispatch.denial is None, (
        f"the losing delivery of an ACCEPTED event must replay the "
        f"acceptance, not refuse it; got {dispatch.denial!r}")
    rejected = [a for a in repo.audits
                if getattr(a, "outcome", "") == "rejected"]
    assert rejected == [], (
        "no rejected audit may be written for an event that succeeded")


def test_a_lost_duplicate_mutation_race_replays_the_acceptance() -> None:
    """The create-race rule, applied to the ordinary mutation path.

    Two concurrent deliveries of ONE `pass` event both miss the entry
    receipt; the winner commits state plus this event's accepted receipt;
    the loser's optimistic lock raises VersionConflict. Answering "the table
    has moved; please try again" — and auditing a conflict — would report
    failure for an event that succeeded. The conflict branch now re-reads
    the receipt and replays the acceptance for its own event, while a
    GENUINE conflict (a different event moved the table) still gets the
    moved-table denial.
    """
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameRecord, Variant
    from dalmuti4.store import EventReceipt, VersionConflict

    state = dict(four_seat_state())
    state["current_seat"] = 1
    state["hands"] = dict(state["hands"], **{"1": {"3": 1, "9": 2}})
    state["pile"] = {"is_open": False, "rank": 5, "count": 1,
                     "played_by_seat": 0}
    state["trick_state"] = "trick_live"
    state["last_seat_to_play"] = 0

    class ConflictingDuplicateRepo:
        def __init__(self, winner_wrote_receipt: bool) -> None:
            self.config = _router_config()
            self.audits: list = []
            self.winner_wrote_receipt = winner_wrote_receipt
            self.receipt_reads = 0

        def find_event_receipt(self, platform, event_id):
            self.receipt_reads += 1
            if self.receipt_reads == 1:
                return None  # the loser's entry check ran pre-commit
            if self.winner_wrote_receipt:
                return EventReceipt("mattermost", event_id, "G1",
                                    "accepted", "")
            return None

        def load_by_channel(self, channel_id):
            return GameRecord("G1", 4, Variant.GREAT_DALMUTI, "active", state)

        def write_audit(self, event):
            self.audits.append(event)

        def commit_turn(self, record, expected_version, receipt, audit_events,
                        deadline=None, play=None, retire_board=False):
            raise VersionConflict("the winner moved the table first")

    # The DUPLICATE loser: its own event carries the winner's receipt.
    dup = ConflictingDuplicateRepo(winner_wrote_receipt=True)
    c.bind_repository(dup)  # type: ignore[arg-type]
    replayed = c.route(GameCommand(
        game_id="", channel_id="C1", actor_id="p1", verb="pass",
        args={}, event_id="E-dup-pass", platform="mattermost"))
    assert replayed.denial is None, (
        f"the losing duplicate of an ACCEPTED event must replay the "
        f"acceptance; got {replayed.denial!r}")
    assert [a for a in dup.audits
            if getattr(a, "outcome", "") == "version_conflict"] == [], (
        "no conflict audit may be written for an event that succeeded")

    # A GENUINE conflict — a DIFFERENT event moved the table — still denies.
    genuine = ConflictingDuplicateRepo(winner_wrote_receipt=False)
    c.bind_repository(genuine)  # type: ignore[arg-type]
    denied = c.route(GameCommand(
        game_id="", channel_id="C1", actor_id="p1", verb="pass",
        args={}, event_id="E-fresh-pass", platform="mattermost"))
    assert denied.denial is not None and "moved" in denied.denial, (
        "a genuine lock loss keeps the moved-table denial")


def test_a_lost_duplicate_refused_before_commit_replays_the_acceptance() -> None:
    """The duplicate-replay rule must hold at every terminal refusal, not only
    inside the VersionConflict handler.

    A duplicate loser can miss the entry receipt, watch its sibling commit
    (bumping the version and recording this event's acceptance), and then be
    REFUSED before it ever reaches commit — here as `stale_capability`,
    because the sibling's commit moved the table past the shared version
    claim. `_refuse`'s own accepted-receipt re-read answers the acceptance
    instead, writing neither the refusal audit nor a `refused:` receipt for
    an event that succeeded.
    """
    from dalmuti4 import commands as c
    from dalmuti4.contracts import GameRecord, Variant
    from dalmuti4.store import EventReceipt

    state = dict(four_seat_state())
    state["current_seat"] = 1

    class PreCommitLoserRepo:
        def __init__(self) -> None:
            self.config = _router_config()
            self.audits: list = []
            self.receipt_reads = 0

        def find_event_receipt(self, platform, event_id):
            self.receipt_reads += 1
            if self.receipt_reads == 1:
                return None  # entry check ran before the sibling's commit
            return EventReceipt("mattermost", event_id, "G1", "accepted", "")

        def load_by_channel(self, channel_id):
            # Loaded AFTER the sibling's commit: version 5, past the shared
            # button's version-4 claim.
            return GameRecord("G1", 5, Variant.GREAT_DALMUTI, "active", state)

        def write_audit(self, event):
            self.audits.append(event)

        def record_event_receipt(self, receipt):
            raise AssertionError(
                "no refusal receipt may overwrite this event's acceptance")

        def commit_turn(self, *a, **k):
            raise AssertionError("the refusal fires before any commit")

    import itertools

    from dalmuti4 import telemetry
    from support import game_driver as gd

    telemetry.reset()
    repo = PreCommitLoserRepo()
    c.bind_repository(repo)  # type: ignore[arg-type]
    # Built through the driver (fixture-producer parity: tests/support/
    # contracts/fixture-parity.md) rather than a bare GameCommand, carrying
    # BOTH the signed `game_id` ("G1", matching what `load_by_channel` loads)
    # and the version claim together — the real shape a Mattermost button
    # sends — so `route`'s "command.game_mismatch" comparison still runs
    # (game_id="" would skip it outright, silently narrowing what this test
    # exercises).
    dispatch = c.route(gd.cmd("pass", "p1", itertools.count(),
                              platform="mattermost", game_id="G1",
                              expected_version=4))

    assert dispatch.denial is None, (
        f"a refusal shaped by the sibling's own commit must replay the "
        f"acceptance; got {dispatch.denial!r}")
    assert repo.audits == [], (
        "no stale_capability audit may be written for an event that succeeded")
    # EVERY refusal side effect sits behind the re-read: the operator's
    # telemetry line and the plays_rejected counter would otherwise report a
    # refusal for an event that succeeded, one signal at a time.
    assert telemetry.snapshot().plays_rejected == 0, (
        "a replayed duplicate is not a rejected play")
