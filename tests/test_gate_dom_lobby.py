"""Gate for dom.dalmuti4.lobby.

Verify method: transition and rejection tables.
Skeletal by design at Phase 6: each function names the invariant it
will enforce once the node's body is filled.

# oft: test -> req~dom.dalmuti4.lobby~1
"""

from __future__ import annotations

from dalmuti4 import commands, pacing
from dalmuti4.contracts import Variant
from dalmuti4.engine import lobby as lb


def open_with(players: tuple[str, ...]) -> lb.LobbyStatus:
    out = lb.open_lobby("C1", players[0], Variant.GREAT_DALMUTI, None, False)
    status = out.status
    for p in players[1:]:
        status = lb.join(status, p, max_players=8).status
    return status


def test_lobby_transitions_and_rejections() -> None:
    """Every tabled lobby transition and rejection, plus the ABSORBING
    direction of the takeover path (a claim on a CANCELLED lobby is denied).
    The successful takeover and host_inactive itself are covered by
    test_absent_host_cannot_deadlock_the_lobby below, which the spec's
    Acceptance clause also names."""
    first = lb.open_lobby("C1", "ana", Variant.GREAT_DALMUTI, None, False)
    assert first.status.state is lb.LobbyState.OPEN
    assert first.status.seats == ("ana",)
    assert first.status.host_seat == 0

    blocked = lb.open_lobby("C1", "ben", Variant.GREAT_DALMUTI, None, True)
    assert blocked.status.state is lb.LobbyState.ABSENT
    assert blocked.denial is not None

    status = open_with(("ana", "ben", "cleo"))
    assert status.seats == ("ana", "ben", "cleo")

    dup = lb.join(status, "ben", max_players=8)
    assert dup.status.seats == ("ana", "ben", "cleo")
    assert dup.denial is not None

    full = lb.join(status, "dev", max_players=3)
    assert full.denial is not None and "3" in full.denial

    too_few = lb.start_game(status, "ana", min_players=4)
    assert too_few.status.state is lb.LobbyState.OPEN
    assert too_few.denial is not None and "4" in too_few.denial

    four = lb.join(status, "dev", max_players=8).status
    not_host = lb.start_game(four, "cleo", min_players=4)
    assert not_host.status.state is lb.LobbyState.OPEN
    assert not_host.denial is not None and "host" in not_host.denial.lower()

    started = lb.start_game(four, "ana", min_players=4)
    assert started.status.state is lb.LobbyState.STARTED
    assert started.game_started is True

    # Finding 2: the roster is frozen once the game has started, and
    # start_game is not re-entrant on an already-STARTED lobby.
    reentrant = lb.start_game(started.status, "ana", min_players=4)
    assert reentrant.denial is not None
    assert reentrant.game_started is False
    assert reentrant.status.state is lb.LobbyState.STARTED

    blocked_join = lb.join(started.status, "eve", max_players=8)
    assert blocked_join.denial is not None
    assert "eve" not in blocked_join.status.seats

    blocked_leave = lb.leave(started.status, "ana")
    assert blocked_leave.denial is not None
    assert "ana" in blocked_leave.status.seats

    killed = lb.cancel(four, "ana")
    assert killed.status.state is lb.LobbyState.CANCELLED

    # Finding 1: CANCELLED is absorbing. Neither claim_host nor start_game
    # can resurrect a cancelled lobby into a running game.
    reclaimed = lb.claim_host(killed.status, "ben")
    assert reclaimed.denial is not None
    assert reclaimed.status.host_seat is None
    assert reclaimed.status.state is lb.LobbyState.CANCELLED

    still_dead = lb.start_game(reclaimed.status, "ben", min_players=4)
    assert still_dead.denial is not None
    assert still_dead.game_started is False
    assert still_dead.status.state is lb.LobbyState.CANCELLED

    recancel = lb.cancel(killed.status, "ana")
    assert recancel.denial is not None
    assert recancel.status.state is lb.LobbyState.CANCELLED


def test_host_seat_is_never_a_stale_reference() -> None:
    """When the host leaves, host_seat becomes unset rather than pointing at a
    departed player."""
    status = open_with(("ana", "ben", "cleo"))
    after = lb.leave(status, "ana").status
    assert "ana" not in after.seats
    assert after.host_seat is None

    non_host = lb.leave(open_with(("ana", "ben", "cleo")), "cleo").status
    assert non_host.seats == ("ana", "ben")
    assert non_host.host_seat == 0
    assert non_host.seats[non_host.host_seat] == "ana"

    # A wrong implementation that just carries host_seat through unchanged
    # would pass every case above, because the departing player is never
    # positioned before the host. Force host_seat to a nonzero value, then
    # remove a player seated before it, so a carried-through index would be
    # both wrong and would point at the wrong person.
    four = open_with(("ana", "ben", "cleo", "dev"))
    assert four.host_seat == 0
    host_left = lb.leave(four, "ana").status
    assert host_left.host_seat is None
    claimed = lb.claim_host(host_left, "dev").status
    assert claimed.host_seat == 2
    assert claimed.seats[claimed.host_seat] == "dev"

    before_host_left = lb.leave(claimed, "ben").status
    assert before_host_left.host_seat == 1
    assert before_host_left.seats[before_host_left.host_seat] == "dev"


def test_absent_host_cannot_deadlock_the_lobby() -> None:
    """Cancellation and takeover remain available with host_seat unset."""
    orphaned = lb.leave(open_with(("ana", "ben", "cleo")), "ana").status
    assert orphaned.host_seat is None

    claimed = lb.claim_host(orphaned, "ben")
    assert claimed.status.host_seat == orphaned.seats.index("ben")

    assert lb.claim_host(claimed.status, "cleo").denial is not None

    assert lb.cancel(orphaned, "ben").status.state is lb.LobbyState.CANCELLED

    expired = lb.host_inactive(orphaned)
    assert expired.status.state is lb.LobbyState.CANCELLED

    started = lb.start_game(open_with(("ana", "ben", "cleo", "dev")), "ana", 4).status
    taken = lb.host_inactive(started)
    assert taken.status.state is lb.LobbyState.STARTED
    assert taken.status.host_seat is None


def test_a_play_rejection_names_the_failing_clause_id() -> None:
    """`02_logic.md` rows 20/26/30 promise "reject naming the failing clause
    id". `validate_play` attaches the right id, but `route` returned only
    `rejection.reason` and the audit detail carried only `{"reason": ...}`."""
    from dalmuti4.engine import validation

    rejection = validation.Rejection(reason="that does not beat the current pile",
                                     clause_id="GD-029")
    rendered = commands.rejection_text(rejection)
    assert "GD-029" in rendered
    assert "that does not beat the current pile" in rendered


def test_cancelling_an_active_game_announces_to_the_channel() -> None:
    """`02_logic.md` rows 116/122 promise `cancel` announces. The cancel branch
    set no flag that produced one, so `views` was a trailing Surface.BOARD —
    and `render_board` reads only `public_projection`, which omits
    `lobby_state`, so that board rendered character-for-character identical to
    the previous one (req~dom.dalmuti4.lobby~1, must)."""
    from dalmuti4.contracts import GameRecord, Surface

    record = GameRecord("G1", 4, Variant.GREAT_DALMUTI, "cancelled",
                        {"seats": ["u0", "u1"], "lobby_state": "cancelled",
                         "host_seat": 0})
    views = pacing.notify_game_cancelled(record)
    assert len(views) == 1
    assert views[0].surface is Surface.ANNOUNCEMENT
    assert views[0].audience_id == "channel"
    assert "cancel" in views[0].text.lower()
    assert views[0].game_version == 4


def test_host_inactive_cancels_an_open_lobby_and_unsets_the_host() -> None:
    """An open lobby past the expiry threshold goes to CANCELLED, and the
    caller can tell that apart from a started-game escalation by reading
    `state` — both branches unset `host_seat` (req~dom.dalmuti4.lobby~1)."""
    from dalmuti4.engine import lobby
    from dalmuti4.contracts import Variant

    open_lobby = lobby.LobbyStatus(
        state=lobby.LobbyState.OPEN, variant=Variant.GREAT_DALMUTI,
        channel_id="C1", seats=("u0", "u1"), host_seat=0, round_limit=None)
    expired = lobby.host_inactive(open_lobby)
    assert expired.status.state is lobby.LobbyState.CANCELLED
    assert expired.status.host_seat is None
    assert expired.denial is None

    started = lobby.LobbyStatus(
        state=lobby.LobbyState.STARTED, variant=Variant.GREAT_DALMUTI,
        channel_id="C1", seats=("u0", "u1"), host_seat=0, round_limit=None)
    escalated = lobby.host_inactive(started)
    assert escalated.status.state is lobby.LobbyState.STARTED
    assert escalated.status.host_seat is None

    # The discriminator Task 6's scheduler branch depends on.
    assert expired.status.state is not escalated.status.state


def test_a_duplicate_join_is_denied_by_name() -> None:
    """`04_acceptance.md`'s "duplicate join is a no-op (edge)" scenario: "@ben
    joins again ... the lobby is unchanged". The linked test asserted only
    `denial is not None`, which a denial saying anything at all would
    satisfy."""
    from dalmuti4.engine import lobby
    from dalmuti4.contracts import Variant

    status = lobby.LobbyStatus(
        state=lobby.LobbyState.OPEN, variant=Variant.GREAT_DALMUTI,
        channel_id="C1", seats=("ben",), host_seat=0, round_limit=None)
    again = lobby.join(status, "ben", max_players=8)
    assert again.denial is not None
    assert "ben" in again.denial, (
        f"the denial must name the player it refused; got {again.denial!r}")
    assert again.status.seats == ("ben",), "a duplicate join changes nothing"


def test_a_table_can_opt_out_of_auto_pass_at_creation() -> None:
    """`manual-pass` at create keeps every pass a deliberate click.

    Auto-pass leaks information the physical game does not: an instant pass
    proves the player had no legal play, where a manual pass is ambiguous
    between "couldn't" and "chose not to". Async play muddies this but does not
    erase it, so a table that cares can opt out.

    Per GAME, not per deployment -- the same shape as round_limit, because this
    is a property of a table and not of an install.
    """
    import json

    from dalmuti4.contracts import Variant
    from dalmuti4.engine import game as eg

    default = eg.open_new_lobby("C1", "p0", Variant.GREAT_DALMUTI, 4)
    assert default.get("manual_pass") is False, (
        "auto-pass is the default; the pacing win is large and the leak modest")

    opted = eg.open_new_lobby("C1", "p0", Variant.GREAT_DALMUTI, 4,
                              manual_pass=True)
    assert opted["manual_pass"] is True

    # A real bool through the JSON round trip into the store, not "True" or 1 --
    # the auto-pass gate reads it with a plain truthiness check, so a string
    # "False" coming back would silently DISABLE auto-pass for every such game.
    assert json.loads(json.dumps(opted))["manual_pass"] is True


def test_the_manual_pass_flag_survives_into_a_dealt_round() -> None:
    """The opt-out must reach the state the auto-pass gate actually reads.

    The gate lives in `commands.route` and reads `committed.state`, which by
    then is a DEALT round -- not the lobby dict the flag was set on. A flag
    that stops at the lobby is a setting the player chose and the game ignores,
    which is worse than not offering it.
    """
    from random import Random

    from dalmuti4.contracts import Variant
    from dalmuti4.engine import game as eg

    lobby_state = eg.open_new_lobby("C1", "p0", Variant.GREAT_DALMUTI, 4,
                                    manual_pass=True)
    started = dict(lobby_state, seats=["p0", "p1", "p2", "p3"],
                   lobby_state="started")

    dealt = eg.deal_new_game(started, Random(7))
    assert dealt["manual_pass"] is True, "the flag must survive the deal"

    completed = dict(dealt, finish_order=[2, 0, 3, 1], current_seat=None)
    nxt = eg.advance_to_next_round(completed, Random(11))
    assert nxt["manual_pass"] is True, (
        "the flag must survive a ROUND BOUNDARY too -- deal_next_round builds a "
        "fresh state dict, so anything not carried forward is silently dropped "
        "and the table's choice reverts to auto-pass mid-game")


def test_the_create_verb_documents_the_manual_pass_token() -> None:
    """An option nobody can discover from `/dalmuti help` does not exist."""
    from dalmuti4 import commands

    assert "manual-pass" in commands.VERB_ARGUMENTS["create"], (
        "the token must appear in the help text, the exact defect recorded for "
        "round_limit: a parsed argument that help never mentions")
