"""The lobby state machine: joining, starting, and host succession.

# oft: impl -> req~dom.dalmuti4.lobby~1

Shape: state-machine. Transition table in decomposition/02_logic.md.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum

from ..contracts import Variant


class LobbyState(str, Enum):
    """States of the lobby machine. `CANCELLED` is absorbing."""

    ABSENT = "absent"
    OPEN = "open"
    STARTED = "started"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class LobbyStatus:
    """The lobby's full state.

    Invariants (02_logic.md): `host_seat` always names a currently seated
    player or is None — never a stale reference to someone who left; an unset
    `host_seat` blocks nothing a seated player may claim, so an absent host can
    never deadlock the lobby.
    """

    state: LobbyState
    variant: Variant
    channel_id: str
    seats: tuple[str, ...]
    host_seat: int | None
    round_limit: int | None


@dataclass(frozen=True)
class LobbyOutcome:
    """The result of applying one lobby event.

    `denial` is set when the event was refused, and names the role or condition
    required, so the reply can say why. `game_started`, `host_claimed` and
    `settings_changed` each flag a transition whose caller must emit its OWN
    public announcement — a board refresh alone cannot tell the channel a
    game just started, a host just took over, or the table's settings just
    changed (`presentation.render_board` never reads `host_seat` or the
    settings keys). `engine/game.py`'s lobby branch turns each
    flag into its own announcement string the same way; `commands.route` turns
    that string into the delivered view (`pacing.notify_host_claimed`).
    """

    status: LobbyStatus
    denial: str | None
    game_started: bool
    host_claimed: bool = False
    settings_changed: bool = False


def open_lobby(channel_id: str, creator_id: str, variant: Variant,
               round_limit: int | None,
               active_game_exists: bool) -> LobbyOutcome:
    """Apply `open_lobby`.

    Postcondition: seats the creator at index 0 and sets `host_seat` to it.
    Postcondition: refuses when the channel already holds an active game,
    naming that game — one active game per channel.
    """
    empty = LobbyStatus(state=LobbyState.ABSENT, variant=variant,
                        channel_id=channel_id, seats=(), host_seat=None,
                        round_limit=round_limit)
    if active_game_exists:
        return LobbyOutcome(empty, "this channel already has an active game",
                            False)
    return LobbyOutcome(
        LobbyStatus(state=LobbyState.OPEN, variant=variant,
                    channel_id=channel_id, seats=(creator_id,), host_seat=0,
                    round_limit=round_limit),
        None, False)


def join(status: LobbyStatus, player_id: str, max_players: int) -> LobbyOutcome:
    """Apply `join`.

    Postcondition: a player already seated is a no-op with an informational
    denial, never a second seat.
    Postcondition: refuses once `max_players` are seated, naming the maximum.
    """
    if status.state is not LobbyState.OPEN:
        return LobbyOutcome(status, "the lobby is not open to new players", False)
    if player_id in status.seats:
        return LobbyOutcome(status, f"{player_id} already holds a seat", False)
    if len(status.seats) >= max_players:
        return LobbyOutcome(
            status, f"this game seats at most {max_players} players", False)
    return LobbyOutcome(
        replace(status, seats=status.seats + (player_id,)), None, False)


def leave(status: LobbyStatus, player_id: str) -> LobbyOutcome:
    """Apply `leave`.

    Postcondition: releases the seat and compacts seat indices.
    Postcondition: when the departing player held `host_seat`, `host_seat`
    becomes None so any remaining seated player may claim it.
    """
    if status.state is not LobbyState.OPEN:
        return LobbyOutcome(
            status, "the lobby is not open, so seats are locked", False)
    if player_id not in status.seats:
        return LobbyOutcome(status, f"{player_id} holds no seat", False)
    was_host = (status.host_seat is not None
                and status.seats[status.host_seat] == player_id)
    remaining = tuple(p for p in status.seats if p != player_id)
    if was_host:
        host_seat = None
    elif status.host_seat is None:
        host_seat = None
    else:
        host_seat = remaining.index(status.seats[status.host_seat])
    return LobbyOutcome(replace(status, seats=remaining, host_seat=host_seat),
                        None, False)


def start_game(status: LobbyStatus, actor_id: str,
               min_players: int) -> LobbyOutcome:
    """Apply `start_game`.

    Postcondition: refuses unless the actor occupies `host_seat`, naming the
    required host role.
    Postcondition: refuses below `min_players`, naming the minimum, and leaves
    the lobby open.
    Postcondition: on success freezes the roster and marks `game_started`, which
    the caller turns into a `begin_round` event.
    """
    if status.state is not LobbyState.OPEN:
        return LobbyOutcome(
            status, "the game can only start from an open lobby", False)
    if status.host_seat is None or status.seats[status.host_seat] != actor_id:
        return LobbyOutcome(status, "only the host may start the game", False)
    if len(status.seats) < min_players:
        return LobbyOutcome(
            status, f"this game needs at least {min_players} players", False)
    return LobbyOutcome(replace(status, state=LobbyState.STARTED), None, True)


def cancel(status: LobbyStatus, actor_id: str) -> LobbyOutcome:
    """Apply `cancel`.

    Postcondition: permitted to the host, or to any seated player when
    `host_seat` is None — an absent host never strands a lobby.
    """
    if status.state is LobbyState.CANCELLED:
        return LobbyOutcome(status, "this game is already cancelled", False)
    is_host = (status.host_seat is not None
               and status.seats[status.host_seat] == actor_id)
    claimable = status.host_seat is None and actor_id in status.seats
    if not (is_host or claimable):
        return LobbyOutcome(status, "only the host may cancel the game", False)
    return LobbyOutcome(
        replace(status, state=LobbyState.CANCELLED, host_seat=None),
        None, False)


def host_inactive(status: LobbyStatus) -> LobbyOutcome:
    """Apply `host_inactive`, raised by the scheduler.

    Postcondition: an open lobby past the lobby-expiry threshold goes to
    CANCELLED with `host_seat` unset; a started game keeps its state and
    only has `host_seat` unset, so host controls become claimable (D-003
    thresholds).
    Postcondition: this function announces nothing — it is a pure state
    transition. The STARTED branch's channel-facing announcement is
    `pacing.notify_host_escalated`; the OPEN branch's is
    `pacing.notify_lobby_expired`, driven by `pacing.Scheduler._expire_open_lobby`.
    Callers discriminate the two branches by reading `status.state`; both
    unset `host_seat`, so `host_seat` alone cannot tell them apart.
    Postcondition: the OPEN branch cancels whether or not `host_seat` is
    ALREADY None. That is what lets an abandoned lobby — one whose host used
    `leave` rather than merely going quiet — be recovered, and it is why
    `pacing.classify_due_action` can route such a lobby here without a seat to
    name.
    """
    if status.state is LobbyState.OPEN:
        return LobbyOutcome(
            replace(status, state=LobbyState.CANCELLED, host_seat=None),
            None, False)
    if status.state is LobbyState.STARTED:
        return LobbyOutcome(replace(status, host_seat=None), None, False)
    return LobbyOutcome(status, None, False)


def claim_host(status: LobbyStatus, actor_id: str) -> LobbyOutcome:
    """Apply `claim_host`.

    Precondition: `host_seat` is None.
    Postcondition: sets `host_seat` to the claiming seated player and marks the
    takeover for announcement (`host_claimed=True`, mirroring how
    `start_game` marks `game_started` — the caller turns either flag into a
    public ANNOUNCEMENT, since neither is visible on a bare board refresh);
    refuses when a host is already seated.
    """
    if status.state is LobbyState.CANCELLED:
        return LobbyOutcome(status, "a cancelled game has no host to claim", False)
    if status.host_seat is not None:
        return LobbyOutcome(status, "this game already has a host", False)
    if actor_id not in status.seats:
        return LobbyOutcome(status, "only a seated player may claim the host "
                                    "controls", False)
    return LobbyOutcome(
        replace(status, host_seat=status.seats.index(actor_id)), None, False,
        host_claimed=True)


def update_settings(status: LobbyStatus, actor_id: str,
                    round_limit: int | None) -> LobbyOutcome:
    """Apply `config <setting> <value>`: the host retunes an OPEN lobby's
    settings before the game starts.

    Postcondition: refuses unless the lobby is OPEN — settings are frozen at
    `start`, because the round-limit termination check and the taxation and
    auto-pass behaviours all read them from the dealt state.
    Postcondition: refuses unless the actor holds `host_seat`, naming the
    host role; a hostless lobby claims host first via `claim_host`.
    Postcondition: `variant` is deliberately not mutable here — it is
    live-read from the games table's own column and changes the rank
    vocabulary players have already seen; a different variant is a new game.
    Postcondition: marks the change for announcement (`settings_changed=True`):
    the settings keys are invisible on a bare board refresh, and the table
    joined under the old settings.
    """
    if status.state is not LobbyState.OPEN:
        return LobbyOutcome(
            status, "settings can only be changed before the game starts",
            False)
    if (status.host_seat is None
            or status.seats[status.host_seat] != actor_id):
        return LobbyOutcome(
            status, "only the host may change the game's settings", False)
    return LobbyOutcome(replace(status, round_limit=round_limit), None, False,
                        settings_changed=True)
