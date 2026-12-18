"""Turn notifications, reminders, stall handling, and the scheduler tick.

# oft: impl -> req~dom.dalmuti4.notifications~1
# oft: impl -> req~dom.dalmuti4.reminders~1
# oft: impl -> req~dom.dalmuti4.stall-handling~1
# oft: impl -> req~dom.dalmuti4.scheduler~1
# oft: impl -> req~q.reliability~1

Shapes: stream-event (notifications), pure-calculation (reminder policy), and
workflow-saga with the scheduler specialization (stall handling and the tick).

Timers are fixed by D-003: 24h first reminder, 48h second and stall threshold,
host escalation at the stall threshold, 5-minute tick. A round paused on an
open taxation window runs on its own faster pair instead — 4h nudge, 24h
settle-on-the-digest-default (D-029).
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import TYPE_CHECKING, Callable

from .contracts import (
    AppConfig, AuditEvent, Deadline, GameCommand, GameRecord, GameView, Surface,
    Variant,
)

if TYPE_CHECKING:
    # Type-only: the scheduler holds a store.Repository, but importing it at
    # runtime is unnecessary (the repo is duck-typed through its methods) and the
    # store's own effect helpers are imported lazily inside the dispatch methods.
    from .store import Repository


class AutoAction(str, Enum):
    """What the stall handler may do on a player's behalf.

    There is deliberately no AUTO_PLAY member: passing, applying a taxation
    default, and declining a revolution are all recoverable next round, while
    choosing which cards to play is a discretionary act the system will not take
    for someone.

    DECLINE_REVOLUTION extends that rationale rather than bending it, and is the
    one auto-action whose safety comes from the RULE rather than from
    recoverability alone: GD-023 says a qualifying player "may, but is not
    required to" call a revolution, so declining is the rule's own default and a
    timeout that resolves to it exercises no discretion at all. There is
    correspondingly no DECLARE_REVOLUTION member — auto-declaring would take the
    optional action for the player, which is precisely what this enum exists to
    make unrepresentable.

    EXPIRE_LOBBY is not an action taken on a player's behalf at all — it is the
    lobby's own documented lifecycle transition (`lobby.host_inactive`'s OPEN
    branch, D-003's 7-day threshold, req~dom.dalmuti4.lobby~1's "absent host"
    auto-cancel obstacle). It takes no discretionary act, so it does not bend
    this enum's rationale.
    """

    AUTO_PASS = "auto_pass"  # nosec B105 - a command verb, not a credential
    DECLINE_REVOLUTION = "decline_revolution"
    TAXATION_DEFAULT = "taxation_default"
    ESCALATE_TO_HOST = "escalate_to_host"
    EXPIRE_LOBBY = "expire_lobby"
    NONE = "none"


@dataclass(frozen=True)
class DueWork:
    """One game's due pacing work, produced by a tick."""

    record: GameRecord
    deadline: Deadline
    action: AutoAction
    send_reminder: bool


def notify_turn(record: GameRecord, seat_index: int) -> tuple[GameView, ...]:
    """Emit the turn notification for a pointer move.

    Postcondition: exactly one notification per pointer move, keyed on
    `record.version` rather than wall-clock time — reprocessing the same
    version emits none.
    Postcondition: a delivery failure is recorded so the prompt is re-issued on
    the player's next interaction (delegated to req~q.reliability~1).
    """
    seats = record.state.get("seats", [])
    if seat_index < 0 or seat_index >= len(seats):
        return ()
    recipient = seats[seat_index]
    return (
        GameView(game_id=record.game_id, game_version=record.version,
                 audience_id=recipient, surface=Surface.TURN_PROMPT),
    )


def notify_round_complete(record: GameRecord) -> tuple[GameView, ...]:
    """Emit the public round-completion announcement.

    Postcondition: fires exactly once per completed round.
    """
    return (
        GameView(game_id=record.game_id, game_version=record.version,
                 audience_id="channel", surface=Surface.ANNOUNCEMENT),
    )


def notify_host_escalated(record: GameRecord) -> tuple[GameView, ...]:
    """Emit the public announcement that a stalled lead's host controls became
    claimable.

    Surface.ANNOUNCEMENT carrying its OWN escalation-specific `GameView.text`
    naming the stalled seat and that host controls are now claimable — NOT
    Surface.BOARD (as this used to emit). A bare BOARD refresh renders
    character-for-character identical to the board `commands.route` already
    appends to every committed turn (`presentation.render_board` never reads
    `host_seat` at all — the ONLY field escalation mutates), so it told the
    channel nothing an escalation happened. Also not the DEFAULT
    ANNOUNCEMENT text (`http_api._announcement_text`), which narrates a round
    ending or the game completing — reusing it here would falsely tell the
    table a round ended when a lead merely stalled.
    Postcondition: the text NAMES the `claim_host` verb. This announcement is
    the only place a player is ever told the controls became claimable, and it
    carries no button (`actions=()`), so a text that merely said they were
    claimable would leave the reader to GUESS the command that acts on it. The
    bare verb is what the reader needs: the slash command's own name is
    workspace-configured, so `_slash_to_command` sees `claim_host` as the first
    token of whatever prefix the workspace installed, and no prefix this code
    could print would be right everywhere.
    Postcondition: fires exactly once per escalation. The once is
    delegated to req~dom.dalmuti4.scheduler~1's `Scheduler._escalate_to_host`,
    which invokes this only on the branch that actually committed a
    host-controls change.
    """
    seats = list(record.state.get("seats") or ())
    seat_index = record.state.get("current_seat")
    who = (str(seats[seat_index])  # type: ignore[index]
           if isinstance(seat_index, int) and 0 <= seat_index < len(seats)
           else f"seat {seat_index}")
    text = (f"{who} has stalled while holding the lead. Host controls are "
            f"now claimable by any seated player — take over with "
            f"`claim_host`.")
    return (
        GameView(game_id=record.game_id, game_version=record.version,
                 audience_id="channel", surface=Surface.ANNOUNCEMENT,
                 text=text),
    )


def notify_host_claimed(record: GameRecord, seat_index: int) -> tuple[GameView, ...]:
    """Emit the public announcement that a seated player claimed the host
    controls `notify_host_escalated` (above) announced as claimable.

    Surface.ANNOUNCEMENT carrying its OWN text naming the claiming seat — NOT
    Surface.BOARD, for the same reason `notify_host_escalated` and
    `notify_auto_passed` give: `presentation.render_board` never reads
    `host_seat`, the only field a claim mutates, so a bare board refresh would
    render character-for-character identical to the board `commands.route`
    already appends to every committed turn and would tell the channel
    nothing happened. This closes the loop `notify_host_escalated` opens: that
    announcement says controls became claimable, this one says who now holds
    them.
    Postcondition: names the claiming seat and states they now hold the host
    controls, so req~dom.dalmuti4.lobby~1's "announce the takeover"
    (02_logic.md's two `claim_host` transitions under `dom.dalmuti4.lobby`) is
    satisfied by delivered output, not an internal string.
    Postcondition: fires exactly once per accepted claim. The once is
    delegated to req~dom.dalmuti4.lobby~1's committed `claim_host` transition:
    `commands.route` invokes this only on the branch that actually committed a
    host-controls change.
    """
    seats = list(record.state.get("seats") or ())
    who = (str(seats[seat_index])
           if isinstance(seat_index, int) and 0 <= seat_index < len(seats)
           else f"seat {seat_index}")
    text = f"{who} has claimed the host controls and now manages this game."
    return (
        GameView(game_id=record.game_id, game_version=record.version,
                 audience_id="channel", surface=Surface.ANNOUNCEMENT,
                 text=text),
    )


def notify_game_created(record: GameRecord) -> tuple[GameView, ...]:
    """Emit the public announcement that a game was opened in the channel.

    Surface.ANNOUNCEMENT carrying its own text naming the creator, for the
    reason `notify_host_claimed` gives: at the moment this fires nothing else
    has been posted at all — the first board only follows the first committed
    turn after create (a join), so without this the channel's only trace of a
    new game is the creator's ephemeral slash ack, which nobody else sees and
    which vanishes on reload. The announcement is also the only message that
    tells bystanders the verb that gets them a seat.
    Postcondition: names the creator (the open lobby's host, seat 0 by
    `lobby.open_lobby`) and the `join` verb, mirroring how
    `notify_host_escalated` names `claim_host` — the bare verb is what the
    reader needs, since the slash prefix is workspace-configured.
    Postcondition: fires exactly once per accepted create; `commands.route`
    emits it on the create branch alone, which owns the game's insertion.
    """
    from .engine import variants as engine_variants

    seats = list(record.state.get("seats") or [])
    creator = str(seats[0]) if seats else "someone"
    try:
        game_name = engine_variants.resolve(record.variant.value).display_name
    except KeyError:
        game_name = str(record.variant.value)
    text = (f"{creator} opened a new {game_name} game — "
            f"take a seat with `join`.")
    return (
        GameView(game_id=record.game_id, game_version=record.version,
                 audience_id="channel", surface=Surface.ANNOUNCEMENT,
                 text=text),
    )


def notify_player_joined(record: GameRecord,
                         seat_index: int) -> tuple[GameView, ...]:
    """Emit the public announcement that a player took a seat in the lobby.

    Surface.ANNOUNCEMENT carrying its own text naming the joiner, for the
    reason `notify_game_created` gives: the board that follows every committed
    verb DOES refresh on a join, but it is edited in place as one message, and
    an edit notifies nobody — a channel that is not watching the board sees
    seats fill in silence, and the host never learns the table is ready.
    Postcondition: names the joiner and the seated count, and names the
    start minimum while the table is still below it, so the channel can see
    both that the table is filling and when it is ready to play. The count
    comes from the COMMITTED state, so a refusal (which never reaches this)
    cannot announce a seat that was not taken.
    Postcondition: fires exactly once per accepted join; `commands.route`
    emits it on the post-commit join branch alone.
    """
    from .engine import variants as engine_variants

    seats = list(record.state.get("seats") or [])
    who = (str(seats[seat_index])
           if 0 <= seat_index < len(seats) else f"seat {seat_index}")
    seated = len(seats)
    try:
        needed = engine_variants.resolve(record.variant.value).min_players
    except KeyError:
        needed = 0
    count = (f"{seated} seated, {needed} needed to start"
             if seated < needed else f"{seated} seated")
    text = f"{who} took a seat ({count})."
    return (
        GameView(game_id=record.game_id, game_version=record.version,
                 audience_id="channel", surface=Surface.ANNOUNCEMENT,
                 text=text),
    )


def notify_game_cancelled(record: GameRecord) -> tuple[GameView, ...]:
    """Emit the public announcement that the game was cancelled.

    Surface.ANNOUNCEMENT carrying its OWN text, for the reason
    `notify_host_claimed` gives: `presentation.render_board` reads only
    `public_projection`, which omits `lobby_state` entirely, so a bare board
    refresh after a cancel renders character-for-character identical to the
    previous board and tells the channel nothing happened. The only
    cancellation text before this was an ephemeral ack to the actor
    (02_logic.md rows 116/122, req~dom.dalmuti4.lobby~1).
    Postcondition: fires exactly once per accepted cancel. The once is
    delegated to req~dom.dalmuti4.lobby~1's committed cancel transition:
    `commands.route` invokes this only on the committed branch.
    """
    return (
        GameView(game_id=record.game_id, game_version=record.version,
                 audience_id="channel", surface=Surface.ANNOUNCEMENT,
                 text="This game has been cancelled."),
    )


def notify_settings_changed(record: GameRecord) -> tuple[GameView, ...]:
    """Emit the public announcement that the host changed the lobby's settings.

    Surface.ANNOUNCEMENT carrying the NEW settings in words, for the reason
    `notify_game_cancelled` gives: `presentation.render_board` never prints
    the settings keys, so a bare board refresh would tell the channel nothing
    while every seated player's expectations (round count, pass behaviour,
    taxation behaviour) just changed under them.
    Postcondition: fires exactly once per accepted change. The once is
    delegated to req~dom.dalmuti4.lobby~1's committed `config` transition:
    `commands.route` invokes this only on the branch that actually committed a
    settings change.
    """
    from . import presentation

    return (
        GameView(game_id=record.game_id, game_version=record.version,
                 audience_id="channel", surface=Surface.ANNOUNCEMENT,
                 text="The host changed the game's settings — now "
                      + presentation.settings_line(record.state)),
    )


def notify_lobby_expired(record: GameRecord) -> tuple[GameView, ...]:
    """Emit the public announcement that an open lobby auto-cancelled.

    Distinct text from `notify_game_cancelled`: a host-initiated cancel and an
    inactivity expiry are different events to a reader, and D-003's threshold
    is the reason this one fired.
    """
    return (
        GameView(game_id=record.game_id, game_version=record.version,
                 audience_id="channel", surface=Surface.ANNOUNCEMENT,
                 text=("This lobby was cancelled automatically after the host "
                       "was inactive past the expiry threshold.")),
    )


def notify_auto_passed(record: GameRecord, seat_index: int) -> tuple[GameView, ...]:
    """Emit the public announcement that a stalled seat was passed for.

    Surface.ANNOUNCEMENT carrying its OWN text naming the seat — NOT
    Surface.BOARD. A bare board refresh renders character-for-character
    identically to the board `commands.route` already appends to every
    committed turn, so it tells the channel nothing happened; this is the
    same reasoning `notify_host_escalated` records above. Also not the DEFAULT
    announcement text (`http_api._announcement_text`), which narrates a round
    ending — reusing it would falsely tell the table a round ended when a seat
    merely stalled.
    Postcondition: names the seat that was passed for and says the system
    acted on its behalf, so req~dom.dalmuti4.stall-handling~1's "the table is
    told" is satisfied by delivered output, not by an internal string.
    """
    seats = list(record.state.get("seats") or ())
    who = (str(seats[seat_index])
           if isinstance(seat_index, int) and 0 <= seat_index < len(seats)
           else f"seat {seat_index}")
    text = (f"{who} has not acted in time and was passed for automatically. "
            f"No cards were played from their hand.")
    return (
        GameView(game_id=record.game_id, game_version=record.version,
                 audience_id="channel", surface=Surface.ANNOUNCEMENT,
                 text=text),
    )


def notify_went_out(record: GameRecord, seat_index: int) -> tuple[GameView, ...]:
    """Emit the public announcement that a seat just went out.

    Surface.ANNOUNCEMENT carrying its OWN text naming the seat — NOT
    Surface.BOARD, for the same reason `notify_auto_passed` gives: the board
    `commands.route` appends to every committed turn edits one message in
    place, so the only trace of a go-out on it is the seat's card count
    flipping to "finished", which tells the channel nothing on its own. The
    next seat's prompt is private, so without this view the table is never
    told who just left the round.
    Postcondition: names the seat that emptied its hand, in words a player
    needs no rules vocabulary to read.
    Postcondition: fires exactly once per go-out (delegated to req~dom.dalmuti4.trick-cycle~1):
    the engine's `apply_command` appends its "went out" announcement to
    exactly the one accepted play that empties a hand, and `commands.route`
    invokes this only when it reads that marker back.
    """
    seats = list(record.state.get("seats") or ())
    who = (str(seats[seat_index])
           if isinstance(seat_index, int) and 0 <= seat_index < len(seats)
           else f"seat {seat_index}")
    text = f"{who} has played their last card and is out of the round."
    return (
        GameView(game_id=record.game_id, game_version=record.version,
                 audience_id="channel", surface=Surface.ANNOUNCEMENT,
                 text=text),
    )


def notify_revolution_window(record: GameRecord,
                             seat_index: int) -> tuple[GameView, ...]:
    """Emit the PRIVATE prompt offering GD-023's declaration to the one seat
    dealt both Jesters.

    Surface.TURN_PROMPT, which `presentation.audience_of` forces PRIVATE with
    no configuration that can render it publicly — the point being that which
    player holds both Jesters is hidden information, so a channel post would
    publish it (req~q.security~1). The prompt carries no text of its own:
    `http_api.render_view` sees an open window for this seat and dispatches to
    `presentation.render_revolution_prompt`, which builds both choices, so the
    words live with the other renderers rather than here.
    Postcondition: exactly one view, addressed to the holder, or none at all if
    the window names a seat this record has no player for.
    """
    seats = record.state.get("seats", [])
    if seat_index < 0 or seat_index >= len(seats):
        return ()
    return (
        GameView(game_id=record.game_id, game_version=record.version,
                 audience_id=seats[seat_index], surface=Surface.TURN_PROMPT),
    )


def notify_hand_after_acting(record: GameRecord,
                             acted_seat: int) -> tuple[GameView, ...]:
    """One PRIVATE view showing a seat the hand it now holds.

    `route` notifies the seat `current_seat` NOW names; the seat that just
    acted gets nothing, so the newest thing in its DM stays the prompt rendered
    BEFORE it played -- listing cards it no longer holds, with live buttons. A
    player read that as the card not having been removed at all and reported it
    as an engine bug. The engine was right; the feedback was missing.

    A fresh view rather than rewriting the spent prompt: `message_ref` is
    persisted for BOARD posts only, so editing a prompt would need a new
    per-recipient ref table, its own claim discipline and its own staleness
    bugs -- to correct a display. The newest message in the DM wins anyway.

    Postcondition: PRIVATE. A hand is hidden information.
    Postcondition: empty when the seat still holds the turn (`notify_turn` is
    already sending it a prompt carrying the same hand, and two DMs for one
    turn is the duplicate-prompt defect an earlier playtest reported), when the
    seat has gone out (nothing to show; the standings announce the finish), or
    when the index is not a seat at the table.
    """
    seats = [str(player) for player in (record.state.get("seats") or ())]
    if not (0 <= acted_seat < len(seats)):
        return ()
    if record.state.get("current_seat") == acted_seat:
        return ()
    hands = record.state.get("hands") or {}
    if not hands.get(str(acted_seat)):
        return ()
    return (GameView(game_id=record.game_id, game_version=record.version,
                     audience_id=seats[acted_seat], surface=Surface.HAND),)


def notify_taxation_owed(record: GameRecord,
                         only_seat: int | None = None) -> tuple[GameView, ...]:
    """One PRIVATE prompt per seat that still owes a taxation return.

    While the window is open NOBODY holds the turn -- `current_seat` is None --
    so `notify_turn` emits nothing and these seats would never be asked. This
    is what moves the round on.

    `only_seat` narrows the emission to the seat whose owed count just CHANGED.
    Without it, every still-owing seat was re-prompted after every active
    commit, so one player's pick pushed a fresh picker into every other
    chooser's DM -- replacing a live picker they were part-way through reading
    with an identical one, and doing it once per pick. Nothing about those
    seats moved, so nothing needed saying to them.

    None means "prompt everyone still owing", which is right in exactly two
    places: the commit that OPENS the window (nobody holds a picker yet, and a
    round that prompts no one hangs with nothing to click), and the scheduler's
    reminder for a window deadline, which names no single seat because a window
    awaits several (D-027).

    Postcondition: empty when no window is open, so this costs nothing for the
    games that never opt in.
    Postcondition: PRIVATE per seat -- the prompt enumerates that seat's own
    cards as buttons, which is hidden information.
    """
    seats = [str(player) for player in (record.state.get("seats") or ())]
    window = record.state.get("taxation_window") or {}
    views = []
    for seat_key, owed in sorted(window.items(), key=lambda kv: int(kv[0])):
        index = int(seat_key)
        if not (0 <= index < len(seats)) or int(owed) <= 0:
            continue
        if only_seat is not None and index != only_seat:
            continue
        views.append(GameView(game_id=record.game_id,
                              game_version=record.version,
                              audience_id=seats[index],
                              surface=Surface.TURN_PROMPT))
    return tuple(views)


def _taxation_text(moved: dict, variant: object = None) -> str:
    """One line naming what a seat sent down and what came back.

    Rendered through `presentation.hand_inline`, the same grouped monospace
    shape the pile and the hand already use, so a player compares like with
    like instead of translating between notations inside one message.
    """
    from . import presentation

    def cards(side: str) -> str:
        counts = {int(rank): int(n) for rank, n in (moved.get(side) or {}).items()}
        return presentation.hand_inline(counts, variant) if counts else ""

    gave, got = cards("gave"), cards("got")
    if gave and got:
        return f"\U0001f501 Taxation: you sent {gave} and received {got}."
    if gave:
        return f"\U0001f501 Taxation: you sent {gave}."
    return f"\U0001f501 Taxation: you received {got}."


def presentation_variant(record: GameRecord) -> object:
    """The variant a record's cards belong to, for rendering them.

    Local to pacing because its notices carry card text: President's ranks are an
    encoding, so a notice built without the variant named a Queen "12".
    """
    from . import presentation

    return presentation.variant_of(record.state)


def notify_taxation_settled(record: GameRecord) -> tuple[GameView, ...]:
    """One PRIVATE view per seat that exchanged cards, naming what moved.

    Nothing announced the exchange before this: a player's hand changed between
    rounds and they were never told what left or arrived, which is information
    they need to play. Reported by a human playing as Greater Dalmuti.

    Postcondition: PRIVATE and addressed to the trading seat. Which cards a
    player holds is hidden information, so a public post naming them would
    publish it to the channel -- the same reason the revolution PROMPT stays
    private while its outcome does not.
    Surface.HAND, not TURN_PROMPT: this is a statement ABOUT the seat's hand,
    not an invitation to act, and it arrives when the seat does not hold the
    turn. On TURN_PROMPT it rendered as a turn prompt and was indistinguishable
    from one -- a gate asserting that a no-revolution variant offers the seed
    holder no turn prompt caught exactly that. render_hand carries the note
    above the resulting hand, so the player sees what left, what arrived, and
    what they now hold together.
    Postcondition: a seat that exchanged nothing (a neutral middle role) gets no
    view at all, and a record with no `taxation_result` produces none. A round
    with no exchange says nothing rather than announcing an empty one.
    """
    seats = [str(player) for player in (record.state.get("seats") or ())]
    result = record.state.get("taxation_result") or {}
    views = []
    for seat_key, moved in sorted(result.items(), key=lambda kv: int(kv[0])):
        index = int(seat_key)
        if not (0 <= index < len(seats)):
            continue
        if not (moved.get("gave") or moved.get("got")):
            continue
        views.append(GameView(game_id=record.game_id,
                              game_version=record.version,
                              audience_id=seats[index],
                              surface=Surface.HAND,
                              text=_taxation_text(
                                  moved, presentation_variant(record))))
    return tuple(views)


def notify_revolution_declared(record: GameRecord,
                               greater: bool) -> tuple[GameView, ...]:
    """Emit the public announcement that a revolution was declared.

    Surface.ANNOUNCEMENT carrying its OWN text, for the reason
    `notify_auto_passed` records above: a bare BOARD refresh renders like every
    other turn's board and would tell the channel nothing happened, and the
    DEFAULT announcement text (`http_api._announcement_text`) narrates a round
    ending, which this is not. A cancelled exchange changes what every player
    expected to receive, so unlike the pending window — which stays private —
    the outcome cannot be private.

    `greater` says whether GD-024 also reversed the order. It is passed in
    rather than derived because committed state cannot tell the two apart: a
    Greater Dalmuti who declares an ordinary revolution also ends up leading.
    The text names the leader from the COMMITTED hierarchy either way, so it is
    right about who acts next in both cases.
    Postcondition: the text names only the declaring player, the new leader,
    and that taxation was cancelled — never a card, since this is a public
    surface (req~q.security~1).
    """
    seats = [str(player) for player in (record.state.get("seats") or ())]

    def _named(seat: object) -> str:
        return (str(seats[seat])  # type: ignore[index]
                if isinstance(seat, int) and 0 <= seat < len(seats)
                else f"seat {seat}")

    from .engine import game as engine_game
    declarer = _named(int(engine_game.revolution_window(record.state)
                          .get("seat", -1) or -1))
    leader = _named(record.state.get("current_seat"))
    if greater:
        # A greater revolution ALWAYS makes the declarer the leader — that is
        # what GD-024 means, and `_apply_revolution_command` sets `current_seat`
        # to the reversed head, which is the declarer's seat. So naming both
        # would print the same player twice.
        text = (f"{declarer} called a GREATER revolution. Taxation is "
                f"cancelled for this deal and the whole order is reversed — "
                f"every player swaps places with their opposite, so "
                f"{leader} leads the first trick.")
    else:
        text = (f"{declarer} called a revolution. Taxation is cancelled for "
                f"this deal; seating, roles, and who leads are unchanged. "
                f"{leader} leads.")
    return (
        GameView(game_id=record.game_id, game_version=record.version,
                 audience_id="channel", surface=Surface.ANNOUNCEMENT,
                 text=text),
    )


def notify_revolution_declined_by_default(record: GameRecord
                                          ) -> tuple[GameView, ...]:
    """Emit the public announcement that an UNANSWERED declaration window was
    resolved by the stall handler.

    req~dom.dalmuti4.stall-handling~1 requires each auto-action be announced
    publicly ("post publicly that the system acted and why", 02_logic.md), and
    req~q.security~1 forbids publishing which player was dealt both Jesters. Both
    hold together here because the text names the NEW LEADER — already public,
    it is the seat the board's "Turn:" line shows — and never the holder, never a
    card, and never a seat as the one that was owed the answer. The pause itself
    was already visible to the channel for the whole stall interval (the board
    renders `Turn: nobody`), so explaining how it ended publishes nothing the
    table could not already see; what stays private is WHO.

    Deliberately NOT emitted by `commands.route` alongside the ordinary decline:
    a HUMAN decline is silent (play simply begins, exactly as it would have if
    nobody had qualified), and announcing that one would leak that a window had
    existed and been answered. This announcement is about the SYSTEM having
    acted, which is the only new fact, so it belongs to the auto-action (D-016).

    `record` must be the COMMITTED record (post-decline, at the version actually
    persisted) for the reason `_announce_escalation` records: `ViewIntent.
    game_version` names which committed state a delivered view reflects.
    Postcondition: exactly one view for either outcome a committed auto-decline
    can produce — the headless settle (a leader is seated) or, in a
    `taxation-choice` game, the still-leaderless commit that opens the choice
    window (D-023) — and none otherwise, since a record in neither shape did
    not reach play and has nothing to announce. The window branch is why the
    leader guard alone was wrong: on an opted-in game the system's decline
    left the channel a bare board flip and no word that it had acted.
    """
    from .engine import game as engine_game

    seats = [str(player) for player in (record.state.get("seats") or ())]
    current = record.state.get("current_seat")
    if isinstance(current, int) and 0 <= current < len(seats):
        text = (f"Nobody answered the revolution declaration for this deal "
                f"before the stall threshold, so no revolution was called. "
                f"Taxation has been settled and {seats[current]} leads.")
    elif record.state.get(engine_game.TAXATION_WINDOW_KEY):
        # The decline on a `taxation-choice` game seats nobody: it opens the
        # choice window instead, so there is no leader to name — and naming
        # the owed seats would say who trades, which the board already shows,
        # so the text stays role-shaped. Still never the holder, never a card.
        text = ("Nobody answered the revolution declaration for this deal "
                "before the stall threshold, so no revolution was called. "
                "The high roles are now choosing their taxation sends.")
    else:
        return ()
    return (
        GameView(game_id=record.game_id, game_version=record.version,
                 audience_id="channel", surface=Surface.ANNOUNCEMENT,
                 text=text),
    )


def notify_public_mention(record: GameRecord,
                          seat_index: int) -> tuple[GameView, ...]:
    """The SECOND reminder's public escalation for an ordinary turn wait.

    req~dom.dalmuti4.reminders~1: reminders escalate "from a private nudge to
    a public mention only after the second interval". The mention exists for
    social pressure the private nudge could not produce, and it may only name
    a seat the channel can already see: an ordinary wait's seat is the
    board's own "Turn:" line, so naming it publishes nothing new.

    A PAUSED round gets no mention at all, one rule for every window rather
    than a per-window carve-out: a revolution window's awaited seat IS the
    hidden Jester holder (req~q.security~1 — the leak would be total), and a
    taxation window awaits several seats, none of them "the" awaited one.
    Those waits keep their private re-prompts and their stall defaults.

    Postcondition: exactly one ANNOUNCEMENT, or none when the record shows
    anything other than a seated ordinary wait on `seat_index`.
    """
    from .engine import game as engine_game

    state = record.state
    if engine_game.revolution_window_is_open(state):
        return ()
    if state.get(engine_game.TAXATION_WINDOW_KEY):
        return ()
    seats = [str(player) for player in (state.get("seats") or ())]
    if not 0 <= seat_index < len(seats):
        return ()
    if state.get("current_seat") != seat_index:
        return ()
    text = (f"Still waiting on {seats[seat_index]} to take their turn — "
            f"a second reminder has been sent.")
    return (
        GameView(game_id=record.game_id, game_version=record.version,
                 audience_id="channel", surface=Surface.ANNOUNCEMENT,
                 text=text),
    )


def notify_taxation_defaulted(record: GameRecord) -> tuple[GameView, ...]:
    """Emit the public announcement that an UNANSWERED taxation window was
    settled on the digest default by the stall handler.

    req~dom.dalmuti4.stall-handling~1 requires each auto-action be announced
    publicly ("post publicly that the system acted and why", 02_logic.md). A
    bare board refresh cannot carry this: it renders character-for-character
    identically to the board every ordinary turn posts, so the channel would
    see the paused table flip to a live one with no way to tell a scheduler
    settlement from a human `tax` finishing at the same moment. The text
    names the NEW LEADER — already public, it is what the board's "Turn:"
    line shows — and never a card, so nothing hidden is published; the
    traders' private settle notices (`notify_taxation_settled`) carry what
    moved.

    Deliberately NOT emitted by `commands.route` alongside a human-completed
    exchange: the routed path's settle is players finishing their own picks,
    and the SYSTEM having acted is the only new fact this announces — the
    same division `notify_revolution_declined_by_default` records (D-016 as
    amended by D-023).

    `record` must be the COMMITTED record, for the reason
    `_announce_escalation` records. Postcondition: exactly one view, or none
    when the record names no leader — a settle that did not reach play has
    nothing to announce.
    """
    seats = [str(player) for player in (record.state.get("seats") or ())]
    current = record.state.get("current_seat")
    if not isinstance(current, int) or not 0 <= current < len(seats):
        return ()
    text = (f"The taxation exchange went unanswered before the stall "
            f"threshold, so the system settled it on the rules' default. "
            f"{seats[current]} leads.")
    return (
        GameView(game_id=record.game_id, game_version=record.version,
                 audience_id="channel", surface=Surface.ANNOUNCEMENT,
                 text=text),
    )


def already_notified(deadline: Deadline, game_version: int) -> bool:
    """Whether this pointer move was already notified.

    Postcondition: True suppresses a duplicate notification on replay.
    """
    return deadline.game_version == game_version and deadline.reminders_sent > 0


def record_delivery_failure(record: GameRecord, seat_index: int,
                            delivered: bool) -> "AuditEvent | None":
    """Record an audit event when a turn notification could not be delivered.

    Postcondition: an AuditEvent to persist when delivery failed; None when it
    succeeded. This is req~dom.dalmuti4.notifications~1's delivery-failure
    obstacle, the "shall be recorded" half — the "re-issued on the player's
    next interaction" half is the reminder interval and the next commit, which
    re-prompt the awaited seat without needing this row.

    Takes the FACT rather than a predicate. Both delivery loops hold a
    `DeliveryResult` from the adapter they have just called, so asking a
    callback whether a freshly re-rendered notification WOULD deliver would
    classify a different delivery from the one that actually failed. The
    audience is read off the notification this seat was owed, so the row names
    the player who lost a prompt rather than the seat ordinal.

    A row here is a diagnosis, not a repair: it says a specific player's prompt
    for a specific game version never landed, which the `platform_api_failures`
    counter alone cannot — the counter advances with nothing to look up.
    """
    if delivered:
        return None
    views = notify_turn(record, seat_index)
    return AuditEvent(
        event="notification.delivery",
        game_id=record.game_id,
        actor_id=views[0].audience_id if views else f"seat {seat_index}",
        outcome="delivery_failed",
        detail={"game_version": str(record.version)},
    )


def parse_absolute(value: str) -> datetime:
    """Parse a stored ISO-8601 UTC timestamp (e.g. "2026-07-22T00:00:00Z").

    Public because this module owns that stored format and other modules read
    it: `commands.route` holds the clock as the string it stamps deadlines with
    and needs the instant for the achievements fold. One stored shape, one
    reader — a second parser elsewhere is a second place for the shape to drift.

    Absolute-time comparisons only: every deadline check in this module reads
    a stored instant and compares it against another stored/observed instant,
    never against an elapsed-tick counter (req~dom.dalmuti4.scheduler~1's
    catch-up policy depends on this).
    """
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def format_absolute(value: datetime) -> str:
    """Render a datetime back into the stored ISO-8601 UTC-Z shape.

    Public alongside its inverse: the two halves of one format belong to the
    same visibility, and a caller that may parse a stored instant may write one.
    """
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_MAX_REMINDERS = 2
"""Exactly two reminders exist — a private nudge, then a public mention — and
no third (req~dom.dalmuti4.reminders~1, D-003). This count is a fixed rule of
the policy, not a deployment knob, so it is not read from `AppConfig`."""


def reminder_due(deadline: Deadline, now: str) -> bool:
    """Whether a reminder is owed to the awaited player.

    Postcondition (idempotence): evaluating twice within one interval yields at
    most one reminder per player.
    Postcondition (monotonicity): once the awaited action is taken, no further
    reminder is owed.
    Postcondition: the second interval escalates from a private nudge to a
    public mention; there is no third.
    """
    if deadline.reminders_sent >= _MAX_REMINDERS:
        return False
    return parse_absolute(now) >= parse_absolute(deadline.reminder_due_at)


def classify_due_action(record: GameRecord, deadline: Deadline,
                        now: str) -> AutoAction:
    """Choose the least destructive documented action for a stalled game.

    Postcondition: DECLINE_REVOLUTION while GD-025a's declaration window is
    open, because the holder's answer is the only thing that can move the table
    on and not answering IS declining (GD-023); AUTO_PASS while a trick is live,
    the seat is not leading, and the table has not opted into `manual_pass`;
    ESCALATE_TO_HOST when the awaited action is a lead, because leading cannot
    be auto-played.
    Postcondition: never returns an action that plays a card of the player's
    choosing, and never returns one that TAKES a rules-optional action for a
    player (hence a decline, never a declaration).
    Postcondition: returns TAXATION_DEFAULT for a game whose `taxation_window`
    is open past the threshold. This member was unreachable for most of this
    build's life, and its own docstring said so: taxation ran HEADLESS inside
    the committing transaction, so no committed state ever awaited a choice.
    Opening an opt-in window is what makes it reachable, and it was wired in
    the same change that made a stall possible -- a pause without a deadline is
    a new way for one absent player to block the table indefinitely. The
    default applied is the digest's own (each seat's worst cards, via
    `taxation.await_returns` for any seat absent from `chosen`), so the table
    resumes on the rules' terms rather than an invented one. It used to branch
    on `state["round_state"] == "taxation"`; nothing in `src/` ever wrote a
    `round_state` key, so THAT branch could not be reached. Making it reachable
    would mean introducing an
    interactive taxation phase, which is a behaviour change and not this
    function's to invent.
    """
    # Not yet due is checked FIRST and stays first: nothing below may fire
    # before its threshold, the lobby branch included.
    if parse_absolute(now) < parse_absolute(deadline.stall_due_at):
        return AutoAction.NONE
    state = record.state
    # An OPEN lobby past its threshold expires. Checked before the trick
    # branches because an open lobby has no `trick_state` key at all, which is
    # precisely why `_escalate_to_host` could never reach the OPEN branch of
    # `lobby.host_inactive` (req~dom.dalmuti4.lobby~1's "absent host"
    # auto-cancel obstacle, must).
    #
    # ORDER IS LOAD-BEARING, and this is the SECOND time it has been: this
    # branch also has to sit ABOVE the null-seat guard below, not merely above
    # the trick branches. An open lobby's `awaiting_seat` IS its `host_seat`
    # (see `next_deadline`), and `lobby.leave` unsets `host_seat` when the host
    # departs — so for a HOSTLESS lobby the guard returned NONE and this branch
    # was unreachable for exactly the lobby that most needs it. The previous
    # reorder moved it above the trick branches and stopped there.
    #
    # Nothing here reads `awaiting_seat`: `_expire_open_lobby` takes the host
    # off the record, and `lobby.host_inactive` cancels an OPEN lobby whether
    # or not `host_seat` is already None, so the expiry path is complete
    # without a seat to name.
    if str(state.get("lobby_state", "")) == "open":
        return AutoAction.EXPIRE_LOBBY
    # GD-018's taxation window, checked ABOVE the null-seat guard because
    # SEVERAL seats owe a return and no single one is "the" awaited seat, so
    # `awaiting_seat` may legitimately be None while the round is paused. Below
    # the guard this branch would be unreachable for exactly the state it
    # exists to rescue -- the same shape of bug the lobby branch above records
    # having had twice.
    if state.get("taxation_window"):
        return AutoAction.TAXATION_DEFAULT
    # Every branch BELOW is about a seat that owes an action, so a deadline
    # with no awaited seat has nothing for them to act on. This guard belongs
    # here, guarding those branches — not at the top, guarding everything.
    if deadline.awaiting_seat is None:
        return AutoAction.NONE
    # GD-025a's declaration window, checked BEFORE the trick branches and not
    # after. `deal_next_round` stamps `trick_state == "trick_open"` and an open
    # pile on the round it pauses, so a paused round is indistinguishable from a
    # stalled LEAD to the branches below — which would escalate to the host,
    # unset `host_seat`, and CLEAR the deadline, after which nothing could ever
    # resolve the window. Escalation is for an action the system must not take;
    # this one it may.
    from .engine import game as engine_game
    if engine_game.revolution_window_is_open(state):
        return AutoAction.DECLINE_REVOLUTION
    # Otherwise the awaited action belongs to the trick cycle: leading cannot
    # be auto-played (it is a discretionary card choice), so it escalates.
    # Mid-trick is safe to pass only when the table has not opted into the
    # stronger contract that every pass remains a deliberate click.
    if state.get("trick_state") == "trick_open":
        return AutoAction.ESCALATE_TO_HOST
    if state.get("trick_state") == "trick_live":
        if state.get("manual_pass"):
            return AutoAction.NONE
        return AutoAction.AUTO_PASS
    return AutoAction.NONE


def auto_action_command(record: GameRecord, deadline: Deadline,
                        action: AutoAction) -> GameCommand:
    """Build the command that applies an auto-action.

    Postcondition: the command takes exactly the path a human action would, so
    it passes the same validation and authorization; the system never has a
    privileged back door into game state.
    Precondition: `action` is `AutoAction.AUTO_PASS` or
    `AutoAction.DECLINE_REVOLUTION` — the two auto-actions with a command-verb
    realization in `engine_game.apply_command`. `AUTO_PASS` maps to `"auto_pass"`
    (handled identically to a human `"pass"` except for the public-announcement
    marker); `DECLINE_REVOLUTION` maps to `"decline_revolution"`, which is not a
    system verb at all but the very verb a human clicks or types, so its
    auto-form is byte-for-byte the human path — `authorize`'s SEATED_PLAYER
    check, the engine's open-window and holder-seat checks, all of it.
    `TAXATION_DEFAULT` is classified by `classify_due_action` (an unanswered
    taxation window past the stall threshold, D-023) but has no command-verb
    realization — no human clicks a verb that means "settle for everyone" —
    so the scheduler applies it by direct commit in
    `_apply_taxation_default`, not through this builder; and
    `ESCALATE_TO_HOST`/`NONE` name no game-state mutation. Building a
    `GameCommand` for any of the three would have nothing legitimate to
    apply; all three raise ValueError.
    Postcondition: `args` carries a `seat` only for `AUTO_PASS`, whose engine path
    reads it. A decline names its seat the way a human decline does — not at all:
    the engine derives it from `actor_id` against the persisted roster, so a
    deadline that named the wrong seat produces a REFUSED command rather than a
    misapplied one (see `Scheduler._apply_auto_action`).
    """
    verb = {AutoAction.AUTO_PASS: "auto_pass",
            AutoAction.DECLINE_REVOLUTION: "decline_revolution"}.get(action)
    if verb is None:
        raise ValueError(
            f"auto_action_command has no command-path realization for "
            f"{action!r}: only AUTO_PASS and DECLINE_REVOLUTION apply through "
            f"engine_game's 'auto_pass' / 'decline_revolution' verbs"
        )
    seat = deadline.awaiting_seat
    if seat is None:
        raise ValueError("cannot build an auto-action command with no awaiting seat")
    seats = record.state.get("seats", [])
    actor_id = str(seats[seat]) if 0 <= seat < len(seats) else f"seat-{seat}"
    # Stable per (game_id, game_version) — D-010's idempotency-key pattern,
    # matching this workflow's own key in 02_logic.md
    # ("(game_id, game_version, 'stall')") — so a re-scan of the same version
    # (overlapping ticks, or a retry after a missed tick) produces the same
    # event_id and is absorbed by the platform/event_id receipt, never
    # double-applied.
    event_id = f"{deadline.game_id}:{deadline.game_version}:stall"
    return GameCommand(
        game_id=record.game_id,
        # pacing never touches storage (PURE lane) and so has no channel_id
        # of its own; engine_game.apply_command never reads it for pass/
        # auto_pass/decline_revolution, and the dispatching layer (Scheduler,
        # 4-2) is what actually commits through the repository, which does
        # carry it.
        channel_id="",
        actor_id=actor_id,
        verb=verb,
        args={"seat": str(seat)} if action is AutoAction.AUTO_PASS else {},
        event_id=event_id,
        platform="system",
        # The version the stall was MEASURED against. route()'s
        # stale-capability guard is what makes a scan-to-dispatch race safe:
        # a human action can advance the game after the scan read this
        # deadline, and — versionless — the stale command would reload the
        # LIVE record and could pass the same seat's brand-new turn, since
        # the receipt key and the CURRENT_SEAT check both still match. With
        # the claim, the moved table answers `stale_capability` and the
        # human commit has already replaced the deadline this work came
        # from. The route-internal no-legal-play cascade deliberately does
        # the OPPOSITE (expected_version=None): its commands are derived
        # from the version the triggering commit just created, so a claim
        # there would be stale by construction (D-022, defect 1).
        expected_version=deadline.game_version,
    )


def awaits_deadline(record: GameRecord) -> bool:
    """Whether a live game currently waits on paced player or host input."""
    from .engine import game as engine_game

    state = record.state
    return (record.status in ("lobby", "active")
            and (state.get("current_seat") is not None
                 or engine_game.revolution_window_is_open(state)
                 or bool(state.get(engine_game.TAXATION_WINDOW_KEY))
                 or str(state.get("lobby_state", "")) == "open"))


def scan_due(records: tuple[GameRecord, ...],
             deadlines: tuple[Deadline, ...], now: str) -> tuple[DueWork, ...]:
    """Select due work and version reconciliation owed at `now`.

    Postcondition: due-ness compares stored absolute deadlines against `now`,
    never a tick counter, so an outage of any length loses no due action — the
    first tick after startup processes every overdue deadline in one pass.
    Postcondition: two overlapping ticks produce one action, because dispatch
    is keyed by (game_id, game_version).

    Pure classification only: this decides, per game, WHAT is owed at `now` — an
    auto-action past the stall threshold, or a reminder before it — and never
    touches storage. `Scheduler.tick_once` performs the storage-backed dispatch
    over the returned `DueWork` (loading the deadlines this takes as an argument,
    applying auto-passes through `commands.route`, and persisting the results),
    which keeps this function trivially testable without a database.

    Config-blind, and so are the two classifiers it calls: `next_deadline`
    stamped the intervals into each row's absolute instants, so due-ness is a
    comparison of stored times and this pass never needs to know which interval
    pair a row carries — D-029's window pair or D-003's turn pair.
    """
    by_id = {d.game_id: d for d in deadlines}
    work: list[DueWork] = []
    for record in records:
        deadline = by_id.get(record.game_id)
        if deadline is None:
            continue
        if deadline.game_version != record.version:
            work.append(DueWork(record=record, deadline=deadline,
                                action=AutoAction.NONE,
                                send_reminder=False))
            continue
        action = classify_due_action(record, deadline, now)
        # A reminder and an auto-action are mutually exclusive at one instant:
        # classify_due_action returns NONE until the stall threshold passes, and
        # once it fires the (more destructive) auto-action supersedes any nudge.
        send_reminder = (action is AutoAction.NONE
                         and reminder_due(deadline, now))
        if action is AutoAction.NONE and not send_reminder:
            continue
        work.append(DueWork(record=record, deadline=deadline, action=action,
                            send_reminder=send_reminder))
    return tuple(work)


def next_deadline(record: GameRecord, now: str, config: AppConfig) -> Deadline:
    """Compute the deadline to persist after acting on a game.

    Postcondition: `reminder_due_at` and `stall_due_at` are absolute ISO-8601
    UTC instants computed as `now` plus `config.reminder_interval_hours` /
    `config.stall_threshold_hours` respectively — never elapsed-tick offsets
    (req~dom.dalmuti4.scheduler~1's catch-up policy depends on deadlines being
    stored absolute times). `reminders_sent` resets to 0: a freshly awaited
    action has had no reminder issued against it yet (monotonicity —
    req~dom.dalmuti4.reminders~1).
    Postcondition: `awaiting_seat` is the seat the game is waiting on —
    `current_seat` when a seat holds the turn, else the seat owed GD-025a's
    declaration when the round is paused at an open window, else an OPEN
    lobby's `host_seat`. That is `Deadline`'s documented three-shape contract
    for the field; deriving it HERE keeps every caller — `commands.route`'s
    create and post-commit deadline assembly, the scheduler's
    taxation-default settlement (`_apply_taxation_default`), its stale-row
    repair (`_dispatch`), and the boot reconciler
    (`app._reconcile_missing_deadlines`) — from having to know which shape
    it is looking at. The reminder bump is deliberately NOT a caller:
    `_send_reminder` advances the clocks by `replace()` on the scanned row,
    carrying `awaiting_seat` and `stall_due_at` verbatim, because a bump
    derives nothing.
    Postcondition: a round paused on an OPEN TAXATION WINDOW is paced by
    `config.taxation_reminder_interval_hours` / `taxation_stall_threshold_hours`
    instead of the turn pair (D-029). The two waits differ in kind: a turn
    waits on one player deciding which cards to spend, while a window waits on
    several who each owe a card they already hold, and until the last of them
    answers no seat at the table can act. The discriminator is
    `engine.game.taxation_window_is_open` — the same read `classify_due_action`
    branches on, so the row's threshold and the classification it later
    receives cannot disagree about which kind of wait this is. Derived here
    rather than passed in, so every caller (route's post-commit assembly, the
    scheduler's stale-row repair, the boot reconciler) gets it without
    knowing the window exists. A round whose window has SETTLED carries no
    such key and is paced as the turn it now is.
    Postcondition: an OPEN lobby's `reminder_due_at` equals its `stall_due_at`,
    which is `reminder_due`'s way of saying "no reminder before expiry". A
    reminder is a nudge to the player holding a TURN; an open lobby holds none,
    so `classify_due_action` correctly returns NONE for it until the expiry
    threshold. Computing the reminder clock unconditionally therefore made
    `scan_due` owe a reminder the classifier never owed, and `_send_reminder`
    (which guards only on `awaiting_seat is not None`, and a lobby's is
    `host_seat`) privately delivered the host a rendered turn prompt — "Your
    turn:", with no buttons — for a game that had not started. Setting the two
    equal HERE, rather than gating in `scan_due`, keeps all of a lobby's pacing
    in the one function that already knows a lobby is different.
    """
    from .engine import game as engine_game

    now_dt = parse_absolute(now)
    awaiting_seat = record.state.get("current_seat")
    if awaiting_seat is None:
        window = engine_game.revolution_window(record.state)
        if window.get("window") == "open":
            awaiting_seat = int(window["seat"])
    # An OPEN lobby awaits the HOST, not a current seat or a declaration
    # window, and its threshold is D-003's lobby_expiry_days (days, not
    # hours) — req~dom.dalmuti4.lobby~1 (must)'s inactive-host auto-cancel.
    if str(record.state.get("lobby_state", "")) == "open":
        stall_at = now_dt + timedelta(days=config.lobby_expiry_days)
        awaiting_seat = record.state.get("host_seat")
        reminder_at = stall_at
    elif engine_game.taxation_window_is_open(record.state):
        stall_at = now_dt + timedelta(
            hours=config.taxation_stall_threshold_hours)
        reminder_at = now_dt + timedelta(
            hours=config.taxation_reminder_interval_hours)
    else:
        stall_at = now_dt + timedelta(hours=config.stall_threshold_hours)
        reminder_at = now_dt + timedelta(hours=config.reminder_interval_hours)
    return Deadline(
        game_id=record.game_id,
        game_version=record.version,
        awaiting_seat=awaiting_seat,  # type: ignore[arg-type]
        reminder_due_at=format_absolute(reminder_at),
        stall_due_at=format_absolute(stall_at),
        reminders_sent=0,
    )


class Scheduler:
    """The in-process periodic tick. One per process, owned by the app.

    A `threading.Event` plus a daemon loop — deliberately not a cron or a
    priority queue (YAGNI). Due-ness lives in the durable `deadlines` table, so
    the tick is a stateless scan: it owns no schedule of its own that a restart
    could lose.
    """

    def __init__(self, config: AppConfig,
                 repo: "Repository | None" = None,
                 reminder_sink: "Callable[[GameRecord, int], None] | None" = None,
                 view_sink: "Callable[[tuple, str], None] | None" = None) -> None:
        """Hold configuration, the repository, and the optional output sinks.

        `repo` is optional so the composition root can pass the constructed
        repository while a test may lean on the process-wide repository bound
        into `commands` instead (resolved lazily in `tick_once`).

        `reminder_sink` is invoked once per owed reminder with (record, seat);
        the composition root wires it to render + deliver a turn prompt to the
        awaited player. None (a test, or a headless scan) just advances the
        deadline clock without delivering.

        `view_sink` is invoked with (views, channel_id) for output a TICK
        caused — an auto-pass announcement, a host escalation. Without it the
        Dispatch these produce is discarded and the table is never told.
        """
        self.config = config
        self.repo = repo
        self.reminder_sink = reminder_sink
        self.view_sink = view_sink
        self.running = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_error: BaseException | None = None

    def _repository(self) -> "Repository":
        """The repository the tick reads and commits through — the one passed at
        construction, else the process-wide one bound into `commands`."""
        if self.repo is not None:
            return self.repo
        # Local import: `commands` imports this module at module scope, so an
        # import here at module scope would be a circular import at boot. Every
        # reach into `commands` from this module is function-local for that
        # reason, which is what keeps the dependency one-directional at import
        # time while still letting the tick dispatch through the router.
        from . import commands
        return commands._require_repository()

    def start(self) -> None:
        """Begin ticking on the configured interval.

        Postcondition: launches a single daemon thread that scans immediately
        (the catch-up pass — every deadline overdue at startup is processed in
        one tick) and then every `scheduler_tick_seconds`. Idempotent: a second
        `start` while already running is a no-op. Daemon so a stalled tick can
        never by itself keep the process alive past SIGTERM; `stop` still joins
        it for an orderly shutdown.
        """
        if self.running:
            return
        self._stop.clear()
        self.running = True
        self._thread = threading.Thread(
            target=self._loop, name="dalmuti4-scheduler", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        # Local import: `commands` imports this module at module scope, so an
        # import here at module scope would be a circular import at boot.
        from . import commands
        while not self._stop.is_set():
            try:
                self.tick_once(commands._now_iso())
            except Exception as exc:  # one bad tick must not kill the scheduler
                # The deadline stays in place (the saga's compensation), so the
                # next tick retries; record the fault for debuggability.
                self._last_error = exc
            # Interruptible wait: `stop` sets the event and wakes this at once,
            # so SIGTERM never blocks for a whole interval.
            self._stop.wait(self.config.scheduler_tick_seconds)

    def stop(self, timeout_seconds: float) -> bool:
        """Stop ticking and wait for an in-flight tick to finish.

        Postcondition: returns False if the tick did not finish within
        `timeout_seconds`, which the shutdown path logs rather than hanging on
        (delegated to req~rt.disposability~1). Idempotent, so shutdown may call
        it unconditionally.
        """
        self._stop.set()
        thread = self._thread
        alive = False
        if thread is not None:
            thread.join(timeout=timeout_seconds)
            alive = thread.is_alive()
        self.running = False
        return not alive

    def tick_once(self, now: str) -> tuple[DueWork, ...]:
        """Run exactly one tick. Exposed so tests need no timers.

        Loads due or version-mismatched games and their stored deadlines,
        classifies the work with pure `scan_due`, then dispatches each item:
        an auto-pass or an unanswered-window decline through `commands.route`
        (both idempotent via
        the stall event_id's receipt), a host escalation via a direct host-unset
        commit, or a reminder bump. Returns the classified `DueWork` so a test
        can assert what the tick decided.
        """
        repo = self._repository()
        records = repo.games_with_due_deadlines(now)
        deadlines = tuple(
            d for d in (repo.load_deadline(r.game_id) for r in records)
            if d is not None
        )
        work = scan_due(records, deadlines, now)
        from . import telemetry
        # Games owed a REMINDER. These are normally pre-threshold waits; a
        # manual-pass table is the deliberate exception because its stalled
        # mid-trick seat remains human-owned and may consume the final reminder
        # instead of an auto-action. The counter names the owed work directly.
        telemetry.observe_games_awaiting_reminder(
            sum(1 for w in work if w.send_reminder))
        for item in work:
            # Per-item isolation: one due item's transient fault (a stale-
            # deadline repair read, a routed action's own reads) delays that
            # item alone — its deadline stays in place for the next tick —
            # and never aborts the tick's remaining work.
            try:
                self._dispatch(item, repo, now)
            except Exception as exc:
                self._last_error = exc
        return work

    _ROUTED_ACTIONS = (AutoAction.AUTO_PASS, AutoAction.DECLINE_REVOLUTION)
    """The auto-actions applied by ROUTING a command, rather than by a direct
    commit (`ESCALATE_TO_HOST`) or by another saga (`TAXATION_DEFAULT`). Exactly
    the set `auto_action_command` builds a command for."""

    def _repair_stale_deadline_pair(self, work: DueWork,
                                    repo: "Repository", now: str) -> bool:
        """When the scanned pair disagrees on version, decide it and repair.

        Returns True when this tick must act on nothing further for the pair
        (the row was repaired or cleared), False when the caller should fall
        through to the action dispatch.

        The paired halves disagree. Which side is stale decides
        everything, and only a FRESH read can tell: when the live game
        confirms the record (same version, still live), the row is a
        persisted trailing-legacy shape no current write path produces
        — acting on it would classify from clocks measured against a
        turn that no longer exists (a direct commit unsetting host
        controls prematurely), route a command whose version claim is
        refused every tick forever (a stalled game's protection dead
        until a human commits), or nudge the stale seat. Repair it from
        the live record behind a version predicate — a racing commit's
        fused row wins — and act on nothing this tick. When the fresh
        read DISAGREES with the record (the scan snapshot is the stale
        side, the row possibly the newer — repairing would rewrite a
        fresher row BACKWARD), fall through instead: the routed guards
        and the direct commits' own optimistic locks absorb a stale
        record safely, and the next tick scans truth. Cross-GAME pairs
        (a dead game's zombie row against its channel's successor)
        never enter here and keep their pinned route-level
        game_mismatch defence.
        """
        if not (work.deadline.game_id == work.record.game_id
                and work.deadline.game_version != work.record.version):
            return False
        loader = getattr(repo, "load_game", None)
        live = loader(work.record.game_id) if loader is not None else None
        if (live is not None and live.status in ("lobby", "active")
                and live.version == work.record.version):
            if awaits_deadline(live):
                repairer = getattr(repo, "replace_stale_deadline", None)
                if repairer is not None:
                    repairer(work.deadline.game_version,
                             next_deadline(live, now, self.config))
            else:
                clearer = getattr(repo, "clear_deadline_if_version", None)
                if clearer is not None:
                    clearer(live.game_id, work.deadline.game_version)
            return True
        return False

    def _dispatch(self, work: DueWork, repo: "Repository", now: str) -> None:
        if self._repair_stale_deadline_pair(work, repo, now):
            return
        if work.action in self._ROUTED_ACTIONS:
            self._apply_auto_action(work, repo, now)
        elif work.action is AutoAction.ESCALATE_TO_HOST:
            self._escalate_to_host(work, repo, now)
        elif work.action is AutoAction.EXPIRE_LOBBY:
            self._expire_open_lobby(work, repo)
        elif work.action is AutoAction.TAXATION_DEFAULT:
            self._apply_taxation_default(work, repo, now)
        if work.send_reminder:
            self._send_reminder(work, repo)

    def _apply_auto_action(self, work: DueWork, repo: "Repository",
                           now: str) -> None:
        """Apply a routed auto-action through the ordinary command path.

        Serves both routed actions — a stalled seat's auto-pass and an unanswered
        declaration window's decline — because the body never needed to know
        which: `auto_action_command` chooses the verb and the args, and
        everything after it is the same. The synthetic command carries the game's
        channel (the record itself has none) so `commands.route` loads and commits
        it exactly as a human action would. Idempotent: the stall event_id already
        has a receipt after the first apply, so a re-scan (overlapping ticks, or a
        retry after a missed tick) replays the recorded outcome and applies
        nothing. route() also writes the NEXT deadline in the same commit, so
        pacing continues.

        Nothing here mutates state — not `revolution`, not `hands`, not
        `current_seat`. That is the whole point: a deadline naming a seat other
        than the window's holder produces a command the ENGINE refuses, not a
        deal settled on the wrong player's behalf. The refusal is audited by
        `route()` and the deadline stays in place for the next tick (the saga's
        compensation), so a misaddressed auto-action is visible rather than
        destructive.
        """
        # Local import: `commands` imports this module at module scope, so an
        # import here at module scope would be a circular import at boot. This
        # is the re-entry the declared `pacing -> commands` edge names.
        from . import commands

        channel = repo.channel_of(work.record.game_id)
        if channel is None:
            return  # the game vanished between scan and dispatch; nothing to do
        command = replace(
            auto_action_command(work.record, work.deadline, work.action),
            channel_id=channel,
        )
        dispatch = commands.route(command, now=now)
        if self.view_sink is None or not dispatch.views:
            # No views at all means the route applied nothing (a denial, an
            # engine refusal, or the receipt short-circuit replaying an earlier
            # apply), so there is also nothing to announce.
            return
        # The auto-action just moved the table: its views carry the next seat's
        # prompt and, at a round boundary, the public announcement. Discarding
        # them is why a stalled seat was passed for in silence.
        views = dispatch.views
        if work.action is AutoAction.DECLINE_REVOLUTION:
            # route() stays SILENT for a decline (a human's is not announced), so
            # the "announce that the SYSTEM acted" step of this saga is added
            # here, against the record the decline actually committed.
            committed = repo.load_by_channel(channel)
            if committed is not None:
                views = views + notify_revolution_declined_by_default(committed)
        try:
            self.view_sink(views, channel)
        except Exception as exc:  # delivery must never kill the tick
            self._last_error = exc

    def _escalate_to_host(self, work: DueWork, repo: "Repository",
                          now: str) -> None:
        """Hand a stalled lead to the host: unset host_seat so any seated player
        may claim the controls, then stop scanning this game.

        A lead cannot be auto-played (it is a discretionary card choice), so
        instead of acting for the player the scheduler applies the lobby's
        `host_inactive` started-branch — the documented host-unset transition
        (02_logic.md) — via a direct version-checked commit. Idempotent across
        overlapping ticks: the version check lets exactly one commit win; the
        loser's VersionConflict is absorbed. The deadline is then cleared so the
        game is not re-escalated every tick — a human (the reclaimed host)
        resolves the stalled lead. `_announce_escalation` fires ONLY on the
        branch that actually commits a host-controls change — the already-
        unset branch below has nothing new to tell the table, so it stays
        silent (that is what makes `notify_host_escalated`'s "fires exactly
        once per escalation" postcondition true rather than aspirational).

        The seated host loses the controls on THIS commit, so it is the one
        path `host_losses` can fire on — the fold reads the PRE-state, where
        `host_seat` still names them, and the commit rides
        `commit_turn_with_stats` so the badge claim lands in the same
        transaction (the route path's discipline, same as
        `_apply_taxation_default`).
        """
        from . import achievements, telemetry
        from .engine import lobby
        from .store import EventReceipt, VersionConflict

        record = work.record
        state = dict(record.state)
        status = lobby.LobbyStatus(
            state=lobby.LobbyState(str(state.get("lobby_state", "started"))),
            variant=Variant(str(state.get("variant"))),
            channel_id="",
            seats=tuple(state.get("seats", ())),  # type: ignore[arg-type]
            host_seat=state.get("host_seat"),  # type: ignore[arg-type]
            round_limit=state.get("round_limit"),  # type: ignore[arg-type]
        )
        new_host_seat = lobby.host_inactive(status).status.host_seat
        if new_host_seat == state.get("host_seat"):
            # Host controls are already claimable (host_seat already unset), so
            # no escalation happens on THIS tick — nothing is committed and
            # nothing new is announced. Stop re-escalating this game by
            # removing THE ROW THE SCAN READ, never whatever row the game
            # holds by now: a commit landing between the scan and this clear
            # folds a fresh row for a turn that is genuinely awaited, and an
            # unpredicated delete would take it too — leaving a live game
            # invisible to every later tick until a human commit or a
            # restart's reconciler.
            self._clear_scanned_deadline(work, repo)
            return
        state["host_seat"] = new_host_seat
        new_record = GameRecord(record.game_id, record.version, record.variant,
                                record.status, state)
        receipt = EventReceipt(
            "system", f"{record.game_id}:{work.deadline.game_version}:stall",
            record.game_id, "escalated", "")
        audit = AuditEvent("stall.escalated", record.game_id, "system",
                           "escalated_to_host",
                           {"seat": str(work.deadline.awaiting_seat)})
        deltas: tuple = ()
        try:
            deltas = achievements.fold(
                verb="escalate_host", actor_id="system",
                pre_state=record.state, post_state=new_record.state,
                committed_status=new_record.status,
                round_over=False, game_complete=False,
                declared_revolution=False, greater_revolution=False,
                auto_passed=False, exchange_settled=False, play=None,
                now=parse_absolute(now))
        except Exception as exc:  # badge faults degrade, never fail the escalate
            telemetry.log_event("achievements.fold_failed", {
                "game_id": record.game_id, "actor_id": "system",
                "verb": "escalate_host",
                "error": f"{type(exc).__name__}: {exc}"})
        commit_with_stats = getattr(repo, "commit_turn_with_stats", None)
        claimed: dict = {}
        try:
            if deltas and commit_with_stats is not None:
                committed, claimed = commit_with_stats(
                    new_record, record.version, receipt, (audit,),
                    deadline=None, play=None, deltas=deltas)
            else:
                committed = repo.commit_turn(new_record, record.version,
                                             receipt, (audit,))
        except VersionConflict:
            return  # a concurrent tick already escalated; no double-apply
        # The same predicated clear as the early branch, for the narrower
        # window: a play can land after the winning host-unset commit (which
        # folds no deadline) and before this line, folding its own fresh row.
        self._clear_scanned_deadline(work, repo)
        # Announce from the COMMITTED record (version N+1), not the pre-commit
        # `record` (version N): the announced `game_version` must match the
        # version actually persisted, which is what `ViewIntent.game_version`'s
        # own contract (contracts.py) depends on — it names which committed
        # state a delivered view reflects, not the state the caller happened
        # to be holding before the commit went through.
        self._announce_escalation(committed, repo, claimed)

    def _announce_escalation(self, record: "GameRecord", repo: "Repository",
                             claimed: "dict | None" = None) -> None:
        """Tell the channel the host controls became claimable, and re-issue
        the stalled lead's own prompt.

        A stalled lead cannot be auto-played (it is a discretionary card
        choice), so escalation is the outcome the table needs told. `record`
        must be the COMMITTED record (post host-unset, at the version that was
        actually persisted) — see the call site's note.

        Badges the escalation claimed announce privately, exactly as a routed
        commit's do — `host_losses` folding into the escalate is what makes
        The Absentee Landlord earnable, and the earner is told (D-030's
        best-effort notice).

        The lead's re-prompt rides the same delivery. This commit is the one
        version bump that moves the table while the lead still holds the turn
        without going through `commands.route`, whose view assembly re-prompts
        the current seat after every commit; without a re-prompt here the
        lead's stored prompt row sits one version behind the table, and the
        typed answer they eventually give keys its in-place retirement on the
        version the command loads — a mismatch that leaves the spent prompt
        unretired. The fresh prompt also carries live controls to the player
        the table has been waiting on, which is the help escalation exists
        to give.
        """
        from . import commands
        views = notify_host_escalated(record)
        current = record.state.get("current_seat")
        if current is not None and record.status == "active":
            views = views + notify_turn(record, int(current))
        if claimed:
            views = views + commands._unlock_notices(record, claimed)
        self._deliver(views, record, repo)

    def _clear_scanned_deadline(self, work: DueWork,
                                repo: "Repository") -> None:
        """Remove the deadline row THIS work item was classified from.

        Predicated on the scanned row's version (`clear_deadline_if_version`)
        so a fresh row a racing commit folded survives — the same discipline
        every other scan-built deadline write carries. Falls back to the
        unpredicated clear only for a repository double that predates the
        guarded method.
        """
        guarded = getattr(repo, "clear_deadline_if_version", None)
        if guarded is not None:
            guarded(work.record.game_id, work.deadline.game_version)
        else:
            repo.clear_deadline(work.record.game_id)

    def _deliver(self, views: tuple[GameView, ...], record: "GameRecord",
                repo: "Repository") -> None:
        """Push a tick-produced announcement to the configured sink, best-effort.

        The shared shape behind every announcement the scheduler makes off its
        own bat (as opposed to through `commands.route`'s own view assembly):
        look up the game's channel, no-op when there is no sink configured or
        no channel to find, and swallow (recording the fault) rather than let
        a delivery exception kill the tick. Extracted from
        `_announce_escalation` and `_expire_open_lobby`, which were
        line-for-line identical in this shape — a future change here (a
        metric, different exception handling) now lands once instead of
        having to be kept in lockstep by hand across both call sites.
        `record` must be the COMMITTED record, for the reason each caller's
        own docstring gives.
        """
        if self.view_sink is None:
            return
        channel = repo.channel_of(record.game_id)
        if channel is None:
            return
        try:
            self.view_sink(views, channel)
        except Exception as exc:
            self._last_error = exc

    def _apply_taxation_default(self, work: DueWork, repo: "Repository",
                                now: str) -> None:
        """Settle an unanswered taxation window on the digest's own terms.

        A paused exchange is a new way for one absent player to stop the whole
        table, and the revolution window already has this protection. Every
        seat that DID choose keeps its picks; every seat that did not takes the
        digest default (its worst cards, via `taxation.await_returns`), so the
        round resumes on the rules' terms rather than an invented one.

        Not routed as a command: there is no verb a human clicks that means
        "settle for everyone", so `auto_action_command` builds nothing for this
        and it commits directly, the way the lobby expiry does. Idempotent
        across overlapping ticks by the same version check -- exactly one
        commit wins and the loser's VersionConflict is absorbed.

        The settle opens play (`settle_taxation` seats the new leader), so the
        commit must leave the game paced and the table told, exactly as the
        routed `tax` path's finalization does: the next deadline rides inside
        `commit_turn`'s transaction, and the leader's prompt, the per-seat
        settlement notices, and the board go out through the view sink. A
        cleared deadline here would be an exit from pacing entirely --
        `games_with_due_deadlines` JOINs `deadlines`, so a game without a row
        is never scanned again.

        The settle-error branch also leaves the existing deadline in place:
        that row is the only pointer any future scan has to the still-open
        window, so deleting it would make the safety net remove itself on the
        exact input it exists for. Each later tick retries (and logs) until a
        human `tax` heals the state or the settle stops raising.
        """
        from . import telemetry
        from .engine import game as engine_game
        from .store import EventReceipt, VersionConflict

        record = work.record
        picked = {int(seat): {int(rank): int(count) for rank, count in cards.items()}
                  for seat, cards in (record.state.get("taxation_chosen") or {}).items()}
        try:
            settled = engine_game.settle_taxation(dict(record.state),
                                                  chosen=picked)
        except Exception as exc:  # a corrupt window must not wedge the tick
            telemetry.log_event("scheduler.taxation_default_error",
                                {"game_id": record.game_id, "error": str(exc)})
            return
        new_record = GameRecord(record.game_id, record.version, record.variant,
                                record.status, settled)
        projected = GameRecord(record.game_id, record.version + 1,
                               record.variant, record.status, settled)
        deadline = next_deadline(projected, now, self.config)
        receipt = EventReceipt(
            "system", f"{record.game_id}:{work.deadline.game_version}:taxdefault",
            record.game_id, "taxed", "")
        audit = AuditEvent("taxation.defaulted", record.game_id, "system",
                           "auto_settled",
                           {"seats": ",".join(sorted(
                               str(s) for s in (record.state.get(
                                   "taxation_window") or {})))})
        # The settle is a committed card exchange, so its badge facts fold in
        # the SAME transaction — the route path's discipline
        # (`_commit_turn_and_badges`), not a bare commit that leaves
        # tax_received/tax_paid/strongest_taxed uncounted (codex F47-03).
        # The settle is the SYSTEM's, so the verb is not "tax" — and the
        # chooser badge still credits every seat that DID hand-pick: the fold
        # reads the pre-state `taxation_chosen` map, so a partial-pick window
        # credits its pickers and a fully defaulted window credits nobody
        # (the counting rule the fold's pins name).
        from . import achievements, commands
        deltas: tuple = ()
        try:
            deltas = achievements.fold(
                verb="taxation_default", actor_id="system",
                pre_state=record.state, post_state=settled,
                committed_status=new_record.status,
                round_over=False, game_complete=False,
                declared_revolution=False, greater_revolution=False,
                auto_passed=False, exchange_settled=True, play=None,
                now=parse_absolute(now))
        except Exception as exc:  # badge faults degrade, never fail the settle
            telemetry.log_event("achievements.fold_failed", {
                "game_id": record.game_id, "actor_id": "system",
                "verb": "taxation_default",
                "error": f"{type(exc).__name__}: {exc}"})
        commit_with_stats = getattr(repo, "commit_turn_with_stats", None)
        try:
            if deltas and commit_with_stats is not None:
                committed, claimed = commit_with_stats(
                    new_record, record.version, receipt, (audit,),
                    deadline=deadline, play=None, deltas=deltas)
            else:
                committed = repo.commit_turn(new_record, record.version,
                                             receipt, (audit,),
                                             deadline=deadline)
                claimed = {}
        except VersionConflict:
            return
        # A settle chosen for the seats that never chose is "a move made for
        # someone who did not make it" — the counter's own inclusion rule.
        telemetry.increment("auto_actions_taken")
        views: tuple[GameView, ...] = ()
        current = committed.state.get("current_seat")
        if current is not None:
            views = notify_turn(committed, int(current))
        views = views + notify_taxation_settled(committed)
        # The SYSTEM acted: every auto-action is announced publicly
        # (req~dom.dalmuti4.stall-handling~1), and the board refresh below
        # cannot carry it — it renders identically to every ordinary turn's
        # board.
        views = views + notify_taxation_defaulted(committed)
        # Badges the settle claimed announce privately, exactly as a routed
        # settle's do — the fold wrote them, so the earners are told.
        views = views + commands._unlock_notices(committed, claimed)
        views = views + (GameView(game_id=committed.game_id,
                                  game_version=committed.version,
                                  audience_id="channel",
                                  surface=Surface.BOARD),)
        self._deliver(views, committed, repo)

    def _expire_open_lobby(self, work: DueWork, repo: "Repository") -> None:
        """Auto-cancel an open lobby whose host went inactive past D-003's
        threshold, then announce it.

        `_escalate_to_host` wrote back only `host_seat`, so even had it reached
        the OPEN branch the cancellation would not have persisted. Idempotent
        across overlapping ticks by the same version check: exactly one commit
        wins, the loser's VersionConflict is absorbed.
        """
        from .engine import lobby
        from .store import EventReceipt, VersionConflict

        record = work.record
        state = dict(record.state)
        status = lobby.LobbyStatus(
            state=lobby.LobbyState(str(state.get("lobby_state", "open"))),
            variant=Variant(str(state.get("variant"))),
            channel_id="",
            seats=tuple(state.get("seats", ())),  # type: ignore[arg-type]
            host_seat=state.get("host_seat"),  # type: ignore[arg-type]
            round_limit=state.get("round_limit"),  # type: ignore[arg-type]
        )
        after = lobby.host_inactive(status).status
        if after.state is not lobby.LobbyState.CANCELLED:
            # This branch never reaches `commit_turn` below, so no version
            # guard stands between the scan and this clear -- remove THE ROW
            # THE SCAN READ, never whatever row the game holds by now, the
            # same discipline `_escalate_to_host`'s identical no-op branch
            # already carries (see its comment).
            self._clear_scanned_deadline(work, repo)
            return
        state["lobby_state"] = after.state.value
        state["host_seat"] = after.host_seat
        new_record = GameRecord(record.game_id, record.version, record.variant,
                                "cancelled", state)
        receipt = EventReceipt(
            "system", f"{record.game_id}:{work.deadline.game_version}:expiry",
            record.game_id, "expired", "")
        audit = AuditEvent("lobby.expired", record.game_id, "system",
                           "auto_cancelled", {"threshold_days": "configured"})
        try:
            committed = repo.commit_turn(new_record, record.version, receipt,
                                         (audit,))
        except VersionConflict:
            return
        repo.clear_deadline(record.game_id)
        # Announce from the COMMITTED record (version N+1), not the pre-commit
        # `record` (version N), for the same reason `_escalate_to_host` does:
        # the announced `game_version` must match the version actually
        # persisted (`ViewIntent.game_version`'s own contract).
        self._deliver(notify_lobby_expired(committed), committed, repo)

    def _bumped_reminder_deadline(self, work: DueWork) -> Deadline:
        """The reminder row one slot further along the ladder.

        One interval of the wait this row describes, which for a paused
        exchange is the window's (D-029). Bumping a window row by the TURN
        interval would put its next nudge at or past the window's own
        threshold, where `classify_due_action`'s settlement supersedes the
        reminder — so a window would get exactly one nudge however long it
        sat. The key is inlined as this module's other window reads are, but
        `next_deadline` stamps the row through
        `engine.game.taxation_window_is_open` over the same key: renaming it
        has to reach both, and only that function would fail loudly.
        """
        deadline = work.deadline
        interval = (self.config.taxation_reminder_interval_hours
                    if work.record.state.get("taxation_window")
                    else self.config.reminder_interval_hours)
        bumped: Deadline = replace(
            deadline,
            reminders_sent=deadline.reminders_sent + 1,
            reminder_due_at=format_absolute(
                parse_absolute(deadline.reminder_due_at)
                + timedelta(hours=interval)),
        )
        return bumped

    def _escalate_second_reminder(self, work: DueWork, record: GameRecord,
                                  loader, repo: "Repository") -> None:
        """Deliver the SECOND reminder's public mention, re-validated live.

        The SECOND reminder escalates publicly
        (req~dom.dalmuti4.reminders~1) — the emitter refuses paused
        rounds itself, so a window wait stays private. At the default
        cadence an ordinary table never reaches this line: the second
        slot coincides with the stall threshold, where the auto-action's
        own public announcement supersedes the reminder (D-027). A
        manual-pass table is the deliberate exception: its stalled
        mid-trick seat consumes this final reminder instead, then stays
        parked with no further DueWork.

        The seat is RE-VALIDATED from the live table: the sink above
        may have discarded the reminder because the awaited seat
        committed mid-race, and a mention posted from the pre-race
        record would name a taken turn as still waiting — and claim a
        second reminder was sent when the sink discarded it. The
        mention fires only while the table still awaits that seat AT
        THE VERSION THE REMINDER DESCRIBED: a same-seat commit — under
        auto-pass the awaited seat plays, wins the trick, and leads
        again, so the turn cycles back to the same seat — leaves both
        `current_seat` and `status` unchanged while the version moves,
        and the seat check alone would fire the mention for a turn the
        seat just took. The version comparison closes every commit
        shape in one condition.
        """
        deadline = work.deadline
        mention_record = record
        if loader is not None:
            # Never raises: a fault here fails open to the reload record
            # (an accepted one-read-old residual) rather than aborting
            # the tick's remaining work items.
            try:
                live_mention = loader(deadline.game_id)
            except Exception:
                live_mention = None
            if live_mention is not None:
                mention_record = live_mention
        still_awaiting = (
            mention_record.status == "active"
            and mention_record.state.get("current_seat")
            == deadline.awaiting_seat
            and mention_record.version == record.version)
        if still_awaiting:
            self._deliver(
                notify_public_mention(mention_record,
                                      deadline.awaiting_seat),
                mention_record, repo)

    def _send_reminder(self, work: DueWork, repo: "Repository") -> None:
        """Advance the reminder clock and deliver the nudge to the awaited player.

        The durable effect (bump reminders_sent, push reminder_due_at one interval
        on) keeps `reminder_due` monotone so a second tick within the interval
        owes nothing. Delivery to the player goes through the injected
        `reminder_sink` (the composition root renders + posts a turn prompt);
        it is best-effort and never raises into the tick loop
        (req~dom.dalmuti4.reminders~1).

        The bump is built from the deadline the SCAN read, which a turn
        committed since may have superseded — so it goes through
        `repo.bump_reminder`, whose UPDATE is guarded on `game_version` and on
        `reminders_sent` continuity (an exclusive slot claim), and NOT through
        `upsert_deadline`, which would replace the fresh row wholesale. When
        the guard reports no write, the deadline this reminder describes is
        over or another claimer took the slot: the sink is skipped too,
        because nudging a player about a turn that has already moved on is
        worse than saying nothing.

        After a WINNING bump the game is reloaded and every delivery leg
        renders from the LIVE record — and is skipped entirely when the game
        has moved past the scanned version or left `active`. The bump's guard
        closes the race BEFORE it; this closes the window AFTER it: a commit
        by exactly the awaited seat can land between the bump and the
        platform call, and a prompt rendered from the scan snapshot would
        sign the old version into every button — dead controls, the same
        never-deliver-stale contract `_deliver_views_for_channel` applies to
        queued prompts. The consumed slot stays consumed either way; the
        advancing commit prompts the seat it awaits itself."""
        deadline = work.deadline
        bumped = self._bumped_reminder_deadline(work)
        if not repo.bump_reminder(bumped):
            return
        record = work.record
        loader = getattr(repo, "load_game", None)
        if loader is not None:
            # A transient load fault treats THIS reminder as skipped rather
            # than raising: the bump already consumed the slot, and a raise
            # would abort the tick's remaining work items too.
            try:
                live = loader(deadline.game_id)
            except Exception:
                live = None
            if live is None or live.version != work.record.version \
                    or live.status != "active":
                return
            record = live
        if self.reminder_sink is not None and deadline.awaiting_seat is not None:
            try:
                self.reminder_sink(record, deadline.awaiting_seat)
            except Exception as exc:  # a delivery fault must not kill the tick
                self._last_error = exc
        elif record.state.get("taxation_window"):
            # A taxation window awaits SEVERAL seats and no single one, so its
            # deadline carries `awaiting_seat=None` and the single-seat sink
            # above cannot serve it. Each still-owing seat gets its private
            # picker re-issued instead (D-027: window waits keep their
            # private re-prompts). Before this branch the bump consumed the
            # reminder slot while delivering nothing — an absent chooser got
            # the initial prompt and then silence until the default settled.
            self._deliver(notify_taxation_owed(record), record, repo)
        if deadline.reminders_sent == 1 and deadline.awaiting_seat is not None:
            self._escalate_second_reminder(work, record, loader, repo)


def resume_after_restart(records: tuple[GameRecord, ...],
                         now: str) -> tuple[GameRecord, ...]:
    """Games needing a re-issued prompt after a restart.

    Postcondition: a game whose turn prompt was never delivered is re-prompted
    at startup or on the next inbound event touching it (req~q.reliability~1).

    Durable-state corollary: pacing deadlines live in the `deadlines` table, so a
    restart loses no schedule — the scheduler's first tick catches every overdue
    deadline up in one pass. This function only names the active games still
    awaiting a turn (a live current seat), which are exactly the ones whose turn
    prompt should be re-issued on boot; `now` is accepted for signature symmetry
    with the rest of the pacing surface and to leave room for a future
    freshness cutoff without another contract change.

    UNWIRED BY DESIGN, on the same terms as `record_delivery_failure`: nothing
    in `src/` calls this, and `app.build_app` starts the scheduler without a
    boot-time reissue pass. It names the games that WOULD be re-prompted; it
    does not re-prompt them. The healing that does happen in production is the
    reminder interval and the next commit — see `record_delivery_failure`.
    """
    _ = now
    return tuple(
        r for r in records
        if r.status == "active" and r.state.get("current_seat") is not None
    )
