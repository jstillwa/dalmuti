"""The engine facade: the only surface the command layer calls.

# oft: impl -> req~q.functional-suitability~1
# oft: impl -> req~q.rules-fidelity~1

This module is the seam req~q.maintainability~1 protects: it imports no storage
and no platform SDK, takes a GameCommand plus the current state, and returns a
new state plus the events it produced. Persistence is the caller's job, which is
what keeps the engine pure and independently testable.
"""

from __future__ import annotations

from dataclasses import dataclass
from random import Random
from typing import TYPE_CHECKING

from ..contracts import GameCommand, PlayProposal, Variant
from .validation import Rejection

if TYPE_CHECKING:
    # Annotation-only: `lobby` is imported at call time like every other
    # engine-internal module here, keeping the import graph acyclic.
    from .lobby import LobbyOutcome, LobbyStatus
    from .trick import TrickOutcome, TrickStatus


@dataclass(frozen=True)
class EngineResult:
    """What applying one command produced.

    `state` is the new game state; when `rejection` is set, `state` is the
    unmodified input state — a refused command never half-applies.

    Carries NO audit tuple. It used to, and nothing ever read it: `commands.route`
    builds every persisted AuditEvent itself, from the command and the loaded
    record. The dead field was actively misleading — it was a SECOND audit
    vocabulary (`play_rejected` where route writes `play.rejected`) whose
    `game_id` was blank for every platform command, since both adapters
    construct commands with `game_id=""` and only route() knows the real id. A
    future caller wiring it up would have written malformed rows under names no
    query looks for.
    """

    state: dict[str, object]
    rejection: Rejection | None
    announcements: tuple[str, ...]


def _turn_announcements(outcome: "TrickOutcome", seat: int,
                        new_state: dict[str, object]) -> list[str]:
    """The marker strings `commands.route` reads back for its views.

    A marker string in `announcements` is the only channel that survives the
    state -> dict round trip, so each delivered view (a go-out, an auto-pass,
    a trick boundary) keys on one of these substrings. `trick_ended` fires
    identically whether the trick reopens for a next lead or the round ends
    in the same step, so the "who leads next" marker must branch on
    `status.state` first - never announce a leading seat when there is none.
    """
    from . import round as round_module
    from .trick import TrickState

    announcements: list[str] = []
    if outcome.seat_went_out is not None:
        announcements.append(f"seat {outcome.seat_went_out} went out")
    if outcome.auto_passed:
        announcements.append(f"seat {seat} auto-passed")
    if outcome.trick_ended:
        if outcome.status.state is TrickState.TRICK_OPEN:
            announcements.append(
                f"trick ended; seat {outcome.status.current_seat} leads next")
        elif outcome.status.state is TrickState.ROUND_DONE:
            if new_state.get(ROUND_LIFECYCLE_KEY) == round_module.RoundState.COMPLETE.value:
                announcements.append("the round is over")
    return announcements


def _apply_turn_verb(command: GameCommand, variant: Variant,
                     status: "TrickStatus",
                     hands: dict) -> tuple[int, "TrickOutcome"]:
    """The acting seat index and the trick outcome for a play/pass/auto_pass.

    Raises exactly what `apply_command` has always propagated to the router:
    ValueError for malformed pass arguments (`proposal_from_command`'s own
    ValueError for a malformed play needs no wrapping here), and TypeError
    for a state whose `hands` is not str-keyed — the documented contract the
    store's JSON round trip guarantees.
    """
    from .trick import apply_auto_pass, apply_pass, apply_play

    if command.verb == "play":
        proposal = proposal_from_command(command, variant)
        if hands and not all(isinstance(k, str) for k in hands):
            raise TypeError(
                "state['hands'] must be str-keyed (seat index and rank both "
                "stringified, per this function's documented contract); got "
                f"non-string key(s): {sorted(hands.keys(), key=str)!r}"
            )
        hand = {int(k): v for k, v in
                dict(hands.get(str(proposal.seat_index), {})).items()}
        return proposal.seat_index, apply_play(status, proposal, hand)
    try:
        seat = int(command.args["seat"])
    except (KeyError, ValueError) as exc:
        raise ValueError(
            f"malformed {command.verb} arguments") from exc
    return seat, (apply_pass(status, seat) if command.verb == "pass"
                  else apply_auto_pass(status, seat))


def _effective_lesser_roles(state: dict[str, object], seat_count: int) -> bool:
    """Whether lesser/vice roles are enabled for this table.

    Defaults to False for <= 5 players, and True for >= 6 players, unless
    explicitly configured on the lobby state.
    """
    val = state.get("lesser_roles")
    if val is not None:
        return bool(val)
    return seat_count >= 6


def _fold_completed_round(state: dict[str, object], outcome: "TrickOutcome",
                           new_state: dict[str, object]) -> None:
    """Fold a newly-completed round into `standings`, exactly once.

    Correction 3 (D-010, rfi.md R-004): gating on `outcome.status.state is
    ROUND_DONE` alone is not enough - `apply_auto_pass` absorbs a stale
    stall timer firing after the round already ended by returning the
    *unchanged*, already-ROUND_DONE status with `rejection=None` and
    `trick_ended=False` (see TrickOutcome's docstring), and that outcome
    would otherwise sail past the rejection early-return upstream and
    re-fold the same round again. `trick_ended` closes that hole: it is
    True only when *this* call is what closed out the round. `apply_play`
    is the only function that ever produces `ROUND_DONE`, and every later
    play, pass, or auto_pass against that same, now-`ROUND_DONE` status is
    rejected before this fold - so it can fire at most once per round, the
    same state-guard shape that fixed `lobby.start_game`'s re-entrancy
    bug.
    """
    from . import round as round_module
    from .roles import Standing, update_standings

    seat_players = {i: str(p) for i, p in
                    enumerate(state.get("seats", []))}  # type: ignore[arg-type]
    prior = tuple(
        Standing(player_id=str(s["player_id"]),
                 rounds_played=int(s["rounds_played"]),
                 finishes=tuple(int(f) for f in s["finishes"]),
                 points=int(s["points"]))
        for s in (state.get("standings") or ()))  # type: ignore[union-attr]
    completed = round_module.round_over(
        round_module.RoundStatus(
            state=round_module.RoundState.PLAYING,
            round_number=int(state.get("round_number", 1) or 1),
            variant=Variant(str(state["variant"])),
            hierarchy=tuple(str(entry) for entry in _hierarchy_of(state)),
            finish_order=(),
        ),
        tuple(int(s) for s in outcome.status.finish_order))
    new_state[ROUND_LIFECYCLE_KEY] = completed.state.value
    # House rule, stamped by `deal_new_game` and carried by
    # `deal_next_round`: a peon who climbed into a Dalmuti seat this
    # round scores a bonus on top of the GD-048 award. Round one has
    # empty starting roles (D-013), so nobody can climb it; a game in
    # flight when the rule shipped carries no flag and keeps base
    # scoring. The climbs themselves are named on the state for the
    # round-end announcement, which reads the ADVANCED committed state
    # where this round's starting roles are already gone.
    seats = list(state.get("seats") or ())
    lesser_roles = _effective_lesser_roles(state, len(seats))
    updated = update_standings(prior, completed.finish_order, seat_players,
                               starting_roles=_bonus_roles(state),
                               lesser_roles=lesser_roles)
    climbs = _climbs_payload(state, completed.finish_order,
                             Variant(str(state["variant"])), seat_players)
    if climbs is not None:
        new_state["climbs"] = climbs
    new_state["standings"] = [
        {"player_id": s.player_id, "rounds_played": s.rounds_played,
         "finishes": list(s.finishes), "points": s.points}
        for s in updated]


def _trick_status_of(state: dict[str, object]) -> "TrickStatus":
    """The persisted flat trick fields back as the trick machine's status.

    Precondition: `state` carries the play path's keys, as every dealt state
    does; absent keys degrade to a fresh open table rather than raising — the
    same tolerance `apply_command` has always applied to a hand-built state.
    """
    from .trick import TrickState, TrickStatus
    from .validation import Pile

    pile_state = dict(state.get("pile") or {})
    return TrickStatus(
        state=TrickState(str(state.get("trick_state", "trick_open"))),
        current_seat=state.get("current_seat"),  # type: ignore[arg-type]
        pile=Pile(is_open=bool(pile_state.get("is_open", True)),
                  rank=int(pile_state.get("rank", 0)),
                  count=int(pile_state.get("count", 0)),
                  played_by_seat=int(pile_state.get("played_by_seat", -1))),
        consecutive_passes=int(state.get("consecutive_passes", 0)),
        seats_holding_cards=tuple(state.get("seats_holding_cards", ())),
        last_seat_to_play=state.get("last_seat_to_play"),  # type: ignore[arg-type]
        finish_order=tuple(state.get("finish_order", ())),
        turn_order=tuple(int(s) for s in state.get("turn_order", ())),
    )


def apply_command(state: dict[str, object],
                  command: GameCommand) -> EngineResult:
    """Apply one player command to game state.

    Precondition: `command` is authenticated and schema-valid; the engine
    re-checks authorization against game state but trusts `actor_id`
    (delegated to req~sec.authn~1).
    Note: `state["hands"]` is `str`-keyed (seat index as a JSON-object key),
    never `int`-keyed; this function converts `TrickOutcome.hand_after_play`'s
    `int` keys to match before writing them back.
    Postcondition: either the state advances by exactly one legal transition,
    or `rejection` is set and the state is returned byte-identical.
    Postcondition: every rejection carries either the digest clause it
    violated or, for an engine-level rejection with no digest counterpart
    (this function's own unsupported-verb rejection, matching how
    REJECTION_CLAUSES falls back for `out_of_turn`), the requirement token it
    cites instead (delegated to req~q.rules-fidelity~1).
    Postcondition: an accepted `play` writes the played seat's hand from
    `TrickOutcome.hand_after_play` — the single source of truth trick.py
    already computed cards (and wilds) removed from — never re-derived from
    the proposal; a pass, an auto_pass, or a rejection write no hand at all,
    so a seat can never be charged for cards twice by a replayed command.
    Postcondition: `trick_ended` alone never decides the "who leads next"
    announcement — this function branches on `outcome.status.state` first,
    because `trick_ended` fires identically whether the trick reopens
    (`TRICK_OPEN`, a real next seat) or the round ends in the same step
    (`ROUND_DONE`, no next seat at all).
    Postcondition: a round that has already been folded into `standings`
    cannot be folded in again through this function — every play, pass, or
    auto_pass against an already-`ROUND_DONE` state is rejected by trick.py
    before this function ever reaches the standings update, and the update
    itself only ever runs on the one accepted `apply_play` outcome whose
    `trick_ended` is True and whose resulting state is `ROUND_DONE` (D-010,
    rfi.md R-004).
    """
    from .trick import TrickState

    # GD-025a orders the declaration BEFORE taxation, so no card may be played
    # while a window is still open. `current_seat` is None for such a state, so
    # the router's CURRENT_SEAT check already refuses a play or pass; this is
    # the engine saying the same thing in its own right, so a caller reaching
    # the facade directly cannot play through an unresolved exchange either.
    if (command.verb in ("play", "pass", "auto_pass")
            and revolution_window_is_open(state)):
        return EngineResult(state, Rejection(
            "the table is waiting for a revolution declaration; no cards may "
            "be played until this deal's exchange is settled", "GD-025a"), ())

    variant = Variant(str(state["variant"]))
    hands = dict(state.get("hands") or {})

    if command.verb == "tax":
        # Taxation branch (GD-018): the high roles' free choice of which cards
        # to send down. Like the revolution and lobby branches it returns
        # before the trick-outcome serialization -- a taxation pick resolves
        # the DEAL's exchange and plays no cards.
        return _apply_taxation_command(state, command)
    elif command.verb in ("declare_revolution", "decline_revolution"):
        # Revolution branch (req~dom.dalmuti4.revolution~1): the answer to
        # GD-023's optional declaration. Like the lobby branch below it returns
        # before the trick-outcome serialization, because a declaration resolves
        # the DEAL's taxation question and plays no cards.
        return _apply_revolution_command(state, command)
    elif command.verb in ("join", "leave", "start", "cancel", "claim_host",
                          "config"):
        # Lobby-verb branch (req~dom.dalmuti4.lobby~1): dispatch the pre-game
        # roster verbs to the lobby state machine. This returns before the
        # trick-outcome serialization below, so a lobby verb never touches the
        # play/pass code path. Only an OPEN lobby accepts these verbs; a
        # started or already-playing state (which carries no "open"
        # lobby_state) is refused sensibly rather than KeyError-ing on the
        # reconstruction below.
        return _apply_lobby_command(state, command)
    elif command.verb not in ("play", "pass", "auto_pass"):
        return EngineResult(state, Rejection(
            f"unsupported verb {command.verb!r}",
            "req~dom.dalmuti4.command-router~1"), ())

    status = _trick_status_of(state)
    seat, outcome = _apply_turn_verb(command, variant, status, hands)

    if outcome.rejection is not None:
        return EngineResult(state, outcome.rejection, ())

    new_state = dict(state)
    new_state["trick_state"] = outcome.status.state.value
    new_state["current_seat"] = outcome.status.current_seat
    new_state["consecutive_passes"] = outcome.status.consecutive_passes
    # Monotonic within a round, so the play log has a stable order that does
    # not depend on wall-clock time or on row insertion order. Reached only
    # for an ACCEPTED play or pass (the rejection early-return above and the
    # lobby/revolution branches above that both return before this point), so
    # it advances for exactly the two verbs that produce a play-log row and
    # for nothing else.
    new_state["play_sequence"] = int(state.get("play_sequence", 0) or 0) + 1
    # Where each seat last acted VOLUNTARILY, so the next prompt can show only
    # what THAT seat missed. Keyed by str because that is how every seat-indexed
    # map survives the JSON round trip into the store.
    #
    # An auto_pass deliberately does NOT advance it. The seat did not act — the
    # table acted for it — so the auto-pass is news the player has not seen.
    # Bumping the watermark here would set it to the auto-pass's own sequence,
    # and the next prompt would ask for plays strictly AFTER it: the one player
    # who needs to know they were skipped is the only one never told. That
    # would hollow out the summary that makes auto-pass safe in the first place.
    seen = dict(state.get("seat_last_sequence") or {})
    if command.verb != "auto_pass":
        seen[str(seat)] = new_state["play_sequence"]
    new_state["seat_last_sequence"] = seen
    new_state["seats_holding_cards"] = list(outcome.status.seats_holding_cards)
    new_state["last_seat_to_play"] = outcome.status.last_seat_to_play
    new_state["finish_order"] = list(outcome.status.finish_order)
    new_state["pile"] = {
        "is_open": outcome.status.pile.is_open,
        "rank": outcome.status.pile.rank,
        "count": outcome.status.pile.count,
        "played_by_seat": outcome.status.pile.played_by_seat,
    }

    # Correction 1 (D-010's sibling bug class): TrickOutcome carries the
    # post-play hand; write it, and only it. `None` means "nothing moved" -
    # a pass, an auto_pass, and a rejection all leave `hand_after_play` unset
    # - so this branch must never run for them, and must never re-derive a
    # removal from `proposal` itself (that would be a second source of
    # truth, exactly what shipped broken before: the same seat replaying the
    # same cards indefinitely because nothing ever touched `hands`).
    if outcome.hand_after_play is not None:
        new_hands = dict(hands)
        new_hands[str(seat)] = {str(rank): count for rank, count in
                                outcome.hand_after_play.items()}
        new_state["hands"] = new_hands

    if outcome.trick_ended and outcome.status.state is TrickState.ROUND_DONE:
        _fold_completed_round(state, outcome, new_state)

    announcements = _turn_announcements(outcome, seat, new_state)

    return EngineResult(new_state, None, tuple(announcements))


def _bonus_roles(state: dict[str, object]) -> tuple[object, ...] | None:
    """The starting roles to score climb bonuses from, or None when the game
    does not play with the rule — a state minted before it shipped carries no
    `climb_bonus` flag, and round one's empty hierarchy (D-013) gives nobody
    a peon seat to climb out of."""
    if not state.get("climb_bonus"):
        return None
    return _persisted_roles(state) or None


def _climbs_payload(state: dict[str, object],
                    finish_order: tuple[int, ...],
                    variant: Variant,
                    seat_players: dict[int, str]) -> list[dict[str, object]] | None:
    """The round's peon-to-Dalmuti climbs as the persisted payload the
    round-end announcement names, or None when `_bonus_roles` finds none.

    An EMPTY list is a round where the rule applies and nobody climbed; the
    announcement renders no lines for it. The `to_role` each climber landed
    comes from the next round's own role assignment, so the announcement
    names the seat the way the hierarchy actually turned out.
    """
    starting_roles = _bonus_roles(state)
    if starting_roles is None:
        return None
    from .roles import assign_roles, climb_bonuses
    from .variants import resolve

    seats = list(state.get("seats") or ())
    lesser_roles = _effective_lesser_roles(state, len(seats))
    next_roles = assign_roles(variant, finish_order,
                              resolve(variant.value).role_names,
                              lesser_roles=lesser_roles)
    next_by_seat = {role.seat_index: role.role_name for role in next_roles}
    return [{"player": seat_players[climb.seat_index],
             "from_role": climb.from_role,
             "to_role": next_by_seat.get(climb.seat_index, ""),
             "points": climb.points}
            for climb in climb_bonuses(starting_roles,  # type: ignore[arg-type]
                                       finish_order,
                                       lesser_roles=lesser_roles)]


def proposal_from_command(command: GameCommand,
                          variant: Variant) -> PlayProposal:
    """Parse a play command's arguments into a validated proposal shape.

    Postcondition: raises ValueError on arguments outside the variant's rank
    or count domain, before any game state is touched.
    """
    from .deck import build_deck

    try:
        seat = int(command.args["seat"])
    except (KeyError, ValueError) as exc:
        raise ValueError("malformed play arguments: no seat") from exc
    try:
        rank = int(command.args["rank"])
    except (KeyError, ValueError) as exc:
        # Names the offending token rather than embedding the args dict: the
        # message is player-visible, and the dict is internal state.
        raise ValueError(f"malformed play arguments: "
                         f"{command.args.get('rank')!r} is not a rank "
                         f"this game deals") from exc
    try:
        count = int(command.args["count"])
        wilds = int(command.args.get("wilds", 0))
    except (KeyError, ValueError) as exc:
        bad = "count" if not str(command.args.get("count", "")).isdecimal() \
            else "wilds"
        noun = "count" if bad == "count" else "wild count"
        raise ValueError(f"malformed play arguments: "
                         f"{command.args.get(bad)!r} is not a {noun} "
                         f"this game deals") from exc
    if rank not in build_deck(variant):
        raise ValueError(f"rank {rank} is not in the {variant.value} deck")
    if count < 1 or wilds < 0:
        raise ValueError(f"invalid card counts: count={count} wilds={wilds}")
    return PlayProposal(variant=variant, seat_index=seat, rank=rank,
                        count=count, wilds=wilds)


def public_projection(state: dict[str, object]) -> dict[str, object]:
    """Reduce full game state to what any channel member may see.

    Postcondition: contains card counts per seat but no card identities, and no
    pile contents beyond the current winning play — this is the only state the
    public renderer is allowed to read (delegated to req~q.security~1).
    Postcondition: carries `roles` (the persisted per-seat hierarchy stamped by
    `advance_to_next_round`), `round_number` and `round_limit`, because
    req~ux.presentation~1 requires the board to show "seat order WITH ROLES"
    and to be readable without reference to earlier messages — and the private
    turn prompt, built from this same projection, states how far along the game
    is ("round 2 of 3"). The limit is public by construction: a player chose it
    when they created the game, in the channel. The two behaviour flags
    (`manual_pass`, `taxation_choice`) are projected for the same reason —
    they were chosen in the channel, a settings change is publicly announced,
    and `status`/`config` read them off this projection to render the
    settings line. `standings` is projected because the cumulative points it
    carries are derived entirely from publicly-announced finish orders (every
    round boundary announces the new hierarchy, and the full standings table is
    posted at game end); projecting scores leaks nothing. A role name is public
    by construction — the hierarchy is announced to the whole channel at every
    round boundary — so projecting it leaks nothing. All three degrade to
    absent/empty for a lobby, for round one (which has no hierarchy, D-013, and
    no completed rounds), and for a game whose persisted state predates these
    fields; the renderer must handle that rather than assume any is present.
    """
    hands = dict(state.get("hands") or {})
    standings: list[dict[str, object]] = []
    for s in (state.get("standings") or ()):
        if not isinstance(s, dict):
            continue
        try:
            player_id = str(s["player_id"])
            points = int(s["points"])
            standings.append({"player_id": player_id, "points": points})
        except (KeyError, TypeError, ValueError):
            continue
    return {
        "variant": state.get("variant"),
        "seats": list(state.get("seats", [])),
        "current_seat": state.get("current_seat"),
        "pile": dict(state.get("pile") or {}),
        "finish_order": list(state.get("finish_order", [])),
        "cards_remaining": {seat: sum(dict(hand).values())
                            for seat, hand in hands.items()},
        "roles": [dict(role) for role in (state.get("roles") or ())
                  if isinstance(role, dict)],
        "standings": standings,
        "round_number": state.get("round_number"),
        "round_limit": state.get("round_limit"),
        "manual_pass": bool(state.get("manual_pass")),
        "taxation_choice": bool(state.get("taxation_choice")),
        "turn_order": [int(s) for s in (state.get("turn_order") or [])],
        "lesser_roles": state.get("lesser_roles"),
    }


def open_new_lobby(channel_id: str, creator_id: str, variant: Variant,
                   round_limit: int | None,
                   manual_pass: bool = False,
                   taxation_choice: bool = False,
                   lesser_roles: bool | None = None) -> dict[str, object]:
    """Serialize a freshly opened lobby into the flat state dict route() persists.

    Wraps `lobby.open_lobby(..., active_game_exists=False)`: the caller (route())
    enforces the one-active-game-per-channel rule *before* calling here, so this
    always opens (delegated to req~dom.dalmuti4.lobby~1). The creator is seated
    at index 0 and is the host.

    `manual_pass` keeps every pass a deliberate click. Default False — auto-pass
    removes a non-decision, and the information it leaks (an instant pass proves
    the seat held no legal play, where a manual pass stays ambiguous between
    "couldn't" and "chose not to") is modest against the pacing win in async
    play. A table that cares can turn it off, per GAME rather than per
    deployment, because it is a property of a table like the round limit.

    Postcondition: returns {"variant", "seats"=[creator_id], "host_seat"=0,
    "round_limit", "manual_pass", "lobby_state"="open"} — the initial persisted
    lobby state. `manual_pass` is coerced to a real bool here rather than stored
    as whatever the adapter parsed, because the auto-pass gate reads it with a
    plain truthiness check and a surviving string "False" would read as True.
    """
    from . import lobby

    outcome = lobby.open_lobby(channel_id, creator_id, variant, round_limit,
                               active_game_exists=False)
    status = outcome.status
    return {
        "variant": variant.value,
        "seats": list(status.seats),
        "host_seat": status.host_seat,
        "round_limit": round_limit,
        "manual_pass": bool(manual_pass),
        "taxation_choice": bool(taxation_choice),
        "lesser_roles": lesser_roles if lesser_roles is None else bool(lesser_roles),
        "lobby_state": status.state.value,
    }


def _apply_taxation_command(state: dict[str, object],
                            command: GameCommand) -> "EngineResult":
    """Apply one `tax` pick: a high seat naming ONE card to send down.

    GD-018 gives the high roles a free choice of which cards to return, where
    the Peon's surrender is forced. This is that choice, taken one card at a
    time until the seat's owed count is met.

    One card per press rather than a combination picker: the Greater Dalmuti
    owes 2 from a 13-card hand, so enumerating every legal PAIR is a
    combinatorial explosion of buttons where enumerating each distinct rank is
    at most twelve, and it reuses the rank-picker interaction the turn prompt
    already uses.

    Postcondition: nothing is applied to any hand until the LAST owed card
    arrives. Picks accumulate in `TAXATION_CHOSEN_KEY`, so a half-made choice
    is never a half-applied exchange and a seat that stops halfway leaves every
    hand exactly as dealt.
    Postcondition: when the last owed card lands, the window empties and the
    exchange settles in this same result, so the round never rests in a
    half-chosen state that a later load would have to interpret.
    Postcondition: three refusals, each leaving state byte-identical -- no
    window open, a seat that owes nothing, and a card the seat does not hold
    (counting cards already picked, so one card cannot be sent twice). The last
    two are what keep the exchange conserved: sending an unheld card would
    create cards, and an uninvited seat sending any would destroy them.
    """
    from .deck import rank_label

    window = {str(k): int(v) for k, v in (state.get(TAXATION_WINDOW_KEY) or {}).items()}
    if not window:
        return EngineResult(state, Rejection(
            "no taxation choice is open; the exchange for this round is "
            "already settled", "GD-017"), ())
    try:
        seat = int(command.args["seat"])
    except (KeyError, ValueError) as exc:
        raise ValueError("malformed tax arguments: no seat") from exc
    try:
        rank = int(command.args["rank"])
    except (KeyError, ValueError) as exc:
        # Names the offending token rather than embedding the args dict: the
        # message is player-visible, and the dict is internal state.
        raise ValueError(f"malformed tax arguments: "
                         f"{command.args.get('rank')!r} is not a rank "
                         f"this game deals") from exc

    owed = window.get(str(seat), 0)
    if owed <= 0:
        return EngineResult(state, Rejection(
            "your role sends no cards down this round", "GD-019"), ())

    hand = {int(r): int(n) for r, n
            in dict((state.get("hands") or {}).get(str(seat), {})).items()}
    picked_all = {str(k): dict(v) for k, v
                  in (state.get(TAXATION_CHOSEN_KEY) or {}).items()}
    picked = {int(r): int(n) for r, n in picked_all.get(str(seat), {}).items()}
    if hand.get(rank, 0) - picked.get(rank, 0) <= 0:
        # Named the way the card is named on the surface the seat pressed:
        # this refusal answers a specific card, and answering "rank 15" a
        # player who clicked `2` describes a card they do not have.
        return EngineResult(state, Rejection(
            f"you do not hold another rank "
            f"{rank_label(Variant(str(state['variant'])), rank)} to send down",
            "GD-018"), ())

    picked[rank] = picked.get(rank, 0) + 1
    picked_all[str(seat)] = {str(r): n for r, n in picked.items()}
    remaining = owed - 1
    if remaining > 0:
        window[str(seat)] = remaining
    else:
        window.pop(str(seat), None)

    new_state = {**state, TAXATION_WINDOW_KEY: window,
                 TAXATION_CHOSEN_KEY: picked_all}
    if window:
        return EngineResult(new_state, None, ())

    chosen = {int(s): {int(r): int(n) for r, n in m.items()}
              for s, m in picked_all.items()}
    return EngineResult(settle_taxation(new_state, chosen=chosen), None,
                        ("The exchange is settled; play opens.",))


_LOBBY_CLAUSE = "req~dom.dalmuti4.lobby~1"
"""The citation id every lobby-verb rejection carries — one definition, so a
renamed requirement cannot leave a stale copy behind in one branch."""


def _lobby_status_of(state: dict[str, object],
                     command: GameCommand) -> "LobbyStatus | None":
    """The flat state's lobby fields back as the lobby machine's status.

    None when `lobby_state` names no member of the machine's enum: `cancel`
    may run on a non-open state, but only when a real lobby_state exists to
    reconstruct the machine from. A stateless dict (e.g. a raw play-only
    state with no lobby_state) has no lobby to cancel and the caller refuses
    rather than raising on an unrecognized LobbyState value.
    """
    from . import lobby

    try:
        machine_state = lobby.LobbyState(str(state.get("lobby_state")))
    except ValueError:
        return None
    return lobby.LobbyStatus(
        state=machine_state,
        variant=Variant(str(state["variant"])),
        channel_id=command.channel_id,
        seats=tuple(state["seats"]),  # type: ignore[arg-type]
        host_seat=state.get("host_seat"),  # type: ignore[arg-type]
        round_limit=state.get("round_limit"),  # type: ignore[arg-type]
    )


def _dispatch_lobby_verb(state: dict[str, object], command: GameCommand,
                         status: "LobbyStatus"
                         ) -> tuple["LobbyOutcome", dict[str, object] | None]:
    """Route one lobby verb to the lobby state machine, plus config's patch.

    Returns the machine's outcome and, for `config` alone, the flat-state
    patch the caller writes on acceptance (see `_apply_config_setting`).
    Every verb reaching here is one the router routes; the trailing else is
    `cancel`.
    """
    from . import lobby, variants

    ruleset = variants.resolve(str(state["variant"]))
    if command.verb == "join":
        return lobby.join(status, command.actor_id,
                          ruleset.max_players), None
    if command.verb == "leave":
        return lobby.leave(status, command.actor_id), None
    if command.verb == "start":
        return lobby.start_game(status, command.actor_id,
                                ruleset.min_players), None
    if command.verb == "claim_host":
        return lobby.claim_host(status, command.actor_id), None
    if command.verb == "config":
        return _apply_config_setting(status, command)
    return lobby.cancel(status, command.actor_id), None  # cancel


def _apply_lobby_command(state: dict[str, object],
                         command: GameCommand) -> EngineResult:
    """Dispatch a pre-game roster verb (join/leave/start/cancel/claim_host) to
    the lobby state machine and serialize the outcome back into the flat state
    dict.

    # oft: impl -> req~dom.dalmuti4.lobby~1

    Precondition: `command.verb` is one of join/leave/start/cancel/claim_host.
    Postcondition: join/leave/start are honored only against an OPEN lobby;
    against a started or already-playing state each is refused with an
    explanatory rejection, and the state is returned unchanged.
    Postcondition: `cancel`, unlike the roster verbs, is honored against a
    STARTED/active game as well as an open lobby — cancelling a game in progress
    is a legitimate host/abandonment action, and is the only routed recovery for
    an active game whose host was unset by escalation (a channel would otherwise
    wedge forever). `cancel` against a genuinely stateless dict (no recognizable
    `lobby_state`) is still refused rather than crashing. `lobby.cancel` already
    accepts any non-cancelled LobbyStatus, so the started case flows through it
    unchanged and marks `lobby_state`="cancelled".
    Postcondition: a refused lobby event returns the input `state` object
    unchanged with the lobby machine's denial as the rejection reason; an
    accepted one returns a new state dict with `seats`, `host_seat`, and
    `lobby_state` updated and every other key preserved.
    Postcondition: a successful `start` marks `lobby_state`="started" and
    announces the game start, but does NOT deal — dealing needs an injected RNG
    and is `deal_new_game`'s job, which route() calls next.
    Postcondition: a successful `claim_host` sets `host_seat` to the claimant
    and announces the takeover (02_logic.md's two `claim_host` transitions under
    `dom.dalmuti4.lobby`), the same way `start`
    announces the game start — `route()` turns either announcement string into
    a delivered Surface.ANNOUNCEMENT, since neither transition is visible on
    the board alone.
    """

    lobby_state = state.get("lobby_state")
    # join/leave/start require an OPEN lobby. `cancel` and `claim_host` do NOT:
    # a host (or, when the host is absent, any seated player) may cancel a
    # started/active game, and succession exists precisely FOR a started game
    # whose host went absent (req~dom.dalmuti4.lobby~1's "absent host" obstacle).
    if command.verb not in ("cancel", "claim_host") and lobby_state != "open":
        reason = ("the game has already started" if lobby_state == "started"
                  else "there is no open lobby for this command")
        return EngineResult(
            state, Rejection(reason, _LOBBY_CLAUSE), ())

    status = _lobby_status_of(state, command)
    if status is None:
        return EngineResult(
            state, Rejection("there is no open lobby for this command",
                             _LOBBY_CLAUSE), ())
    outcome, config_patch = _dispatch_lobby_verb(state, command, status)

    if outcome.denial is not None:
        return EngineResult(
            state, Rejection(outcome.denial, _LOBBY_CLAUSE), ())

    new_state = dict(state)
    new_state["seats"] = list(outcome.status.seats)
    new_state["host_seat"] = outcome.status.host_seat
    new_state["lobby_state"] = outcome.status.state.value
    # `round_limit` rides on the LobbyStatus, so a `config rounds <n>` flows
    # through the same single write-back the roster fields use. Writing it
    # unconditionally is a no-op for every other verb: their status carries
    # the round_limit the state already holds.
    new_state["round_limit"] = outcome.status.round_limit
    if config_patch is not None:
        new_state.update(config_patch)
    # EngineResult field order is (state, rejection, announcements): the start
    # announcement is the 3rd argument. `host_claimed` gets the same
    # treatment as `game_started` — a marker string in `announcements` is the
    # only channel that survives the state -> dict round trip, so
    # `commands.route` reads it back the same way it already reads
    # "the game is starting" (Finding 1, req~dom.dalmuti4.lobby~1).
    lobby_announcements: tuple[str, ...]
    if outcome.game_started:
        lobby_announcements = ("the game is starting",)
    elif outcome.host_claimed:
        lobby_announcements = ("host controls were claimed",)
    elif outcome.settings_changed:
        lobby_announcements = ("game settings were changed",)
    else:
        lobby_announcements = ()
    return EngineResult(new_state, None, lobby_announcements)


def _apply_config_setting(
        status: "LobbyStatus", command: GameCommand,
        ) -> tuple["LobbyOutcome", dict[str, object] | None]:
    """Parse and validate one `config <setting> <value>`, and apply its
    host/OPEN-lobby authorization through `lobby.update_settings`.

    Returns the lobby outcome plus the flat-state patch the CALLER writes on
    acceptance: `rounds` flows through `LobbyStatus.round_limit` (the lobby
    machine's own field), while the two boolean flags live only in the flat
    state dict and are handed back as a patch rather than widening
    `LobbyStatus` for two keys no other event reads.

    Value validation lives HERE, before the host check, so a player who may
    not change settings learns the grammar's own refusal rather than the
    authorization one — a bad `on`/`off` value is a typo whatever the actor's
    role.
    """
    from . import lobby

    tokens = str(command.args.get("text", "")).split()
    if len(tokens) != 2:
        return lobby.LobbyOutcome(
            status, "config takes exactly one setting and one value, like "
                    "`config rounds 6`", False), None
    setting, value = tokens
    if setting == "rounds":
        try:
            rounds = int(value)
        except ValueError:
            return lobby.LobbyOutcome(
                status, f"rounds needs a number (got {value!r})", False), None
        if rounds < 1:
            return lobby.LobbyOutcome(
                status, "rounds must be at least 1", False), None
        return lobby.update_settings(status, command.actor_id, rounds), None
    if setting in ("manual-pass", "taxation-choice", "lesser-roles"):
        if value not in ("on", "off"):
            return lobby.LobbyOutcome(
                status, f"{setting} needs `on` or `off` (got {value!r})",
                False), None
        outcome = lobby.update_settings(status, command.actor_id,
                                        status.round_limit)
        if outcome.denial is not None:
            return outcome, None
        if setting == "manual-pass":
            key = "manual_pass"
        elif setting == "taxation-choice":
            key = "taxation_choice"
        else:
            key = "lesser_roles"
        return outcome, {key: value == "on"}
    return lobby.LobbyOutcome(
        status, "unknown setting; try rounds, manual-pass, taxation-choice, lesser-roles",
        False), None


def _apply_revolution_command(state: dict[str, object],
                              command: GameCommand) -> EngineResult:
    """Answer GD-023's optional declaration for the seat this deal's window
    names, and serialize the outcome back into the flat state dict.

    # oft: impl -> req~dom.dalmuti4.revolution~1

    Precondition: `command.verb` is `declare_revolution` or
    `decline_revolution`; the router has already established the actor holds a
    seat (`Role.SEATED_PLAYER`). Holding a seat is not enough — the state
    machine additionally requires an OPEN window naming that exact seat, the
    same division of labour `claim_host` documents.

    Postcondition (GD-025a): refused unless the window is open. Once taxation
    has begun (`settle_taxation` wrote `"declined"`) or a declaration has
    already been made (`"declared"`), the deal is settled and the same verb
    from the same holder is refused — "declining is final for that deal (no
    declaring after seeing tax cards)". This is why the decline is RECORDED
    rather than left as an absence: the refusal has to be able to point at a
    fact.
    Postcondition (GD-023): a declaration cancels taxation for the deal
    outright — `settle_taxation` is never called, so no card moves between any
    Peon and any Dalmuti — and opens play. `hierarchy[0]` leads (GD-026).
    Postcondition (GD-024): when the declarer is specifically the Greater Peon,
    `round.apply_revolution` reverses the whole order and the persisted `roles`
    are RE-DERIVED from the reversed order through `roles.assign_roles`, so the
    role names, hierarchy ranks, and tax figures the board renders all move
    with it rather than being hand-edited. `current_seat` becomes the reversed
    head — the player who was the Greater Peon — which is GD-026's parenthetical
    verbatim ("After a greater revolution, this is the player who was the
    Greater Peon before the reversal"). Reversing the hierarchy tuple alone
    would NOT have moved the leader: `current_seat` is the only field
    production reads to decide who acts.
    Postcondition: a declination leaves the deal exactly where it would have
    been without a qualifying hand at all (GD-017 — mandatory, not declinable),
    which is `advance_to_next_round`'s two-branch answer, not one of them: an
    ordinary game hands the deal straight to `settle_taxation`, and a
    `taxation_choice` game opens GD-018's choice window instead and settles
    later, on the last `tax` pick. The declaration window pauses the deal
    BEFORE `advance_to_next_round` reaches that fork (it returns early on an
    open window), so the decline is the only place the choice can still be
    offered.
    Postcondition: a declination that settles ANNOUNCES it — "the exchange is
    settled" is the marker `commands.route` reads back to deliver each trader's
    settle notice, and the exchange is invisible without it. A declination that
    opens the choice window announces nothing, because nothing has settled yet.
    Postcondition: the declarer is identified to `apply_revolution` by SEAT
    INDEX, stringified, because that is what this state's hierarchy holds —
    `roles.seat_order_for_round` returns seat indices and `current_seat` is one.
    Both sides of that function's Greater-Peon comparison are built here, in one
    place, from the same persisted `roles`, so they cannot be of different kinds.
    """
    from . import roles as roles_module
    from . import round as round_module
    from . import variants

    window = revolution_window(state)
    if window.get("window") != "open":
        return EngineResult(state, Rejection(
            "the revolution declaration window for this deal is closed; a "
            "revolution is declared right after the deal and before taxation, "
            "and declining is final", "GD-025a"), ())
    seats = list(state.get("seats") or ())
    if command.actor_id not in seats:
        return EngineResult(state, Rejection(
            "only a seated player may answer a revolution declaration",
            "req~sec.access-control~1"), ())
    seat = seats.index(command.actor_id)
    if str(seat) != window.get("seat"):
        return EngineResult(state, Rejection(
            "you were not dealt both Jesters, so this revolution is not yours "
            "to call", "GD-023"), ())
    hierarchy = _hierarchy_of(state)
    if not hierarchy:
        # No hierarchy means no exchange to cancel and no order to reverse, so
        # neither answer has anything to apply. Unreachable from
        # `deal_next_round` (which stamps `roles` from the finishing order that
        # ended the previous round), and refused rather than improvised.
        return EngineResult(state, Rejection(
            "this deal has no hierarchy, so there is no taxation to cancel",
            "GD-023"), ())

    if command.verb == "decline_revolution":
        owed = (_taxation_returns_owed(state)
                if state.get("taxation_choice") else {})
        if owed:
            # The deal paused for the DECLARATION before the CHOICE window
            # could open: `advance_to_next_round` returns early on an open
            # declaration window, so it never reaches its own choice branch.
            # That leaves the decline as the only place the choice can still
            # open, and settling here instead would hand the high roles the
            # digest's default behind their backs -- GD-018's free choice
            # silently skipped, which is "the difference between a rule and a
            # simplification". The picks then settle through the ordinary `tax`
            # path, whose final commit already announces the exchange.
            #
            # The window is stamped `"declined"` HERE rather than left to
            # `settle_taxation`, which is now several commits away: GD-025a
            # makes declining final for the deal, and a window still reading
            # "open" while the holder is being shown the choice prompt would
            # let them declare after that second look.
            #
            # TAXATION, not the paused deal's `dealing`: this is the same
            # paused-for-the-choice state `advance_to_next_round` produces on
            # the unpaused path, and it carries `begin_round`'s TAXATION stamp.
            # A `dealing` stamp would match no 02_logic.md row -- the five that
            # key on `dealing` are the declaration verbs, and this state is
            # past both of them.
            return EngineResult(
                {**state,
                 REVOLUTION_STATE_KEY: {**window, "window": "declined"},
                 ROUND_LIFECYCLE_KEY: round_module.RoundState.TAXATION.value,
                 TAXATION_WINDOW_KEY: owed},
                None, ())
        # No choice to offer: settle now (`settle_taxation` stamps the window
        # `"declined"` itself, on its way out), and SAY SO -- the announcement
        # marker is the only channel that survives the state -> dict round
        # trip, and `commands.route` reads it back to deliver each trader's
        # settle notice. Returning it silently was how a declined deal's
        # exchange moved cards between four hands and told nobody.
        return EngineResult(settle_taxation(state), None,
                            ("The exchange is settled; play opens.",))

    variant = Variant(str(state["variant"]))
    status = round_module.RoundStatus(
        state=round_module.RoundState.TAXATION,
        round_number=int(state.get("round_number", 1) or 1),  # type: ignore[arg-type]
        variant=variant,
        hierarchy=tuple(str(entry) for entry in hierarchy),
        finish_order=(),
    )
    after = round_module.apply_revolution(status, declarer_id=str(seat))
    new_order = tuple(int(entry) for entry in after.hierarchy)
    is_greater = new_order != hierarchy

    new_state = dict(state)
    if is_greater:
        # GD-024: re-derive the whole hierarchy from the reversed order rather
        # than editing role names in place — `assign_roles` is the only thing
        # that knows which names and tax figures a given order implies, and it
        # takes a highest-first seat order, which is exactly what the reversed
        # hierarchy is.
        ruleset = variants.resolve(variant.value)
        lesser_roles = _effective_lesser_roles(state, len(seats))
        roles = roles_module.assign_roles(variant, new_order, ruleset.role_names,
                                          lesser_roles=lesser_roles)
        new_state["roles"] = _roles_payload(roles)
        new_state["turn_order"] = list(roles_module.seat_order_for_round(roles))
    new_state["current_seat"] = new_order[0]
    new_state[REVOLUTION_STATE_KEY] = {**window, "window": "declared"}
    # `after.state` is round.apply_revolution's own answer — GD-023 cancels
    # taxation and opens play unconditionally on a declaration, so `after` is
    # already PLAYING; this reads that answer back rather than assuming it,
    # the same discipline the other three ROUND_LIFECYCLE_KEY writers follow.
    if after.state is not round_module.RoundState.PLAYING:
        raise AssertionError(
            "apply_revolution refused to open play from a TAXATION status; "
            f"got {after.state}")
    new_state[ROUND_LIFECYCLE_KEY] = after.state.value
    announcement = ("a greater revolution was declared" if is_greater
                    else "a revolution was declared")
    return EngineResult(new_state, None, (announcement,))


def deal_new_game(started_state: dict[str, object],
                  rng: Random) -> dict[str, object]:
    """Convert a started-lobby state into a full, playable round-one state.

    # oft: impl -> req~dom.dalmuti4.deal~1

    This is the begin-round + deal step: given a state whose `lobby_state` is
    "started" (produced by a successful `start`), build the variant's deck,
    shuffle-and-deal it with the INJECTED `rng` (never ambient — the caller
    supplies a cryptographic source in production and a seeded one in tests,
    per req~dom.dalmuti4.deal~1), and assemble the same shape
    tests/test_gate_dom_command_router.py::four_seat_state() uses so the play
    path accepts it directly.
    Round 1 leads at a RANDOM seat, drawn from the same injected rng AFTER the
    deal (so the same seed still deals the same hands whatever leader it
    draws), and SKIPS taxation: the first round has an empty hierarchy, so
    there is nothing to tax against (D-013; the random lead is D-031's
    amendment — join order gave the creator a permanent first-lead advantage).
    That same emptiness is stamped explicitly as `roles: []` — round one has no
    roles to show, and an EXPLICIT empty list is what lets the board tell
    "this round has no hierarchy yet" apart from "this field was never
    written", without either case rendering a role annotation.
    Postcondition: hands are str-keyed ({"0": {"5": 1, ...}}), every card is
    dealt exactly once, and hand sizes differ by at most one, via round.deal's
    partition/balance contract (req~dom.dalmuti4.deal~1).
    """
    from . import deck as deck_module
    from . import round as round_module

    seats = list(started_state["seats"])  # type: ignore[arg-type]
    variant = Variant(str(started_state["variant"]))
    deck = deck_module.build_deck(variant)
    hands_tuple = round_module.deal(deck, len(seats), rng)
    # GD-007 starts the deal at the Greater Dalmuti's seat, but round one has
    # no hierarchy (D-013) and so no Greater Dalmuti to start from. The clause
    # has no seat to name here; `_deal_seat_order` is handed that emptiness
    # explicitly and falls back to join order, which is the same order this
    # path has always dealt in. Later rounds take the hierarchy branch, in
    # `deal_next_round`.
    deal_order = _deal_seat_order((), len(seats))
    hands = {str(deal_order[position]):
             {str(rank): count for rank, count in hand.items()}
             for position, hand in enumerate(hands_tuple)}
    # The round-one leader, drawn AFTER `deal` consumed the shuffle so the
    # leader draw never perturbs the hands a seed deals (tests pin hands by
    # seed, and `advance_to_next_round`'s hierarchy-based leader is untouched
    # by this — only round one, which has no hierarchy to elect a leader
    # from, draws one).
    leader = rng.randrange(len(seats))
    turn_order = tuple((leader + i) % len(seats) for i in range(len(seats)))
    lesser_roles = _effective_lesser_roles(started_state, len(seats))

    # Round one's phase is the round machine's answer, not a local constant:
    # begin_round opens TAXATION when a hierarchy exists and PLAYING when it
    # does not, and round one has none (D-013). Routing through it is what
    # makes 05_flows.md's lobby->round edges true as drawn.
    opened = round_module.begin_round(
        round_module.RoundStatus(
            state=round_module.RoundState.DEALING,
            round_number=0,
            variant=variant,
            hierarchy=(),
            finish_order=(),
        ),
        len(seats), rng)
    return {
        "variant": variant.value,
        "seats": seats,
        "hands": hands,
        "trick_state": "trick_open",
        "current_seat": leader,
        "consecutive_passes": 0,
        "seats_holding_cards": list(range(len(seats))),
        "last_seat_to_play": None,
        "finish_order": [],
        "play_sequence": 0,
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
        "roles": list(opened.hierarchy),
        "turn_order": list(turn_order),
        "lesser_roles": lesser_roles,
        "host_seat": started_state.get("host_seat"),
        "round_limit": started_state.get("round_limit"),
        # Carried, not defaulted. deal_new_game and deal_next_round each build a
        # FRESH state dict, so anything not listed here is silently dropped --
        # and a table's opt-out reverting to auto-pass mid-game is exactly the
        # kind of setting-ignored bug nobody reports because it looks like the
        # feature working.
        "manual_pass": bool(started_state.get("manual_pass", False)),
        "taxation_choice": bool(started_state.get("taxation_choice", False)),
        # House rule, always on for games minted from here on: a peon who
        # climbs into a Dalmuti seat scores bonus points. Stamped at mint
        # time — a state without the key is a game in flight from before the
        # rule, and keeps the base GD-048 scoring it started with.
        "climb_bonus": True,
        "lobby_state": "started",
        ROUND_LIFECYCLE_KEY: opened.state.value,
    }


def advance_to_next_round(completed_state: dict[str, object],
                          rng: Random) -> dict[str, object]:
    """Turn a just-completed round into the NEXT round's state.

    # oft: impl -> req~dom.dalmuti4.round-lifecycle~1

    This is the multi-round sibling of `deal_new_game`: where round one has no
    hierarchy and skips taxation (D-013), every later round derives its
    hierarchy from the round that just ended and MUST run taxation before play
    opens — the exchange is mandatory for the low roles, not declinable
    (GD-017) — UNLESS a revolution cancels it (GD-023).

    It composes the two halves that were once one body, and the seam between
    them is GD-025a's declaration window: `deal_next_round` deals and stops;
    `settle_taxation` runs the exchange and opens play. When the deal gives a
    seat both Jesters the round PAUSES at the seam, because GD-025a fixes the
    declaration "immediately after the deal and before taxation begins" and
    rules out "declaring after seeing tax cards" — a body that taxed in the
    same step could not offer that choice at all, which is precisely why
    `detect_revolution` and `apply_revolution` had no production caller for so
    long.

    Postcondition: returns a fully playable next round (a real `current_seat`)
    in every case EXCEPT a Great-Dalmuti deal that qualifies for a revolution,
    where it returns the untaxed round with the window open and no seat to act
    — `revolution_window_is_open` distinguishes the two, and a caller that
    persists the paused state must offer the holder the choice
    (`commands.route` does). Taxation for a paused round is applied later, by
    `settle_taxation`, when the holder declines.
    """
    dealt = deal_next_round(completed_state, rng)
    if revolution_window_is_open(dealt):
        return dealt
    owed = _taxation_returns_owed(dealt) if dealt.get("taxation_choice") else {}
    if owed:
        # The SECOND pause, on GD-025a's pattern: deal, stop, wait for the
        # choice. GD-018 grants the high roles a free choice of which cards to
        # send down, and applying the digest's default to them silently is the
        # difference between a rule and a simplification.
        #
        # Nothing is escrowed while the window is open. The Peons' surrender is
        # forced (GD-018) and is applied when the returns arrive, so a paused
        # state holds no half-applied exchange and no player has been shown a
        # card a later default would take back.
        return {**dealt, TAXATION_WINDOW_KEY: owed}
    return settle_taxation(dealt)


TAXATION_WINDOW_KEY = "taxation_window"
"""Seats that still owe a freely-chosen taxation return, mapped to the count.

Present and non-empty means the round is PAUSED mid-deal exactly as GD-025a's
declaration window pauses it: cards are dealt, nobody holds the turn, and the
only thing that can move the table on is the owed choice. Absent or empty means
every return is settled and play may open.

Keyed by str, like every other seat-indexed map that survives the JSON round
trip into the store.
"""


TAXATION_CHOSEN_KEY = "taxation_chosen"
"""Cards each high seat has picked so far, `{seat: {rank: count}}`, str-keyed.

Accumulated one card per press while `TAXATION_WINDOW_KEY` counts down, and
consumed by `settle_taxation`. Held separately from the hands so a half-made
choice is never a half-applied exchange: until the last card arrives, every
hand is exactly as it was dealt.
"""


def taxation_window_is_open(state: dict[str, object]) -> bool:
    """Whether any seat still owes a freely-chosen taxation return."""
    return bool(state.get(TAXATION_WINDOW_KEY))


def _taxation_returns_owed(dealt_state: dict[str, object]) -> dict[str, int]:
    """Seat -> how many cards it must freely choose to send down.

    Only consulted when the game opted into `taxation_choice`. The pause is
    OPT-IN rather than the default, deliberately: GD-018 grants the high roles
    the choice, so default-on is the higher-fidelity reading, but a pausing
    state machine that hangs a round when it goes wrong is not the risk to take
    for every game at once. Making it unconditional turned 30 gates red --
    including security and conformance gates that build a round through
    `advance_to_next_round` and reasonably expect a playable seat back. Those
    tests are asserting today's contract correctly; the right move is to change
    the contract for tables that ask for it, prove it in real play, and flip
    the default afterwards.

    Read from the variant's `taxation_schedule`, whose entries are
    (position in the hierarchy, card count) — so it stays correct for a variant
    with a different schedule instead of hardcoding "the top two seats".

    Empty when the round has no hierarchy (round one, D-013) or the variant
    taxes nothing, which is what keeps the pause from firing on a round that
    owes no exchange at all.
    """
    from . import variants

    hierarchy = _hierarchy_of(dealt_state)
    if not hierarchy:
        return {}
    ruleset = variants.resolve(str(dealt_state["variant"]))
    seats = list(dealt_state.get("seats") or ())
    lesser_roles = _effective_lesser_roles(dealt_state, len(seats))
    schedule = ruleset.taxation_schedule if lesser_roles else ((0, 2),)
    owed: dict[str, int] = {}
    for position, count in schedule:
        if 0 <= position < len(hierarchy) and count > 0:
            owed[str(hierarchy[position])] = int(count)
    return owed


ROUND_LIFECYCLE_KEY = "round_lifecycle"
"""Flat-state key carrying `round.RoundState(...).value`.

Deliberately NOT named `round_state`: `pacing.classify_due_action`'s docstring
records that key as one nothing in `src/` ever wrote, and reviving the name
would make a documented-dead branch look wired again.
"""


REVOLUTION_STATE_KEY = "revolution"
"""The single persisted key carrying GD-025a's declaration window.

Its value is `{"seat": "<seat index>", "window": "open"|"declared"|"declined"}`
— str-valued throughout, matching the str-keyed convention every other
persisted card/seat field already follows (`{"0": {"5": 1}}`). One key suffices
because at most ONE player can ever qualify: GD-023 requires BOTH Jesters and
GD-001's deck holds exactly two ("plus exactly 2 Jesters"), so two players
cannot both qualify. That makes the simultaneous-claim protocol the GD-025 gap
lists as unspecified arithmetically impossible rather than merely unhandled, so
there is no eligible-seats list and no per-holder decline set to represent. The
two-Jester fact is GD-001's (deck composition), not the gap clause's — the gap
clause only observes the consequence.
Absent entirely means no window was ever opened for this deal — round one
(which has no exchange to cancel and no hierarchy to reverse, D-013), a deal
where nobody held both Jesters, or any President deal (D-008).
`"declined"` is written EXPLICITLY rather than inferred from absence, because
GD-025a makes declining final for the deal and "final" has to be a fact the
state records, not a gap in it."""


def revolution_window(state: dict[str, object]) -> dict[str, str]:
    """This deal's revolution declaration window, or `{}` when none was opened.

    Postcondition (total over persisted states): for ANY JSON-representable
    value under `REVOLUTION_STATE_KEY` this returns a dict rather than raising.
    A state predating the field, a value that is not a dict, and a dict that
    does not carry an `int()`-able `seat` ALL yield `{}` — "no revolution is
    pending" — rather than a partial window. The domain is persisted state, so
    JSON's types are the whole input space.

    Postcondition: whenever the result is NON-empty, `int(result["seat"])`
    succeeds. That is the guarantee the readers actually rely on, and returning
    a seat-less window would break them rather than degrade them:
    `pacing.next_deadline` and `commands.route` both reach straight for
    `int(window["seat"])` once they see `window == "open"`. The first runs
    BEFORE `commit_turn`, so a raise there 500s the command and commits
    nothing; the second runs AFTER, where the state is already committed and
    the raise loses every view for that turn — the turn prompt, the board
    refresh and any announcement. Hence the whole-window rejection: a window
    that cannot name its seat is not a window either of them can act on.

    This is a contract gap rather than a live bug — `deal_next_round` is the
    only writer of the key and always writes both fields, while
    `_apply_revolution_command` and `settle_taxation` only ever do
    `{**window, "window": …}` — but the guarantee is what lets the readers keep
    indexing, and it is the totality every sibling reader of persisted state
    already delivers (`_persisted_roles`, `http_api._hierarchy`,
    `presentation._role_names_by_seat`).
    """
    window = state.get(REVOLUTION_STATE_KEY)
    if not isinstance(window, dict):
        return {}
    stringified = {str(key): str(value) for key, value in window.items()}
    # `isdecimal`, NOT `isdigit`: `"²".isdigit()` is True while `int("²")`
    # raises, so `isdigit` would readmit 128 Unicode characters that pass the
    # guard and then crash the very readers it exists to protect. Every one of
    # the 660 `isdecimal` characters is `int()`-able (measured across the full
    # Unicode range, not assumed), which is what makes the postcondition above
    # exactly true. A missing or non-decimal seat leaves `""`, which is False.
    if not stringified.get("seat", "").isdecimal():
        return {}
    return stringified


def revolution_window_is_open(state: dict[str, object]) -> bool:
    """Whether a declaration is still awaited for this deal (GD-025a).

    False once taxation has begun or a declaration has been made, which is
    what makes both `"declared"` and `"declined"` terminal for the deal.
    """
    return revolution_window(state).get("window") == "open"


def _persisted_roles(state: dict[str, object]) -> tuple[object, ...]:
    """Rebuild `roles.SeatRole`s from the persisted `roles` entries.

    Postcondition: total — a malformed or missing entry is dropped rather than
    guessed at, so a caller reading the hierarchy back gets a possibly-short
    but never-invented order (the same degradation `http_api._hierarchy`
    already applies to the same field).
    """
    from .roles import SeatRole

    out = []
    for role in (state.get("roles") or ()):
        if not isinstance(role, dict):
            continue
        try:
            out.append(SeatRole(
                seat_index=int(role["seat_index"]),
                role_name=str(role["role_name"]),
                rank_in_hierarchy=int(role["rank_in_hierarchy"]),
                tax_cards=int(role["tax_cards"]),
            ))
        except (KeyError, TypeError, ValueError):
            continue
    return tuple(out)


def _hierarchy_of(state: dict[str, object]) -> tuple[int, ...]:
    """The persisted round's turn order, highest role first — SEAT INDICES.

    This is the same `roles.seat_order_for_round` output `deal_next_round`
    computed and stamped as `roles`, recovered from committed state rather than
    re-derived from a finish order that has since been reset. Seat indices, not
    player ids and not role names: `seat_order_for_round` returns
    `tuple[int, ...]` and `current_seat` is an index, so every consumer of this
    hierarchy — including `apply_revolution`'s Greater-Peon comparison — must
    speak seats.
    """
    from .roles import seat_order_for_round

    return seat_order_for_round(_persisted_roles(state))  # type: ignore[arg-type]


def _roles_payload(roles: tuple[object, ...]) -> list[dict[str, object]]:
    """`roles.SeatRole`s as the persisted `roles` entries."""
    return [{"seat_index": role.seat_index,            # type: ignore[attr-defined]
             "role_name": role.role_name,              # type: ignore[attr-defined]
             "rank_in_hierarchy": role.rank_in_hierarchy,  # type: ignore[attr-defined]
             "tax_cards": role.tax_cards}              # type: ignore[attr-defined]
            for role in roles]


def _deal_seat_order(hierarchy: tuple[int, ...],
                     seat_count: int) -> tuple[int, ...]:
    """Which seat receives each dealt card, in the order the cards go out.

    GD-007 fixes where the deal STARTS — "dealing starts with the Greater
    Dalmuti and proceeds clockwise" — while `round.deal`'s rotation fixes only
    that dealt index i goes to the i-th seat of whatever order it was handed.
    This is that order: position i of the result is the seat that takes dealt
    index i, so index 0 lands on the top role's seat and the surplus of an
    uneven deal (6 and 7 seats in Great Dalmuti; 5, 6 and 7 in President)
    follows the hierarchy rather than the join order.

    Postcondition (total, and a permutation): the result names every seat in
    `range(seat_count)` exactly once, whatever `hierarchy` contains. Hierarchy
    order first, then any seat the hierarchy does not name, in join order.
    That tail is what makes an EMPTY hierarchy safe: `seat_order_for_round(())`
    returns `()` — measured, not assumed — so round one, which has no
    hierarchy at all (D-013) and therefore no Greater Dalmuti for GD-007 to
    start from, falls back to dealing in join order rather than to an empty or
    partial order that would drop hands on the floor. The same tail absorbs a
    hierarchy that names only some seats (`assign_roles` compacts around a seat
    that has left) or one carrying an out-of-range seat.
    Postcondition: seat indices are never renumbered to express this order
    (PR-011) — it decides only which seat each dealt hand is keyed under.
    """
    ordered: list[int] = []
    seen: set[int] = set()
    for seat in hierarchy:
        if 0 <= seat < seat_count and seat not in seen:
            ordered.append(seat)
            seen.add(seat)
    ordered.extend(seat for seat in range(seat_count) if seat not in seen)
    return tuple(ordered)


def deal_next_round(completed_state: dict[str, object],
                    rng: Random) -> dict[str, object]:
    """Deal the next round and STOP — the first half of `advance_to_next_round`.

    # oft: impl -> req~dom.dalmuti4.round-lifecycle~1

    Given a `completed_state` carrying `finish_order` (the seats in finishing
    order) and `round_number` (the round that ended), this derives the new
    hierarchy, deals a fresh conserved hand to every seat, and opens GD-025a's
    declaration window if the deal qualifies for one. It does NOT tax and does
    NOT open play: the returned state names no `current_seat` at all, which is
    what makes it unplayable on purpose.

    Composition (each step delegates to a built-and-tested primitive; nothing
    here re-implements role assignment or dealing):
    1. `roles.assign_roles(finish_order)` — the first finisher takes the top
       role (GD-046), and will lead the new round (GD-026) once it opens.
       Which seat that is is read back out of the persisted `roles` by
       `_hierarchy_of`, not held as a local, precisely so a paused round can
       resume in a later transaction.
    2. `deck.build_deck` + `round.deal` with the INJECTED `rng` — a fresh,
       conserved deal (never ambient randomness, per req~dom.dalmuti4.deal~1).
    3. `round.detect_revolution` per dealt hand — its first production caller.
       A Great-Dalmuti hand holding both Jesters opens the window naming that
       seat (GD-023); every President hand returns False, so that variant can
       never open one (D-008), and no hierarchy-dependent shortcut is taken
       here that would let it.

    Standings are CARRIED forward unchanged, never re-folded: `apply_command`
    already folded this round's finish order into `standings` at the moment it
    reached ROUND_DONE (Correction 3, D-010/R-004). Re-running
    `update_standings` here would double-count the very round that produced
    `finish_order` — exactly the duplicate-round hazard that function's
    docstring warns against — so this function must not touch them.

    Postcondition: `current_seat` is None and `hands` are the UNTAXED deal, so
    a caller that persists this without either `settle_taxation` or a declared
    revolution has parked the table with nobody to act. `advance_to_next_round`
    is the composition that cannot do that; this half is separate only so the
    declaration window has somewhere to exist.
    Postcondition: `round_number` is incremented by one, `finish_order` is
    reset to empty, and hands are str-keyed ({"0": {"5": 1, ...}}).
    Postcondition: the assigned hierarchy is PERSISTED as `roles` — one entry
    per seat carrying `seat_index`, `role_name`, `rank_in_hierarchy`, and
    `tax_cards`, the whole of `roles.SeatRole`. Nothing else here survives the
    return: `seats` is the join-order seat map and is carried forward
    UNCHANGED (it is never re-ordered by hierarchy), and before this field
    existed the only trace of the hierarchy in committed state was
    `current_seat`. Persisting it is what lets a reader downstream — the
    public board's "seat order with roles" and the round-end announcement's
    "new hierarchy" (req~ux.presentation~1) — name the hierarchy from
    committed state instead of inferring it from `seats`, which would name a
    false order. It is also what `settle_taxation` and a declared revolution
    read the hierarchy back out of, so the round survives the gap between two
    commits. This is derived data, re-derivable from the prior round's
    `finish_order` and regenerated on every advance, so it can never drift
    from `assign_roles` (PR-010's "nothing about a seat's role persists
    independently of finish_order" is about ROLE DERIVATION, which still
    happens here and only here).
    """
    from . import deck as deck_module
    from . import roles as roles_module
    from . import round as round_module
    from . import variants

    variant = Variant(str(completed_state["variant"]))
    seats = list(completed_state["seats"])  # type: ignore[arg-type]
    finish_order = tuple(int(s) for s in
                         completed_state["finish_order"])  # type: ignore[union-attr]
    ruleset = variants.resolve(variant.value)

    # 1. Fresh, conserved deal, handed out starting from the Greater Dalmuti's
    #    seat and proceeding clockwise (GD-007) — `deal` consumes the shuffle
    #    before any other RNG draw so hands dealt per seed remain deterministic.
    deck = deck_module.build_deck(variant)
    dealt = round_module.deal(deck, len(seats), rng)

    # 2. Roles + turn order for the new round, derived from the finish order.
    lesser_roles = _effective_lesser_roles(completed_state, len(seats))
    n = len(finish_order)
    if lesser_roles:
        top = finish_order[:2]
        bottom = finish_order[-2:] if n >= 4 else finish_order[2:]
        middle = list(finish_order[2:-2]) if n > 4 else []
    else:
        top = finish_order[:1]
        bottom = finish_order[-1:] if n >= 2 else ()
        middle = list(finish_order[1:-1]) if n > 2 else []
    if middle:
        rng.shuffle(middle)
    ordered_finish = tuple(list(top) + middle + list(bottom))
    roles = roles_module.assign_roles(variant, ordered_finish, ruleset.role_names,
                                      lesser_roles=lesser_roles)
    turn_order = roles_module.seat_order_for_round(roles)
    deal_order = _deal_seat_order(turn_order, len(seats))

    # 3. GD-023's window, for the one seat (if any) dealt both Jesters. It
    #    names the SEAT that holds the hand, not the dealt position.
    window: dict[str, str] = {}
    for position, hand in enumerate(dealt):
        if round_module.detect_revolution(variant, hand):
            window = {"seat": str(deal_order[position]), "window": "open"}
            break

    prior_round = int(completed_state.get("round_number", 1))  # type: ignore[arg-type]
    opened = round_module.begin_round(
        round_module.RoundStatus(
            state=round_module.RoundState.COMPLETE,
            round_number=prior_round,
            variant=variant,
            hierarchy=tuple(str(seat) for seat in turn_order),
            finish_order=finish_order,
        ),
        len(seats), rng)
    # nosec B101 on the assert below, scoped to this line rather than disabled
    # repo-wide. B101 objects that `python -O` strips asserts; this one guards
    # an INTERNAL invariant of a pure function (begin_round's own postcondition
    # for a round that has a hierarchy), not untrusted input, which is the case
    # where a bare assert is the idiomatic Python. Nothing here validates a
    # player's request — every inbound value was validated before this is
    # reached — and the deployed startCommand runs `python -m dalmuti4` with no
    # -O, so the check is live in production.
    assert opened.state is round_module.RoundState.TAXATION, (  # nosec B101
        "a later round always has a hierarchy, so begin_round must open "
        "taxation — GD-017 makes it mandatory, not declinable")
    state: dict[str, object] = {
        "variant": variant.value,
        "seats": seats,
        "hands": {str(deal_order[position]):
                  {str(rank): count for rank, count in hand.items()}
                  for position, hand in enumerate(dealt)},
        "trick_state": "trick_open",
        "current_seat": None,
        "consecutive_passes": 0,
        "seats_holding_cards": list(range(len(seats))),
        "last_seat_to_play": None,
        "finish_order": [],
        "play_sequence": 0,
        "pile": {"is_open": True, "rank": 0, "count": 0, "played_by_seat": -1},
        "roles": _roles_payload(roles),
        "turn_order": list(turn_order),
        "host_seat": completed_state.get("host_seat"),
        "round_limit": completed_state.get("round_limit"),
        "manual_pass": bool(completed_state.get("manual_pass", False)),
        "taxation_choice": bool(completed_state.get("taxation_choice", False)),
        "climb_bonus": bool(completed_state.get("climb_bonus", False)),
        "lesser_roles": lesser_roles,
        # The round that just ended, named for the round-end announcement
        # this advanced state feeds; the next round's fold overwrites it.
        "climbs": list(completed_state.get("climbs") or []),
        "lobby_state": completed_state.get("lobby_state", "started"),
        "round_number": opened.round_number,
        "standings": completed_state.get("standings", []),
        ROUND_LIFECYCLE_KEY: opened.state.value,
    }
    if window:
        state[REVOLUTION_STATE_KEY] = window
        # A deal that qualifies for the revolution clause has NOT reached
        # taxation: 02_logic.md gives that row as a self-transition,
        # `dealing -> dealing`, precisely because GD-025a puts the choice after
        # the deal and before taxation begins. `begin_round` answers TAXATION
        # because it does not know about the window, so the stamp is corrected
        # here rather than by teaching the round machine a case it has no other
        # use for.
        #
        # It matters because all five `declare_revolution`/`decline_revolution`
        # rows key on `dealing`. Stamping `taxation` left the persisted state
        # matching NO row for the only two verbs that can leave it — a state a
        # reader of the logic table cannot place.
        #
        # Safe to correct: neither `settle_taxation` nor
        # `_apply_revolution_command` reads this key back. Both branch on
        # `revolution_window`, and both overwrite the key on their way out
        # (to PLAYING).
        state[ROUND_LIFECYCLE_KEY] = round_module.RoundState.DEALING.value
    return state


def _top_up_partial_picks(run: object,
                          supplied: dict[int, dict[int, int]],
                          hands: dict[int, dict[int, int]],
                          variant: Variant) -> None:
    """Complete a PARTIAL pick with the digest default for the remainder only.

    A seat that chose fewer cards than it owes and then went silent keeps its
    picks and takes the default for the REMAINDER, selected from the hand net
    of what it already chose. Without this the stall default raised on the
    exact input it exists to rescue: `await_returns` validates a seat present
    in `chosen` for its FULL count, so one half-made pick made the scheduler's
    settle raise on every tick forever, while the routed path -- which settles
    only once the window is empty -- never passes a partial map and never saw
    it. Mutates `supplied` in place.
    """
    from . import taxation as taxation_module

    for transfer in run.transfers:
        if not transfer.giver_chooses:
            continue
        seat = transfer.from_seat
        picked = supplied.get(seat)
        if not picked:
            continue
        remaining = transfer.card_count - sum(picked.values())
        if remaining <= 0:
            continue
        net_hand = {rank: count - picked.get(rank, 0)
                    for rank, count in hands[seat].items()
                    if count - picked.get(rank, 0) > 0}
        filler = taxation_module.default_selection(net_hand, remaining, variant)
        for rank, count in filler.items():
            picked[rank] = picked.get(rank, 0) + count


def settle_taxation(dealt_state: dict[str, object],
                    chosen: dict[int, dict[int, int]] | None = None,
                    ) -> dict[str, object]:
    """Run the dealt round's mandatory exchange and open play — the second half
    of `advance_to_next_round`.

    # oft: impl -> req~dom.dalmuti4.round-lifecycle~1

    Takes `deal_next_round`'s untaxed output (or that same state read back from
    storage after a declaration window sat open across a commit) and produces
    the flat, fully-playable shape `apply_command`'s play path accepts
    directly. It needs no `Random`: only the deal consumes randomness, and the
    deal has already happened — which is what lets this half run in a later
    transaction than the one that dealt.

    AUTOMATIC taxation with no interactive choice, composed from taxation.py
    exactly as its saga is designed to run headless:
      - `resolve_schedule(hierarchy, taxation_schedule)` — the required
        transfers for this hierarchy, read back from the persisted `roles`.
      - `collect_required` — escrows each low-role seat's *best* cards; the
        digest gives that giver no choice, so this step is already fully
        automatic (GD-018, PR-016).
      - `await_returns(chosen={}, stalled_seats=())` — with an empty `chosen`,
        every high-role seat is "absent from chosen" and takes the digest's
        default selection: its *worst* cards (`_select_cards(strongest=
        False)`). This is the same default path the stall handler uses,
        invoked deliberately for a headless exchange so the high side returns
        its weakest cards with no human turn.
      - `apply_transfers` — delivers all escrow simultaneously (GD-020).
    Net direction: each top seat sheds its worst `k` and gains the paired
    peon's best `k`; each peon sheds its best `k` and gains the paired
    dalmuti's worst `k`. Hand sizes are preserved and every card survives.
    Conservation is load-bearing and asserted here directly: the multiset of
    all post-tax cards must equal `build_deck(variant)` exactly.
    `apply_transfers` already guarantees this (see test_gate_dom_taxation.py),
    but a card-loss regression anywhere upstream must fail loudly rather than
    deal a corrupt round.

    Postcondition: `current_seat` is the top role's seat, the new leader
    (GD-026, PR-014a).
    Postcondition: an OPEN declaration window becomes `"declined"`. This is
    where GD-025a's window closes, and it closes BECAUSE taxation began —
    there is no second timer to keep in step, and no path from "open" to a
    taxed round that leaves the window ajar. A window already `"declared"` is
    never reached here (a declared revolution cancels taxation outright), and
    an already-`"declined"` one is left alone.
    """
    from . import deck as deck_module
    from . import round as round_module
    from . import taxation as taxation_module
    from . import variants

    variant = Variant(str(dealt_state["variant"]))
    seats = list(dealt_state["seats"])  # type: ignore[arg-type]
    ruleset = variants.resolve(variant.value)
    hierarchy = _hierarchy_of(dealt_state)
    hands: dict[int, dict[int, int]] = {
        int(seat): {int(rank): int(count) for rank, count in dict(hand).items()}
        for seat, hand in dict(dealt_state.get("hands") or {}).items()
    }

    round_number = int(dealt_state.get("round_number", 1))  # type: ignore[arg-type]
    lesser_roles = _effective_lesser_roles(dealt_state, len(seats))
    schedule = ruleset.taxation_schedule if lesser_roles else ((0, 2),)
    run = taxation_module.ExchangeRun(
        game_id=str(dealt_state.get("game_id", "") or ""),
        round_number=round_number,
        variant=variant,
        transfers=taxation_module.resolve_schedule(hierarchy, schedule),
        completed_steps=(),
    )
    run = taxation_module.collect_required(run, hands)
    # `chosen` empty means every high seat is "absent from chosen" and takes
    # the digest's default (its WORST cards) -- the headless path this has
    # always run. A non-empty map is a table that opted into the choice and
    # answered it; await_returns validates each seat's count and still defaults
    # anyone who did not answer.
    supplied = {int(seat): dict(cards) for seat, cards in (chosen or {}).items()}
    _top_up_partial_picks(run, supplied, hands, variant)
    run = taxation_module.await_returns(run, chosen=supplied,
                                        stalled_seats=(), hands=hands)
    # Captured BEFORE apply_transfers consumes it. The escrow is the exact
    # record of what each seat sent, which a hand diff is not: when a seat's
    # chosen return happens to be the same ranks the paired seat sent up, the
    # net hand change is zero and a diff reports -- wrongly -- that no exchange
    # occurred. Observed, not hypothesised: a Greater Dalmuti choosing its two
    # lowest ranks received exactly those ranks back from the Greater Peon.
    escrowed = {seat: dict(cards) for seat, cards in run.escrow.items()}
    routed = {t.from_seat: t.to_seat for t in run.transfers}
    taxed_hands, run = taxation_module.apply_transfers(run, hands)
    taxation_module.commit(run)

    # Conservation proof (load-bearing): no card duplicated or lost by taxation.
    deck = deck_module.build_deck(variant)
    post_total: dict[int, int] = {}
    for hand in taxed_hands.values():
        for rank, count in hand.items():
            post_total[rank] = post_total.get(rank, 0) + count
    expected = {rank: count for rank, count in deck.items() if count}
    if post_total != expected:
        raise AssertionError(
            "automatic taxation did not conserve the deck: "
            f"{post_total} != {expected}"
        )

    new_state = dict(dealt_state)
    new_state["hands"] = {
        str(seat): {str(rank): count for rank, count in taxed_hands[seat].items()}
        for seat in range(len(seats))
    }
    # What each seat gave and got, recorded HERE because the hands this
    # describes stop existing on the next line: the exchange replaces them, so
    # the before/after difference cannot be recovered at render time. Without
    # it a player's hand changes between rounds with no explanation, which a
    # live playtester reported as the Greater Dalmuti.
    #
    # Keyed by str, like every other seat-indexed map that survives the JSON
    # round trip, and ranks are stringified for the same reason. Seats that
    # exchanged nothing (the neutral middle roles) are omitted entirely rather
    # than carried as two empty maps, so a caller can announce exactly the
    # seats that traded.
    exchanged: dict[str, dict[str, dict[str, int]]] = {}

    def side(seat: int, key: str) -> dict[str, int]:
        return exchanged.setdefault(
            str(seat), {"gave": {}, "got": {}})[key]

    for giver, cards in escrowed.items():
        receiver = routed.get(giver)
        for rank, count in cards.items():
            gave = side(giver, "gave")
            gave[str(rank)] = gave.get(str(rank), 0) + count
            if receiver is not None:
                got = side(receiver, "got")
                got[str(rank)] = got.get(str(rank), 0) + count
    new_state["taxation_result"] = exchanged
    played = round_module.taxation_done(
        round_module.RoundStatus(
            state=round_module.RoundState.TAXATION,
            round_number=round_number,
            variant=variant,
            hierarchy=tuple(str(entry) for entry in hierarchy),
            finish_order=(),
        ))
    if played.state is not round_module.RoundState.PLAYING:
        raise AssertionError(
            "taxation_done refused to open play from a TAXATION status; "
            f"got {played.state}")
    new_state[ROUND_LIFECYCLE_KEY] = played.state.value
    new_state["current_seat"] = hierarchy[0]
    window = revolution_window(dealt_state)
    if window.get("window") == "open":
        new_state[REVOLUTION_STATE_KEY] = {**window, "window": "declined"}
    # The window and the collected picks are consumed here. Leaving either
    # behind would read as a still-open pause on the next load and stop play
    # from ever opening.
    new_state.pop(TAXATION_WINDOW_KEY, None)
    new_state.pop(TAXATION_CHOSEN_KEY, None)
    return new_state
