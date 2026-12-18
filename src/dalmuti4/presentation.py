"""Rendering game state into platform-neutral view intents.

# oft: impl -> req~dom.dalmuti4.rendering~1
# oft: impl -> req~dom.dalmuti4.recovery~1
# oft: impl -> req~ux.presentation~1
# oft: impl -> req~ux.accessibility~1
# oft: impl -> req~q.usability~1
# oft: impl -> req~q.security~1

Shape: aggregator-projection for four of the five surfaces — BOARD, HAND,
TURN_PROMPT, and ANNOUNCEMENT project the game aggregate; the public ones are
built from the public projection only, which is the structural reason a leak
cannot happen by forgetting a field. RULES is the exception: render_rules
never receives game state at all, only the variant's vendored digest text, so
it cannot leak hand data by a stronger mechanism than projection-filtering —
there is no state present to leak from.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass, replace

from .contracts import (AchievementRow, Audience, GameView, PlayProposal,
                        Surface, Variant, ViewIntent)
from .engine.deck import JESTER_RANK, rank_direction, rank_label
from .engine.validation import prompt_needs_picker
# `prompt_needs_picker` is the DOCUMENTED predicate for "the legal-play set
# exceeds what one message can show as buttons". This module used to
# re-implement its one-line body inline, so the rule had two homes and only one
# of them was the one req~q.usability~1 traces to. Import-safe: engine.validation
# depends only on `contracts`, so this adds no cycle.

MAX_MESSAGE_CHARS = 3000
"""Conservative cross-platform message budget for the INTERACTIVE surfaces --
board and prompts -- that render as section blocks (`compact_if_oversized`
degrades a surface that would exceed it, by truncating to size with a
trailing ellipsis, not by a structural compact re-render).

The read-only rules digest is deliberately exempt: `render_rules` has no
actions, so it takes the platform's plain-text delivery path rather than the
section-block path this budget was written for, and is carried verbatim even
though the vendored digests run to ~24 KB (decision, 2026-07-31)."""

MAX_PROMPT_ACTIONS = 5
"""How many play buttons one prompt may carry before it becomes a picker."""

# --- decorative vocabulary -------------------------------------------------
#
# Every emoji below is DECORATION. req~ux.accessibility~1's invariant is "no
# meaning carried by colour or emoji alone", and it is honoured literally here:
# strip every one of these glyphs and each line still states its own meaning in
# words. The turn marker says "to play", the finished marker says "finished",
# the pile says whether it is open. Nothing is encoded in a picture.
#
# That also keeps the surfaces legible on a client that renders emoji poorly,
# and keeps `escape_for_platform` irrelevant to them — none is markup.
EMOJI_GAME = "🃏"
EMOJI_SETTINGS = "⚙️"
EMOJI_TURN = "▶️"
EMOJI_WAITING = "⏸️"
EMOJI_PILE_OPEN = "🆕"
EMOJI_TAXATION = "\U0001f501"
"""The exchange marker, matching the taxation announcement's own line."""
EMOJI_PILE_LIVE = "🎯"
EMOJI_SEATS = "🪑"
EMOJI_WINNER = "🏆"
EMOJI_STANDINGS = "📊"
EMOJI_ROUND = "🔄"
EMOJI_TYPED = "⌨️"
"""Marks the turn prompt's standing offer to type the play instead of clicking
it. Decoration like the rest: "Or type: …" states the whole thing in words."""

_ROLE_EMOJI_TOP = "👑"
_ROLE_EMOJI_BOTTOM = "🧹"
_ROLE_EMOJI_MIDDLE = "🎴"


def _role_emoji(rank: int, total: int) -> str:
    """A crown for the top of the hierarchy, a broom for the bottom.

    Ranks are positional, so this works for both variants without knowing
    either one's role NAMES — the name is rendered beside it and is what
    actually carries the meaning.
    """
    if total <= 1 or rank <= 0:
        return _ROLE_EMOJI_TOP
    if rank >= total - 1:
        return _ROLE_EMOJI_BOTTOM
    return _ROLE_EMOJI_MIDDLE


def render_board(view: GameView, public_state: dict[str, object],
                 game_token: str | None = None) -> ViewIntent:
    """Render the public channel board.

    Precondition: `public_state` is the engine's public projection — this
    function never receives full state, so it cannot leak hand contents
    (delegated to req~q.security~1).
    Postcondition: the intent is self-sufficient — variant, seat order with
    roles, whose turn it is, the pile to beat, and cards remaining per seat —
    readable without reference to earlier messages.
    Postcondition: carries `game_version` so a stale render can be discarded.
    Postcondition: every value shown is a PLAYER-FACING rendering of a
    projected field — player ids rather than bare seat indices, the pile in
    words rather than a Python dict repr, and a role name per seat when the
    projection carries one. This is the most frequently posted message in the
    product; a debug dump of the projection does not discharge
    req~ux.presentation~1.
    Postcondition (graceful degradation): `roles` and `round_number` are
    absent for a lobby, for round one (no hierarchy exists yet, D-013), and
    for any game persisted before those fields existed. Each is simply not
    rendered in that case — the board stays correct and complete for
    everything it CAN say, and never prints a placeholder or `None`.
    """
    seats = [str(player) for player in (public_state.get("seats") or ())]
    pile = dict(public_state.get("pile") or {})
    variant = variant_of(public_state)

    lines = [_board_headline(public_state, game_token)]
    lines.append(_board_turn_line(seats, public_state.get("current_seat")))
    if pile:
        # A lobby (or any state that was never dealt) carries no pile at all;
        # printing "the pile is open" there would invent a table that does not
        # exist yet.
        lines.append(_board_pile_line(seats, pile, variant))
    lines.extend(seats_block(public_state))
    return ViewIntent(
        kind="board", audience=Audience.PUBLIC, channel_id=view.game_id,
        recipient_id=None, text="\n".join(lines), actions=(),
        game_version=view.game_version,
    )


def settings_line(state: dict[str, object]) -> str:
    """The game's settings in one line — variant, rounds, pass mode, tax mode.

    The single renderer for every surface that names the settings (`status`
    appends it, `config` shows it, and `pacing.notify_settings_changed`
    announces it after a host changes them), so a player reading any two of
    those is told the same thing in the same words.

    Precondition: the FLAT state dict or the PUBLIC projection — both carry
    the same four keys (`variant`, `round_limit`, `manual_pass`,
    `taxation_choice`; the projection gained the two flags for exactly this
    line). Total over absent keys: a state that never carried them (a
    hand-built test double) renders the defaults rather than raising.
    """
    variant = str(state.get("variant") or "great-dalmuti")
    rounds = state.get("round_limit")
    rounds_text = (f"{rounds} rounds" if rounds
                   else "no round limit")
    passes = ("manual passes only" if state.get("manual_pass")
              else "auto-pass on")
    tax = ("tax cards chosen" if state.get("taxation_choice")
           else "tax cards automatic")
    lesser = state.get("lesser_roles")
    if lesser is True:
        lesser_text = "lesser roles on"
    elif lesser is False:
        lesser_text = "lesser roles off"
    else:
        lesser_text = "lesser roles auto"
    return f"{EMOJI_SETTINGS} Settings: {variant} · {rounds_text} · {passes} · {tax} · {lesser_text}"


def render_status(_view: GameView, public_state: dict[str, object],
                  hand: dict[int, int], *, game_token: str | None = None,
                  taxation_owed: int = 0,
                  prompt_resent: bool = False) -> str:
    """The private summary `status` answers with: the table, plus your hand.

    Built from the BOARD's own renderers — `_board_headline`,
    `_board_turn_line`, `_board_pile_line` — so a player reading this and a
    player reading the channel are told the same thing in the same words. A
    recovery command that restated the table in fresh vocabulary would be one
    more surface to keep in step.

    Precondition: `public_state` is the engine's PUBLIC projection, and `hand`
    is the CALLER'S own. Nothing else is read, so the summary cannot name
    another seat's cards — `_view` included: this answers as TEXT, so needs
    neither the view's ids nor its version, and the parameter is here only to
    keep every renderer in this module taking the view first.

    `taxation_owed` replaces the turn line while an exchange has the round
    paused. `current_seat` is None there, so the board's own line reads
    "nobody — no seat is waiting to act", which to a player asking why nothing
    is happening is the least useful true sentence available.

    `prompt_resent` adds the one line that makes the re-issue findable: the
    prompt lands in a DM, and a player who was not told to look there has been
    sent a message they may never see.

    Postcondition: nothing here truncates. The result is a slash RESPONSE, not a
    delivered intent, so it never passes through `compact_if_oversized` — the
    worst case this can reach (eight seats with long display names, full roles,
    a dealt hand and a code) is measured against MAX_MESSAGE_CHARS by a test
    instead, and fits with room to spare.
    """
    seats = [str(player) for player in (public_state.get("seats") or ())]
    pile = dict(public_state.get("pile") or {})
    variant = variant_of(public_state)
    lines = [_board_headline(public_state, game_token)]
    # The settings line, so a player checking the table also sees its TERMS —
    # the rounds, pass behaviour and tax behaviour are as much "what am I in
    # for" as whose turn it is, and this is the recovery command a player
    # reaches for before deciding to stay.
    lines.append(settings_line(public_state))
    if taxation_owed:
        noun = "seat" if taxation_owed == 1 else "seats"
        lines.append(f"{EMOJI_WAITING} Waiting: {taxation_owed} {noun} still "
                     f"to send cards down.")
    else:
        lines.append(_board_turn_line(seats, public_state.get("current_seat")))
    if pile:
        lines.append(_board_pile_line(seats, pile, variant))
    # The board's own roster, byte for byte. Without it the summary named the
    # turn and the pile and nothing else, so a correctly-grinding endgame read
    # as "stuck with a single player left" — the per-seat counts and the
    # "finished" markers are what tell those two apart. Reported from live play.
    #
    # NO `recipient`, deliberately, unlike the turn prompt's roster: that one is
    # an actionable prompt addressed to one seat, so second-personing its own
    # row helps a player find themselves. This is a REPORT on the table, and
    # quoting the board exactly is the property worth having — a test asserts
    # these lines are character-identical to `render_board`'s, which one
    # substituted row would break.
    lines.extend(seats_block(public_state))
    lines.append(f"Your hand: {hand_inline(hand, variant)}" if hand
                 else "Your hand is empty.")
    if prompt_resent:
        lines.append("Your prompt has been re-sent to your DM.")
    return "\n".join(lines)


def seats_block(public_state: dict[str, object],
                recipient: str | None = None) -> list[str]:
    """The seat roster — heading, then one numbered row per seat.

    The SHARED body of the public board and the private turn prompt, which is
    the mechanism behind req~ux.presentation~1's "self-sufficient" clause
    rather than a convenience: a player reported bouncing between the channel
    and their DM to read the table, and two renderers producing the roster
    separately is how one of them ends up saying less than the other after an
    edit nobody mirrored. There is one roster because there is one function.

    `recipient`, when given, is the ONE player rendered in the second person.
    Everything else about their row — the ordinal, the role, the count, the
    turn marker — is what the board would print for them, so the prompt and
    the board differ in exactly the one place a private surface should.

    Precondition: `public_state` is the engine's PUBLIC projection. Every field
    read here is public by construction (seat order, role names announced at
    each round boundary, card COUNTS the board prints, scores from publicly-
    announced finish orders), so no caller can leak a hand through this
    function.
    Postcondition: total. Absent roles, absent counts, absent standings, and
    an absent roster all degrade to shorter rows or no rows rather than
    raising or printing a placeholder — round one has no hierarchy at all
    (D-013), and a lobby has no counts or completed rounds.
    """
    seats = [str(player) for player in (public_state.get("seats") or ())]
    remaining = {str(seat): count for seat, count
                 in dict(public_state.get("cards_remaining") or {}).items()}
    roles = _role_names_by_seat(public_state)
    ranks = _role_ranks_by_seat(public_state)
    points_by_player = _points_by_player(public_state)
    current = public_state.get("current_seat")
    lines = [f"{EMOJI_SEATS} Seats (in seat order, with roles):"
             if roles else f"{EMOJI_SEATS} Seats:"]
    raw_turn_order = public_state.get("turn_order") or ()
    try:
        turn_order = [int(s) for s in raw_turn_order]
    except (TypeError, ValueError):
        turn_order = []
    valid_turn_order = (
        len(turn_order) == len(seats)
        and set(turn_order) == set(range(len(seats)))
    )
    display_indices = (
        turn_order if valid_turn_order else list(range(len(seats)))
    )
    for display_num, index in enumerate(display_indices, start=1):
        player = seats[index]
        who = "you" if recipient is not None and player == recipient else player
        points = points_by_player.get(player, 0)
        score_suffix = f" ({points} {'pt' if points == 1 else 'pts'})"
        parts = [f"{display_num}. {who}{score_suffix}"]
        role_part = _seat_role_part(roles.get(index), ranks.get(index),
                                    len(seats))
        if role_part:
            parts.append(role_part)
        count_part = _seat_count_part(remaining.get(str(index)))
        if count_part:
            parts.append(count_part)
        row = " — ".join(parts)
        if index == current:
            row += f"  {EMOJI_TURN} to act"
        lines.append(row)
    return lines


def _seat_role_part(role: str | None, rank: int | None,
                    seat_count: int) -> str:
    """A seat row's role annotation — the hierarchy badge and the role name.

    Postcondition: "" when the projection names no role for the seat, which is
    every seat of round one (no hierarchy exists yet, D-013) and of a game
    persisted before the field existed. A seat whose role is named but whose
    rank is not keeps the name and loses only the badge.
    """
    if not role:
        return ""
    badge = f"{_role_emoji(rank, seat_count)} " if rank is not None else ""
    return f"{badge}{role}"


def _seat_count_part(count: object) -> str:
    """A seat row's card-count annotation.

    Postcondition: "" when the projection carries no count for the seat, as a
    lobby's does not for any of them.

    A seat that is out reads "finished" rather than "0 cards": it has left the
    round, which is the fact worth reading, and "0 cards" made the end of a
    round look like a table of empty hands.
    """
    if count is None:
        return ""
    if count == 0:
        return "finished"
    return f"{count} {'card' if count == 1 else 'cards'}"


def _role_names_by_seat(public_state: dict[str, object]) -> dict[int, str]:
    """Seat index -> role name, from the projection's `roles` entries.

    Postcondition: total. An absent, empty, or structurally unexpected `roles`
    yields an empty mapping, so the board simply omits role annotations rather
    than raising on a game whose persisted state predates the field.
    """
    out: dict[int, str] = {}
    for role in (public_state.get("roles") or ()):
        if not isinstance(role, dict):
            continue
        try:
            seat = int(role["seat_index"])  # type: ignore[arg-type]
        except (KeyError, TypeError, ValueError):
            continue
        name = str(role.get("role_name") or "")
        if name:
            out[seat] = name
    return out


def _role_ranks_by_seat(public_state: dict[str, object]) -> dict[int, int]:
    """Seat index -> `rank_in_hierarchy`, for the seat-row badge.

    Total on the same terms as `_role_names_by_seat`: anything missing or
    malformed is simply omitted, so a game whose state predates the field
    renders its role NAME with no badge rather than raising.
    """
    out: dict[int, int] = {}
    for role in (public_state.get("roles") or ()):
        if not isinstance(role, dict):
            continue
        try:
            out[int(role["seat_index"])] = int(role["rank_in_hierarchy"])
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _points_by_player(public_state: dict[str, object]) -> dict[str, int]:
    """Player id -> cumulative points, from the projection's `standings`.

    Total on the same terms as `_role_names_by_seat`: anything missing or
    malformed is simply omitted, so a game with no completed rounds or a
    game whose state predates the field shows (0 pts) for every player rather
    than raising. The projection carries `player_id` and `points` only; this
    function extracts them.
    """
    out: dict[str, int] = {}
    for entry in (public_state.get("standings") or ()):
        if not isinstance(entry, dict):
            continue
        try:
            out[str(entry["player_id"])] = int(entry["points"])
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _board_headline(public_state: dict[str, object],
                    game_token: str | None = None) -> str:
    """The board's first line: the variant, the round number when the
    projection carries one (round one and lobbies do not), and the game's short
    code when it has one.

    The code belongs on the CHANNEL surface because that is where a player
    looks it up once their DM has scrolled away — and it is where somebody
    joining is told it. Public by construction: it identifies a game whose
    existence is already the channel's most visible fact.

    Postcondition: a game with no code renders a byte-identical headline to the
    one this board has always produced. That covers every game minted before
    codes existed and any whose mint gave up, and it matters because the board
    is the most frequently posted message in the product.
    """
    headline = f"{EMOJI_GAME} *{public_state.get('variant', '')}*"
    round_number = public_state.get("round_number")
    if round_number is not None:
        headline += f" — round {round_number}"
    if game_token:
        headline += f" · `{game_token}`"
    return headline


def _board_turn_line(seats: list[str], current_seat: object) -> str:
    """Who is to act, named — never a bare seat index. A state between rounds
    or still in the lobby has no seat to act, and says so."""
    if isinstance(current_seat, int) and 0 <= current_seat < len(seats):
        return f"{EMOJI_TURN} Turn: {seats[current_seat]}"
    return f"{EMOJI_WAITING} Turn: nobody — no seat is waiting to act."


def pile_summary(seats: list[str], pile: dict[str, object],
                 variant: Variant | None = None) -> str:
    """The standing pile in words: "{count}×rank {rank}, played by {player}".

    Shared by the board and the turn prompt, so the two cannot describe one
    pile differently. The count is the pile's own, which already INCLUDES any
    wilds played into the set (`engine.trick.apply_play` folds them in before
    storing it), so both surfaces report the size of the set on the table
    rather than the size of its named rank — a distinction that only exists in
    Great Dalmuti, and only while Jesters are in play.

    Postcondition: the attribution is omitted, rather than guessed, when the
    pile names no seat or the roster cannot place it — a caller with no
    projection gets the cards without a name attached.
    """
    rank = pile.get("rank")
    face = (rank_label(variant, int(rank))
            if variant is not None and isinstance(rank, int) else rank)
    line = f"{pile.get('count')}×rank {face}"
    played_by = pile.get("played_by_seat")
    if isinstance(played_by, int) and 0 <= played_by < len(seats):
        line += f", played by {seats[played_by]}"
    return line


def _board_pile_line(seats: list[str], pile: dict[str, object],
                     variant: Variant | None = None) -> str:
    """The pile to beat in words, naming who played it — the public sibling of
    `_pile_line`, which is written in the second person for a turn prompt."""
    if pile.get("is_open", True):
        return f"{EMOJI_PILE_OPEN} Pile: open — the next play may be any legal set."
    return (f"{EMOJI_PILE_LIVE} Pile to beat: "
            f"{pile_summary(seats, pile, variant)}")


def variant_of(public_state: dict[str, object] | None) -> Variant | None:
    """The variant a projection names, or None when it names none.

    Total: every renderer takes its projection from a caller that may have
    none, and a rank rendered without a variant falls back to its number —
    which is Great Dalmuti's own rendering, so the degradation is the
    pre-existing behaviour rather than a placeholder.
    """
    raw = (public_state or {}).get("variant")
    try:
        return Variant(str(raw))
    except ValueError:
        return None


def hand_inline(hand: dict[int, int],
                variant: Variant | None = None) -> str:
    """A hand as a grouped, monospace, one-line list of the actual cards.

    `{5: 1, 9: 2, 12: 4}` renders as ``5 · 9 9 · 12 12 12 12`` — one token per
    CARD, grouped by rank with a separator between groups, wrapped in a code
    span so both Slack and Mattermost draw it monospace.

    Cards rather than counts because a hand is read at a glance: "12 12 12 12"
    shows its weight immediately where "4×rank 12" has to be parsed.

    `variant` decides what a rank is CALLED. Great Dalmuti's ranks are its card
    names, so it renders the numbers and passing None does the same — every
    pre-existing caller is byte-identical. President's ranks 3..15 are an
    ENCODING of 3-10/J/Q/K/A/2 (`engine.deck.rank_label`), so without the
    variant a hand of two Queens printed `12 12` and the deuce printed `15`.
    Reported from live play.

    What a player reads is still what they type: the typed `play` and `tax`
    grammars accept the face a surface printed as well as the internal number
    (`engine.deck.rank_from_label`). Neither deck models suits — GD is ranks
    1-12 with rank n appearing n times plus two Jesters, President is 13 ranks of
    four (PR-002) — so standard playing-card art would imply a structure
    neither game has.
    """
    if not hand:
        return ""
    def face(rank: int) -> str:
        return rank_label(variant, rank) if variant is not None else str(rank)

    return "`" + " · ".join(
        " ".join([face(rank)] * int(count))
        for rank, count in sorted(hand.items())) + "`"


def wild_legend(hand: dict[int, int],
                variant: Variant | None) -> str:
    """The one-line reminder that a held `13` is wild, or "" when it does not
    apply.

    A Great Dalmuti `13` IS a Jester, but the hand renders bare numbers, so a
    player holding a `13` has no way to connect it to the wild card the rules
    digest names. This line closes that gap on the surfaces where the hand is
    already in view. Empty for President (no wilds) and for a hand holding no
    Jester — the reminder is for the holder, at the moment of choosing.
    """
    if variant is not None and variant is not Variant.GREAT_DALMUTI:
        return ""
    if JESTER_RANK not in hand:
        return ""
    return (f"`{JESTER_RANK}` is a Jester — wild. Add it to any set to reach "
            f"the count; alone, a `{JESTER_RANK}` is the weakest card.")


def render_hand(view: GameView, hand: dict[int, int],
                variant: Variant | None = None) -> ViewIntent:
    """Render one player's private hand view.

    Precondition: `view.audience_id` owns `hand`.
    Postcondition: audience is PRIVATE and `recipient_id` is the owning player;
    a hand intent is never returned with a PUBLIC audience.
    Postcondition: cards are grouped by rank with counts, never listed as
    instances.
    Postcondition: `view.text`, when set, is carried ABOVE the hand — a note
    about why the hand is being shown, such as what taxation just moved. It
    belongs on this surface rather than an ANNOUNCEMENT (which is PUBLIC and
    would publish the cards) or a TURN_PROMPT (which is not the seat's turn and
    renders as one). Showing the note beside the resulting hand is also simply
    better than either alone: the player sees what left, what arrived, and what
    they now hold in one message.
    """
    grouped = hand_inline(hand, variant) or "(empty)"
    body = f"Your hand: {grouped}"
    legend = wild_legend(hand, variant)
    if legend:
        body = f"{body}\n{legend}"
    text = f"{view.text}\n{body}" if view.text else body
    return ViewIntent(
        kind="hand", audience=Audience.PRIVATE, channel_id=view.game_id,
        recipient_id=view.audience_id, text=text,
        actions=(), game_version=view.game_version, variant=variant,
    )


def render_play_ack(rank: int, count: int, wilds: int,
                    remaining: dict[int, int] | None,
                    variant: Variant | None = None) -> str:
    """The acting player's acknowledgement for an accepted play.

    A play's ack is the one message the platform puts in front of the actor at
    the moment they act — the hand DM and the board follow it, and on
    Mattermost the press REWRITES the prompt that listed the cards, so a
    four-word ack naming none of them leaves a player unable to see their own
    last move. Both halves are named here in `hand_inline`, the shape the
    prompt, the pile and the hand all use.

    Postcondition: `remaining=None` mentions no remainder at all, and `{}`
    says the hand is empty in WORDS. The two are different facts — "nothing
    told me what is left" against "you have nothing left" — and going out is
    the most consequential thing a play can do, so it is the sentence's
    subject rather than an empty rendering at the end of one.

    None is a live path, not a defensive one: a play REPLAYED from its event
    receipt is answered without applying anything or loading any state, so no
    post-play hand exists to report (`commands.Dispatch.hand_after_play`).
    Saying only what was played is the truthful answer there — the table has
    moved on since, and a hand read now would not be the one that play left.
    Postcondition: the result never matches a hand render. The live harness
    (`scripts/mm_demo_game.py`) parses DMs for ``Your hand: `…` `` to run its
    hand-conservation check, so an ack in that shape would feed the check a
    pre-play snapshot under the ack's own timestamp and fail a correct game.
    "You have left" carries the same meaning and cannot be read as a hand.
    """
    played = hand_inline({rank: count}, variant)
    if wilds:
        played += f" plus {wilds} wild{'s' if wilds > 1 else ''}"
    if remaining is None:
        return f"You played {played}."
    if not remaining:
        cards_played = count + wilds
        return (f"You played {played} — "
                f"{'those were your last cards' if cards_played > 1 else 'that was your last card'}.")
    return (f"You played {played}. You have left "
            f"{hand_inline(remaining, variant)}.")


def render_rules(view: GameView, digest_text: str) -> ViewIntent:
    """Render the variant's rules digest as a private, requester-addressed view.

    Postcondition: audience is PRIVATE and `recipient_id` is the requester;
    a rules intent is never returned with a PUBLIC audience.
    Postcondition: `digest_text` is carried verbatim and the intent has no
    actions -- a rules request is read-only. MAX_MESSAGE_CHARS does not bite
    here even though the vendored digests run to ~24 KB: a rules intent has
    no actions, so it is delivered as plain text rather than as a section
    block, and the platform's plain-text limit is well above the budget that
    governs the interactive surfaces. The read-only digest is deliberately
    exempt from that budget rather than degraded by `compact_if_oversized`
    (decision, 2026-07-31: truncating it mid-clause would break a feature
    that works today to satisfy a budget written for a different surface).
    """
    return ViewIntent(
        kind="rules", audience=Audience.PRIVATE, channel_id=view.game_id,
        recipient_id=view.audience_id, text=digest_text,
        actions=(), game_version=view.game_version,
    )


MAX_UNLOCKS_LISTED = 10
"""How many badges one unlock notice names before it points at the browse
command instead.

A game-ending commit folds every seat's round and lifetime counters at once and
can cross several bars in one write, so the notice needs a bound. Ten keeps the
widest possible notice inside `MAX_MESSAGE_CHARS` with room to spare while still
naming, in practice, every badge any single commit awards."""


def render_achievement_unlocks(badges: "tuple | list") -> str:
    """The private notice naming the badges one commit just earned.

    Text only: the caller wraps it in a `Surface.RULES` view, which
    `render_rules` delivers verbatim, PRIVATE, addressed to the earner and
    carrying no actions. The hand surfaces are wrong for it — both print the
    seat's cards under the view's text, which is noise on an unlock, false at
    game over, and the exact shape the live harness parses out of every DM for
    its deck-conservation check.

    `badges` are `achievements.Achievement` records, read structurally (emoji,
    name, description) rather than imported: this module renders and does not
    know what a badge is, and an import here would be a dependency edge in the
    direction nothing needs.

    Postcondition: the header alone for an empty list — route never emits a
    notice for no badges, and a renderer that raised on one would make that a
    precondition nothing states.
    Postcondition: at most `MAX_UNLOCKS_LISTED` badges are named, with the
    remainder counted and pointed at the browse command.
    """
    listed = list(badges)
    lines = [f"{EMOJI_WINNER} Achievement unlocked!"]
    lines += [f"{badge.emoji} **{badge.name}** — {badge.description}"
              for badge in listed[:MAX_UNLOCKS_LISTED]]
    overflow = len(listed) - MAX_UNLOCKS_LISTED
    if overflow > 0:
        lines.append(f"…and {overflow} more — `/dalmuti achievements`")
    return "\n".join(lines)


EMOJI_LOCKED = "🔒"
EMOJI_EARNED = "✅"
LOCKED_PLACEHOLDER = "???"
"""What a secret badge is called until it is earned. Decoration and placeholder
together carry no meaning the hint beside them does not state — an earned row
says so in bold and a locked one states its measure or its hint."""

_CATEGORY_INDEX_FOOTER = "`/dalmuti achievements` lists every category."
_NOTHING_YET = "No badges yet — finish a game and the first ones arrive in a DM."

_ARTICLE = "the"
_CATEGORY_WORDS = re.compile(r"[^a-z0-9]+")


def _category_slug(name: str) -> str:
    """A category name reduced to the words a player would type.

    Punctuation and case go, and a LEADING article goes with them: two of the six
    names carry one, and nobody types "the" to reach a page. An article anywhere
    else stays, because "Climbing the Ladder" is one phrase.
    """
    words = [word for word in _CATEGORY_WORDS.split(name.casefold()) if word]
    if len(words) > 1 and words[0] == _ARTICLE:
        del words[0]
    return " ".join(words)


def category_named(text: str, categories: "tuple | list") -> str | None:
    """The category a typed argument names, or None for blank and unrecognized.

    Public because it is the browse verb's whole argument grammar and the ack
    path's tests read it directly. None is not an error: the caller answers with
    the summary, which is the page that names what the categories are.

    Matching is by slug equality first, then by a UNIQUE slug prefix — which is
    what makes the one-word command each summary line prints ("court",
    "shedding") reach its page. An ambiguous prefix resolves to nothing rather
    than to whichever category happened to come first.
    """
    wanted = _category_slug(text)
    if not wanted:
        return None
    for name in categories:
        if _category_slug(name) == wanted:
            return name
    matches = [name for name in categories
               if _category_slug(name).startswith(wanted)]
    return matches[0] if len(matches) == 1 else None


def render_achievements_page(rows: "tuple | list", categories: "tuple | list",
                            *, category: str = "",
                            claim_seqs: "dict | None" = None) -> str:
    """One player's badges: the index, or one category's rows.

    `rows` are `contracts.AchievementRow` values from `achievements.evaluate`.
    The contract is all this module knows about a badge — it renders the eleven
    fields and asks the catalog nothing. `categories` is the catalog's own
    listing order, passed in for the same reason: the order is an editorial
    choice the catalog owns, and deriving it here from the rows' first
    appearance would let a badge insertion silently reorder the page.

    Two pages, because fifty-nine three-state rows are roughly twice
    `MAX_MESSAGE_CHARS` and this text is a slash RESPONSE — it never passes
    through `compact_if_oversized`, so an oversized page is a page the platform
    truncates mid-row. The summary carries the totals and the command that opens
    each category; a named category carries its rows.

    Postcondition: blank and unrecognized categories render the summary — there
    is no refusal path, because a player who mistyped is best answered by the
    page that lists what there is.
    Postcondition: the result fits `MAX_MESSAGE_CHARS`, trimming rows and
    counting the remainder rather than overflowing.
    """
    named = category_named(category, categories)
    if named is None:
        return _achievements_summary(rows, categories, claim_seqs or {})
    return _achievements_category(rows, named)


def _achievements_summary(rows: "tuple | list", categories: "tuple | list",
                          claim_seqs: dict) -> str:
    earned = sum(1 for row in rows if row.earned)
    header = (f"{EMOJI_WINNER} Your achievements — {earned} of {len(rows)} "
              f"earned.")
    lines = _latest_unlock_lines(rows, claim_seqs, earned)
    for name in _category_order(rows, categories):
        mine = [row for row in rows if row.category == name]
        lines.append(
            f"- {name} — {sum(1 for row in mine if row.earned)} of "
            f"{len(mine)} · `/dalmuti achievements {_category_slug(name).split()[0]}`")
    return _fit_page(header, lines)


def _latest_unlock_lines(rows: "tuple | list", claim_seqs: dict,
                         earned: int) -> list[str]:
    """The one badge to name at the top of the summary, if there is one.

    Ordered by `claim_seq` and never by a timestamp: a commit that crosses
    several bars writes every claim under one clock, so only the sequence can say
    which came last. A claim naming a badge the catalog no longer carries is
    skipped — there is no row to render it from.

    The nudge for a player with nothing takes its place, but ONLY when nothing is
    earned: printing it over a headline that counts a badge would have the page
    contradict itself.
    """
    by_key = {row.key: row for row in rows}
    claimed = sorted(((int(seq), key) for key, seq in claim_seqs.items()
                      if key in by_key), reverse=True)
    if claimed:
        row = by_key[claimed[0][1]]
        return [f"Latest unlock: {row.emoji} **{row.name}** — "
                f"{row.description}"]
    return [] if earned else [_NOTHING_YET]


def _category_order(rows: "tuple | list",
                    categories: "tuple | list") -> list[str]:
    """The declared order, then any category the rows carry that it does not.

    A row whose category is not in the catalog's list is a defect the gate test
    catches; printing it last is what keeps this renderer total in the meantime,
    so no badge can go missing from a page without anyone seeing it.
    """
    order = [name for name in categories
             if any(row.category == name for row in rows)]
    for row in rows:
        if row.category not in order:
            order.append(row.category)
    return order


def _achievements_category(rows: "tuple | list", name: str) -> str:
    mine = [row for row in rows if row.category == name]
    header = (f"{EMOJI_WINNER} {name} — "
              f"{sum(1 for row in mine if row.earned)} of {len(mine)} "
              f"earned.")
    return _fit_page(header, [_achievement_line(row) for row in mine],
                     _CATEGORY_INDEX_FOOTER)


def _achievement_line(row: AchievementRow) -> str:
    """One badge in one of its three states.

    A locked secret prints the lock, the placeholder and the hint — and it can
    print no more than that, because `achievements.evaluate` blanks the prose of
    a secret it has not earned. Bold is the earned marker, so a locked badge
    never wears it.
    """
    if row.earned:
        return (f"{row.emoji} **{row.name}** — {row.description} "
                f"{EMOJI_EARNED}")
    if row.secret:
        hint = row.hint.strip()
        return (f'{EMOJI_LOCKED} {LOCKED_PLACEHOLDER} — "{hint}"' if hint
                else f"{EMOJI_LOCKED} {LOCKED_PLACEHOLDER}")
    return (f"{row.emoji} {row.name} — {row.description} "
            f"({row.progress_label})")


def _fit_page(header: str, lines: "tuple | list", footer: str = "") -> str:
    """Header, as many lines as the budget holds, then the footer.

    The trim is what makes the budget a property of the renderer rather than of
    the catalog: no category is wide enough to reach it today (the largest is
    eighteen badges), and a nineteenth badge landing in one must cost the page
    its last rows rather than cost the player a message the platform cuts
    mid-word.

    Postcondition: within `MAX_MESSAGE_CHARS` for any number of lines. The header
    and footer are the one thing it cannot trim, and neither carries player
    input — the header's only variable is a category name, out of the catalog's
    own list.
    """
    kept: list[str] = []
    used = len(header) + (len(footer) + 1 if footer else 0)
    for index, line in enumerate(lines):
        remaining = len(lines) - index
        overflow = f"…and {remaining} more than one message holds."
        if used + len(line) + 1 + len(overflow) + 1 > MAX_MESSAGE_CHARS:
            kept.append(overflow)
            break
        kept.append(str(line))
        used += len(line) + 1
    return "\n".join([header, *kept] + ([footer] if footer else []))


def _set_played(play: object, variant: Variant | None = None) -> str:
    """The cards one logged play put on the table, wilds NAMED beside the set.

    A set's size on the table is its natural cards plus its wilds
    (`engine.trick.apply_play`: `total = count + wilds`) — the pile line and
    the board report that total. Naming the halves rather than folding the
    wilds into the count keeps the row the same size while never printing a
    hand the deck cannot hold: the single `1` plus a Jester wild renders as
    `` `1` plus 1 wild``, where folding printed `` `1 1`` — a second natural 1
    that does not exist, read from live play as a deck bug. The phrasing is
    `render_play_ack`'s, so the actor's own DM and every later reader of the
    log describe the same event in the same words.

    Postcondition: "" when the row names no cards. A row with no `wilds` at
    all — written before the log recorded them — names no wilds and renders
    at its natural count, exactly as it always has.
    """
    rank = getattr(play, "rank", None)
    count = int(getattr(play, "count", 0) or 0)
    if rank is None or not count:
        return ""
    text = hand_inline({int(rank): count}, variant)
    wilds = int(getattr(play, "wilds", 0) or 0)
    if wilds:
        text += f" plus {wilds} wild{'s' if wilds > 1 else ''}"
    return text


_RECAP_HEADING = "What you missed:"
"""The recap's heading. It says what the window IS rather than where it
starts, because a seat that has not acted this round has no last turn and
still gets a window: `_plays_missed_by` anchors at sequence 0 for it."""

_RECAP_CUT = "…newer plays not shown"
"""The row cap's elision marker. Worded rather than a bare ellipsis: it is the
recap's LAST line, and `compact_if_oversized` appends a bare "…" to a text it
severed — two different facts must not render as the same glyph. Unnumbered
because `plays_from` reports the cut as a flag, not a count."""


@dataclass(frozen=True)
class _RecapContext:
    """Everything the recap needs BESIDES the rows: who is reading, how cards
    are named, where the reader's own turn sits, and what the tricks number
    from. One value rather than five parameters threaded through every helper,
    because they are read together on every row and never independently.
    """

    seats: tuple[str, ...] = ()
    recipient: str | None = None
    variant: "Variant | None" = None
    watermark: int | None = None
    lead_sequences: "tuple | None" = None

    def named(self, index: int) -> str:
        """The seat as this recipient reads it — themselves as "you"."""
        if not 0 <= index < len(self.seats):
            return f"seat {index}"
        return ("you" if self.seats[index] == self.recipient
                else self.seats[index])

    def trick_label(self, starts_at: int, is_last_turn: bool) -> str:
        """The block's own heading, numbered from the lead basis."""
        number = (bisect_right(self.lead_sequences, starts_at)
                  if self.lead_sequences is not None else None)
        label = (f"Trick {number}" if number is not None and number >= 1
                 else "Trick")
        if is_last_turn:
            label += " (Your Last Turn)"
        return f"**{label}**"


def _seat_names(table: dict[str, object] | None) -> tuple[str, ...]:
    """The roster as strings, the one form the recap compares against."""
    return tuple(str(s) for s in ((table or {}).get("seats") or ()))


def _recap_row(play: object, who: str,
               variant: "Variant | None") -> str:
    """One play-log row as the single line the recap gives it.

    Wording only — the caller owns which trick the line lands in, because a
    LEAD's text says nothing about the boundary it opens.
    """
    action = str(getattr(play, "action", ""))
    if action in ("auto_pass", "pass"):
        return ("the table passed for you"
                if action == "auto_pass" and who == "you"
                else f"{who} passed")
    return f"{who} {_set_played(play, variant)}".strip()


def _recap_blocks(recent: "tuple | None",
                  context: "_RecapContext") -> "list[str]":
    """What the table did since this seat last acted, oldest trick first.

    ONE BLOCK PER TRICK: a bold label line, then one line per row that trick
    holds. Blocks rather than a joined string because the trick — not the
    line — is the unit the budget fit drops, and a trick spans several lines.

    Postcondition: [] when nothing was missed, so the caller renders no
    message at all rather than an empty heading.

    Cards are rendered with `hand_inline`, the same shape the pile and the hand
    use, so a player compares like with like instead of translating between
    three notations in one message.

    Postcondition: blocks are numbered and oldest-first, and the rows WITHIN
    a block are chronological too — the recap reads downward in the order the
    round happened, from the seat's own last turn to the trick it is being
    asked to answer, which sits last and so directly above the prompt
    delivered after it.
    Postcondition: ONE LINE PER ROW — a player scanning for what beat what
    reads a column of plays, not a "·"-joined stream they must parse back into
    events. The label carries the bold, so the trick boundaries are findable
    at a glance in a column that would otherwise be uniform.
    A row the log marked as a LEAD both closes the trick it interrupts — with
    the winner's name, which concludes it — and opens the next one. The winner
    is the seat of the previous PLAY row in the same window — what
    `last_seat_to_play` meant at the moment of the lead — and is omitted when
    the window starts after it, rather than guessed from the leader (GD-040
    sends the lead clockwise when the winner has gone out, so the two are not
    always the same seat).
    Postcondition: the trick holding the seat's own last turn (the row whose
    sequence is the watermark) is marked (Your Last Turn); a seat that has
    never acted this round gets no marker. The window already INCLUDES that
    row — the caller widened the watermark by one sequence for exactly this.
    Postcondition: each trick is numbered from the lead basis
    (`lead_sequences`, the round's lead rows' sequences): the number of the
    trick a group belongs to is the count of lead sequences at or below the
    group's first row — absolute per-round numbers that stay correct even
    when the window is capped and the live trick is not in it. A None basis
    (the log could not be read, or the round's rows predate lead recording)
    renders the same oldest-first shape with bare Trick labels — the recap
    degrades, never the prompt.
    Newlines are literal, and both adapters carry `intent.text` into the
    outbound payload unaltered, so the layout survives to the player.
    Postcondition: a pass the table made for ANOTHER seat is indistinguishable
    from one that seat chose. The log keeps the distinction (`commands.
    _play_log_action`) and the recap withholds it, because naming it reports
    the seat's cards: the no-legal-play cascade (`commands._seat_must_pass`)
    fires exactly when a seat holds nothing that beats the pile, so a line
    marking it tells every later reader what that seat could not do. A chosen
    pass carries no such tell — the digest permits passing while holding a
    legal play — so collapsing the two leaves every pass equally unreadable.
    Postcondition: the RECIPIENT's own skip is named, in the second person.
    That line is theirs alone, so it tells no opponent anything, and it is the
    only notice they get: an auto-pass leaves the seat's watermark where it was
    (`engine.game.apply_command`) so that this recap reaches them, and rendered
    as their own pass it would state something they did not do.
    Postcondition: total over the action vocabulary. A row carrying only the
    "play"/"pass" values written before the vocabulary widened renders exactly
    as it did then — flat, unmarked — which is what makes widening it in place
    safe against the production log.
    """
    if not recent:
        return []
    tricks: list[list[str]] = [[]]
    trick_is_last_turn: list[bool] = [False]
    # Parallel to `tricks`: each group's first row's sequence — the input the
    # lead basis numbers from. The initial group keeps -1 until its first
    # row; a lead opening a new group appends that lead's sequence.
    trick_starts: list[int] = [-1]
    last_to_play: int | None = None
    for play in recent:
        index = int(getattr(play, "seat_index", -1))
        sequence = int(getattr(play, "sequence", 0) or 0)
        action = str(getattr(play, "action", ""))
        row = _recap_row(play, context.named(index), context.variant)
        if trick_starts[-1] == -1:
            trick_starts[-1] = sequence
        if action == "lead":
            if last_to_play is not None:
                tricks[-1].append(
                    f"{context.named(last_to_play)} won the trick")
            tricks.append([row])
            trick_is_last_turn.append(False)
            trick_starts.append(sequence)
        else:
            tricks[-1].append(row)
        # A lead's marker belongs to the group it just OPENED — the check
        # after the branch, not before it: marking first would land the
        # marker on the trick the lead closed.
        if context.watermark is not None and sequence == context.watermark:
            trick_is_last_turn[-1] = True
        # A PASS is not a play, so it never becomes the trick's winner: the
        # winner named at the next lead is the seat that last put cards down.
        if action not in ("auto_pass", "pass"):
            last_to_play = index
    return [
        "\n".join([context.trick_label(trick_starts[i],
                                       trick_is_last_turn[i]), *group])
        for i, group in enumerate(tricks) if group
    ]


def _recap_text(blocks: "list[str]", cut: bool, omitted: int = 0) -> str:
    """The recap's whole text from its trick blocks.

    The one place the recap's line layout is assembled, so the fit measures
    exactly the string that will be delivered rather than an approximation of
    it, and the two elisions cannot drift to the wrong ends.
    """
    if not blocks:
        return ""
    parts = [_RECAP_HEADING]
    if omitted:
        parts.append(_recap_omission(omitted))
    parts.extend(blocks)
    if cut:
        parts.append(_RECAP_CUT)
    return "\n".join(parts)


def render_recap(view: GameView, recent: "tuple | None",
                 table: dict[str, object] | None,
                 recipient: str | None = None,
                 variant: Variant | None = None,
                 watermark: int | None = None,
                 lead_sequences: "tuple | None" = None,
                 cut: bool = False) -> ViewIntent:
    """Render the private since-your-last-turn recap as its own message.

    The same window `_plays_missed_by` anchors for the prompt, rendered by
    the same `_recap_blocks`, but delivered beside the prompt instead of
    inside it: an inline recap competed with the hand, the wild legend and
    the typed-command hint for one message budget, and `compact_if_oversized`
    trims from the tail — so a long recap pushed the actionable lines off
    the end of the prompt (req~ux.presentation~1's self-sufficiency now
    belongs to the prompt+recap PAIR).

    Postcondition: audience is PRIVATE and there are no actions — the recap
    is read, never answered; the answer is the prompt it precedes.
    Postcondition: with the delivery seam's game-line stamp on top, the
    delivered message is within MAX_MESSAGE_CHARS by construction. When the
    window's tricks overflow that budget, whole OLDEST trick groups are
    elided and counted in a printed line ("…N earlier tricks omitted") under
    the heading, following `_fit_page`'s discipline — the elision is never
    silent, and the newest trick, the one the player must answer, is never
    dropped. A recap the row cap already cut keeps its `_RECAP_CUT` line: the
    two elisions name opposite ends of the window and print at opposite ends
    of the message, each against the end it describes.
    """
    blocks = _recap_blocks(recent, _RecapContext(
        _seat_names(table), recipient, variant, watermark, lead_sequences))
    return ViewIntent(
        kind="recap", audience=Audience.PRIVATE, channel_id=view.game_id,
        recipient_id=view.audience_id, text=_fit_recap(blocks, cut),
        actions=(), game_version=view.game_version, variant=variant)


# The delivery seam stamps every private message with a game line AFTER the
# renderer fits it (`named_for_game` below, applied by `http_api.render_view`).
# A recap fitted to the budget itself would overflow once that line lands on
# top, and `compact_if_oversized` restores the budget by severing the tail
# mid-line — exactly where the printed omission count lives. The fit
# therefore reserves the stamp's longest shape: a 32-char `uuid4().hex` id
# names a longer line than any minted code.
_STAMP_HEADROOM = len(f"{EMOJI_GAME} Game `{'0' * 32}`\n")


def _fit_recap(blocks: "list[str]", cut: bool) -> str:
    """Drop whole oldest tricks until the recap fits the message budget with
    the delivery seam's game-line stamp reserved on top of it.

    Drops whole BLOCKS, not lines: a trick spans a label and one line per row,
    so trimming by line would sever a trick's rows from the label that names
    them and leave the printed count naming tricks it had not dropped. The
    oldest are at the head, so the trim takes from the front and the count
    lands under the heading, where the tricks it replaced were.

    The cut marker is not a droppable block: it names rows the row cap
    dropped, which no amount of eliding here can restore.

    A trick can outgrow the budget ON ITS OWN — a seat that passed is offered
    the turn again in the same trick, so one trick holds no fixed number of
    rows and the caller's 200-row window can land entirely inside one. Dropping
    blocks cannot help there (dropping the last one leaves nothing), so the
    last trick standing is fitted by its ROWS instead, oldest first, counted in
    its own printed line. Without it the seam's `compact_if_oversized` severs
    the tail — which is the newest trick, the one the player must answer.
    """
    budget = MAX_MESSAGE_CHARS - _STAMP_HEADROOM
    text = _recap_text(blocks, cut)
    if len(text) <= budget:
        return text
    omitted = 0
    while len(blocks) > 1 and len(_recap_text(blocks, cut, omitted)) > budget:
        blocks = blocks[1:]
        omitted += 1
    text = _recap_text(blocks, cut, omitted)
    if len(text) <= budget:
        return text
    return _recap_text([_fit_one_trick(blocks[0], budget, cut, omitted)],
                       cut, omitted)


def _fit_one_trick(block: str, budget: int, cut: bool, omitted: int) -> str:
    """Drop a lone over-budget trick's OLDEST rows until its recap fits.

    The label is kept and the count of dropped rows is printed where they
    were, so the elision reads in the same shape as the block-level one and
    the newest rows — the state the player is answering — always survive.
    """
    label, *rows = block.split("\n")
    dropped = 0
    while len(rows) > 1:
        rows = rows[1:]
        dropped += 1
        fitted = "\n".join([label, _recap_row_omission(dropped), *rows])
        if len(_recap_text([fitted], cut, omitted)) <= budget:
            return fitted
    return "\n".join([label, _recap_row_omission(dropped), *rows])


def _recap_omission(count: int) -> str:
    return f"…{count} earlier trick{'s' if count > 1 else ''} omitted"


def _recap_row_omission(count: int) -> str:
    return (f"…{count} earlier play{'s' if count > 1 else ''} "
            f"in this trick omitted")


def _typed_play_command(token: str, rank: object = None,
                        variant: Variant | None = None) -> str:
    """The ready-to-type `play` command for THIS game, as a code span.

    The trailing game id is the load-bearing part. A turn prompt is a private
    DM (req~q.security~1), a DM holds no game of its own, and `commands.route`
    resolves an unqualified slash command against the channel it was typed in —
    so the bare `play` this note used to advertise answered "no active game in
    this channel" on the one surface that advertised it. Naming the game is
    what makes the printed command work where it is printed.

    `rank` is filled in once the picker has taken it, leaving only the count to
    type; the placeholder stands while the rank is still the player's to choose.
    The optional wilds count sits between the count and the game token, so a
    wild-assisted set the buttons no longer show (the picker's overflow, the
    count step's overflow) stays expressible in the typed fallback the note
    advertises. President has no wild rank, so its prompts name no wilds token.
    """
    wilds = " [wilds]" if variant is not Variant.PRESIDENT else ""
    return (f"`/dalmuti play {'<rank>' if rank is None else rank} "
            f"<count>{wilds} {token}`")


def _typed_hint(token: str, overflow: str = "",
                variant: Variant | None = None) -> str:
    """The standing offer to type this turn instead of clicking it.

    Every prompt carries it, not only the degraded ones. It used to appear only
    when the rank picker overflowed, so a player who preferred to type — the
    buttons are awkward on some clients, and a player who already knows the set
    they want does not need a picker — had no way to discover the command
    existed at all. Reported from live play.

    Postcondition: "" when `overflow` is non-empty. One hint per prompt, and
    the most specific wins: the overflow lines already print this same command
    with the rank filled in AND say exactly what is out of reach, so printing
    both would show the command twice, differing only in being less useful.
    """
    if overflow:
        return ""
    return (f"{EMOJI_TYPED} Or type: "
            f"{_typed_play_command(token, variant=variant)} — "
            f"works here in this DM.")


def render_turn_prompt(view: GameView, hand: dict[int, int],
                       legal_plays: tuple[PlayProposal, ...],
                       pile: dict[str, object] | None = None,
                       picked_rank: int | None = None,
                       table: dict[str, object] | None = None,
                       trick_number: int | None = None,
                       game_token: str | None = None) -> ViewIntent:
    """Render the private, actionable turn prompt.

    Postcondition: the prompt MIRRORS the public board. The seat roster comes
    from `seats_block` and the pile's wording from `pile_summary` — the board's
    own functions, not copies — so the two surfaces cannot drift apart by one
    of them being edited, which is what "self-sufficient" has to mean for a
    player who reported bouncing between the channel and their DM to read the
    table (req~ux.presentation~1). Three things differ, all because this
    surface is private and addressed to one seat: the recipient's own row reads
    "you", the pile line puts the cards inline ahead of the board's wording,
    and an open pile is described in the second person. There is no
    variant/round headline: the header states the round instead, and the
    merged Current-Trick header under the pile has no board counterpart at
    all — the channel sees every play as it happens, so only the DM, read
    once per turn, needs the trick assembled in one place.
    Postcondition: the text names the pile to beat (or that the seat may lead),
    so the prompt is self-sufficient (req~ux.presentation~1, feat.pacing).
    Postcondition: every shape leads with `_prompt_header` and closes with a
    caption naming what to do — "Choose your play:", "Pick a rank, then a
    count:", "Rank {r} — choose how many:", or the sentence a seat with no
    legal reply gets. The buttons hang off that caption; a shape without one
    renders controls under the hand with nothing joining them.
    Postcondition: up to MAX_PROMPT_ACTIONS legal plays are carried directly as
    machine-token actions ("play {rank}:{count}[:{wilds}]"), each recoverable to
    a (rank, count) by the platform parsers, playable in at most two
    interactions (req~q.usability~1).
    Postcondition: when the legal-play set exceeds MAX_PROMPT_ACTIONS the prompt
    degrades to a rank-picker ("pick {rank}") showing up to MAX_PROMPT_ACTIONS
    ranks; ranks beyond that budget remain playable via the text `play` command,
    which the prompt prints in full through `_typed_play_command` — game id and
    all, because the prompt is a DM and the bare command does not resolve
    there. Printed only when something is actually out of reach, so a prompt
    whose every legal play is a button carries no standing instruction to type.
    Postcondition: when `picked_rank` is set this is the picker's SECOND step,
    so it always carries `play` tokens and never degrades to another picker —
    that is what bounds the interaction at two (req~q.usability~1's oversized-
    option-set obstacle: "a structured picker — rank, then count").
    Postcondition: the since-your-last-turn recap is NOT in this message —
    it is its own private surface (`render_recap`) delivered immediately
    before this prompt, so history length never competes with the hand, the
    legend and the typed hint for this message's budget.
    """
    # The game's short code when it has one, its hex id otherwise. A player
    # retypes this from a DM, and 32 characters of hex is not a thing anyone
    # carries across to a keyboard (`gamecode`).
    token = game_token or view.game_id
    variant = variant_of(table)
    header = _prompt_header(table)
    pile_line = _pile_line(pile, (table or {}).get("seats"), variant,
                           trick_number=trick_number)
    # The board's own roster, rendered by the board's own function. Everything
    # in it is public — seat order, the roles announced at each round boundary,
    # the card COUNTS the board prints — so it leaks nothing here, and it is
    # most of what a player was leaving the DM to read.
    roster = seats_block(table, view.audience_id) if table else []

    def _lines(*rest: str) -> str:
        """Assemble the prompt, dropping any line that has nothing to say.

        Joined rather than interpolated so an absent table contributes no
        blank line — the caller that has no projection simply gets a shorter
        prompt, never a gap.
        """
        return "\n".join(
            [x for x in (header, pile_line, *roster,
                         hand_line, wild_legend(hand, variant), *rest) if x])

    hand_line = (f"Your hand: {hand_inline(hand, variant)}" if hand
                 else "Your hand is empty.")
    # Mid-trick a seat may ALWAYS pass, so the prompt always offers it —
    # appended after the plays, and offered even when there are none. Found by
    # playing a real game: a lone rank 1 is unbeatable, so the next seat's
    # prompt carried an empty action list, and the table sat until the 48h
    # stall auto-pass from an entirely ordinary play. Passing had never been a
    # button at all, only `/dalmuti pass`, which a button-driven game cannot do.
    #
    # Not offered when the pile is OPEN: leading is a play, not a reply, so a
    # pass there is a move the engine must refuse — the same "controls that
    # exist only to deny you" defect K-11(b) fixed for off-turn prompts.
    can_pass = bool(pile) and not pile.get("is_open", True)
    if picked_rank is not None:
        chosen = tuple(play for play in legal_plays if play.rank == picked_rank)
        shown = chosen[:MAX_PROMPT_ACTIONS]
        actions = tuple(_play_token(play) for play in shown)
        if not chosen:
            # The typed route matters MOST here: this shape carries no play
            # buttons at all, so it is the only way left to act.
            text = _lines(f"Rank {_face(variant, picked_rank)} is no longer "
                          f"playable — the table moved. Ask for your turn "
                          f"prompt again.",
                          _typed_hint(token, variant=variant))
        else:
            # An overflow note goes ABOVE the caption and the standing typed
            # hint below it. The note is CONTEXT for the choice the caption
            # asks for — what is out of reach and how to reach it — so it reads
            # before the instruction; the hint is an alternative to the buttons
            # rather than context for them, so it sits under the caption they
            # attach to. `_typed_hint` suppresses itself whenever a note is
            # present, so the two never appear together.
            overflow = ""
            if len(chosen) > len(shown):
                overflow = (f"({len(chosen) - len(shown)} larger sets of rank "
                            f"{_face(variant, picked_rank)} remain — type "
                            f"{_typed_play_command(token, _face(variant, picked_rank), variant)} "
                            f"here in this DM.)")
            text = _lines(overflow,
                          f"Rank {_face(variant, picked_rank)} — choose how "
                          f"many:",
                          _typed_hint(token, overflow, variant))
    elif prompt_needs_picker(legal_plays, MAX_PROMPT_ACTIONS):
        ranks = sorted({play.rank for play in legal_plays})
        actions = tuple(f"pick {rank}" for rank in ranks[:MAX_PROMPT_ACTIONS])
        overflow = ""
        if len(ranks) > MAX_PROMPT_ACTIONS:
            overflow = (f"Showing {MAX_PROMPT_ACTIONS} of {len(ranks)} playable "
                        f"ranks; type {_typed_play_command(token, variant=variant)} here "
                        f"in this DM to play any other.")
        text = _lines(overflow, "Pick a rank, then a count:",
                      _typed_hint(token, overflow, variant))
    else:
        actions = tuple(_play_token(play) for play in legal_plays)
        text = (_lines("Choose your play:", _typed_hint(token, variant=variant))
                if legal_plays
                # A seat with no legal reply used to be told "Your turn:" and
                # shown nothing — the state that deadlocked a real game before
                # the pass button existed. Say what is actually true — and do
                # NOT offer the typed route: this shape has just said nothing
                # in the hand beats the pile, so a way to type a play is an
                # instruction that exists only to be refused, the same defect
                # the pass button and the off-turn prompt each fixed once.
                else _lines("Nothing in your hand beats that. "
                            "You can only pass."))
    if can_pass:
        actions = actions + ("pass",)
    return ViewIntent(
        kind="turn_prompt", audience=Audience.PRIVATE, channel_id=view.game_id,
        recipient_id=view.audience_id, text=text, actions=actions,
        game_version=view.game_version, game_id=view.game_id, variant=variant,
    )


REVOLUTION_ACTIONS = ("declare_revolution", "decline_revolution")
"""The two controls a revolution prompt offers, in that order.

Both halves are present because GD-023's optionality is part of the rule — "any
player dealt both Jesters MAY, but is not required to, call a revolution" — so a
prompt offering only "declare" would turn a permissive rule into a mandatory
one. Each token is a bare verb (no value), so it splits to (verb, "") through
`action_parts` and the adapters recover the verb alone, exactly as `pass` does.
Two controls is well inside MAX_PROMPT_ACTIONS."""


def render_revolution_prompt(view: GameView,
                             hand: dict[int, int]) -> ViewIntent:
    """Render the private prompt offering GD-023's revolution declaration.

    Postcondition: audience is PRIVATE and `recipient_id` is the holder. This
    is not a stylistic choice: which player was dealt both Jesters is hidden
    information, and a public prompt would publish it to the whole channel
    (req~q.security~1). It is addressed to the one seat that can answer, because
    there is only one: GD-023 requires both Jesters and GD-001's deck holds
    exactly two, so no second player can ever qualify for the same deal.
    Postcondition: carries both `REVOLUTION_ACTIONS`, and the text states the
    consequence of each — that declaring cancels this deal's exchange for
    everyone, and that declining is final for the deal (GD-025a: "no declaring
    after seeing tax cards"). A prompt that did not say the choice was
    irreversible would be asking for a decision on undisclosed terms.
    Postcondition: `hand` is accepted for signature symmetry with the other
    private renderers and to keep the prompt able to show the holder their own
    cards; it is not required to render the choice, and the Jesters are named
    in words rather than by rank so the prompt reads as a rule rather than as a
    card dump.
    """
    _ = hand
    text = ("You were dealt both Jesters, so you may call a revolution.\n"
            "Calling one cancels this deal's taxation for everyone — no cards "
            "pass between any Peon and any Dalmuti. You are not required to.\n"
            "Whichever you choose is final for this deal.")
    return ViewIntent(
        kind="revolution_prompt", audience=Audience.PRIVATE,
        channel_id=view.game_id, recipient_id=view.audience_id, text=text,
        actions=REVOLUTION_ACTIONS, game_version=view.game_version,
        game_id=view.game_id,
    )


def render_taxation_ack(sent: "tuple | list", refused: str | None,
                        variant: Variant | None = None) -> str:
    """The acting player's acknowledgement for an accepted `tax`.

    "Done: tax." named neither which card went nor whether both did, on a
    surface where the seat has just been asked for two and may have named two.
    Cards go through `hand_inline`, the shape every other surface uses.

    Postcondition: a refused second pick is reported alongside the first, which
    landed. Dropping it would leave a player believing they sent two cards and
    then being re-prompted for one with no explanation.
    Postcondition: never matches a hand render or the taxation EXCHANGE notice
    the live harness parses (`scripts/mm_demo_game.py`) — this ack rides into
    the same DM, and matching either would feed the conservation or pairing
    check a message that is neither.
    """
    line = f"You sent {hand_inline(_rank_counts(sent), variant)} down." if sent \
        else "Nothing was sent down."
    if refused:
        line += f" The rest was refused: {refused}."
    return line


def _rank_counts(sent: "tuple | list") -> dict[int, int]:
    """The picks as a rank -> count map, preserving multiplicity.

    The two picks may name the SAME rank (`tax 5 5` from a hand holding two
    5s), so a dict-of-ones would collapse the pair into a single card and the
    ack would understate what was sent (external review v63, glm F-V63-01).
    """
    counts: dict[int, int] = {}
    for rank in sent:
        counts[int(rank)] = counts.get(int(rank), 0) + 1
    return counts


def render_taxation_prompt(view: GameView, hand: dict[int, int],
                           owed: int, variant: Variant,
                           game_token: str | None = None) -> ViewIntent:
    """Render the private prompt asking a high seat which card to send down.

    Postcondition: audience is PRIVATE and `recipient_id` is the seat. The
    buttons enumerate the seat's OWN cards, which is hidden information, so a
    public prompt would publish a hand to the channel (req~q.security~1) -- the
    same reason the revolution prompt is private.
    Postcondition: one action per distinct RANK the seat holds, never per legal
    combination. The Greater Dalmuti owes 2 from a 13-card hand, so enumerating
    pairs is a combinatorial explosion where enumerating ranks is at most
    twelve; the prompt is re-issued after each pick until the owed count is met,
    which is the rank-then-repeat interaction the turn prompt's picker already
    uses.
    Postcondition: the text states that the choice is FREE -- GD-018 / PR-015
    let the high roles send any cards, unlike the low role whose best cards
    are taken -- so a player is not left guessing whether the pick is
    constrained; the cited clause and the named low role are the VARIANT'S
    own, never another game's rulebook.
    Postcondition: actions are capped at MAX_PROMPT_ACTIONS, the same bound
    every other prompt honours, so a hand with many distinct ranks degrades
    rather than emitting an unbounded row of buttons.
    """
    # WEAKEST ranks first, where "weakest" is the variant's, never this
    # file's. A seat sending cards down almost always sends its worst;
    # offering its strongest under the easiest click would be a trap rather
    # than a default. Great Dalmuti's low_is_strong makes the high numbers
    # weakest (GD-028); President inverts that (PR-023) -- read from
    # `rank_direction`, never a hardcoded sort, the same rule
    # `taxation._select_cards` follows for the exchange itself.
    weakest_first_descending = rank_direction(variant).low_is_strong
    ranks = [rank for rank
             in sorted(hand, reverse=weakest_first_descending)
             if hand[rank] > 0]
    actions = tuple(f"tax {rank}" for rank in ranks[:MAX_PROMPT_ACTIONS])
    remaining = ("one more card" if owed == 1 else f"{owed} more cards")
    freely = ("Any cards you like — the Peon must give their best, you may "
              "give anything (GD-018)."
              if variant is Variant.GREAT_DALMUTI else
              "Any cards you like — the Scum must give their best, you may "
              "give anything (PR-015).")
    lines = [
        f"{EMOJI_TAXATION} Taxation: choose {remaining} to send down.",
        freely,
        f"Your hand: {hand_inline(hand, variant) or '(empty)'}",
    ]
    token = game_token or view.game_id
    if len(ranks) > MAX_PROMPT_ACTIONS:
        # The overflow note IS the hint here, so the standing one stands down —
        # one hint per prompt, most specific wins, exactly as the turn prompt's
        # own two behave.
        lines.append(f"Showing your {MAX_PROMPT_ACTIONS} weakest ranks; type "
                     f"`/dalmuti tax <rank> [rank] {token}` here in this DM to "
                     f"send any other card you hold.")
    else:
        lines.append(f"{EMOJI_TYPED} Or type: "
                     f"`/dalmuti tax <rank> [rank] {token}` — works here in "
                     f"this DM.")
    return ViewIntent(
        kind="taxation_prompt", audience=Audience.PRIVATE,
        channel_id=view.game_id, recipient_id=view.audience_id,
        text="\n".join(lines), actions=actions,
        game_version=view.game_version, game_id=view.game_id, variant=variant,
    )


def _play_token(play: PlayProposal) -> str:
    """The machine token for a single legal play: "play {rank}:{count}" plus an
    optional ":{wilds}" tail. Split back by the adapters into action_id/value."""
    token = f"play {play.rank}:{play.count}"
    if play.wilds:
        token += f":{play.wilds}"
    return token


def _pile_line(pile: dict[str, object] | None,
               seats: "list | tuple | None" = None,
               variant: Variant | None = None,
               trick_number: int | None = None) -> str:
    """One line naming the pile to beat, or that the seat may lead an open pile.

    The private sibling of `_board_pile_line`: with the CARDS inserted ahead
    of the label in the same inline shape as the hand below — so a player
    compares like with like instead of translating "1×rank 4" into the `4`
    they are looking for in their own cards. A live pile reads as the CURRENT
    TRICK with its number — the recap ends on that same set under the same
    label, so the two lines say one thing once. A None number (the play log
    could not be read for the count) falls back to the unnumbered wording.

    The open-pile wording is the one line the two surfaces deliberately do not
    share. This one is private and addressed to the seat holding the lead, so
    it says what THEY may do; the board tells a channel what the next play may
    be.
    """
    if not pile or pile.get("is_open", True):
        return f"{EMOJI_PILE_OPEN} Pile: open — you may lead any legal set."
    try:
        cards = hand_inline({int(pile["rank"]): int(pile["count"])}, variant)
    except (KeyError, TypeError, ValueError):
        return f"{EMOJI_PILE_LIVE} Pile to beat: an unreadable set"
    played_by_seat = pile.get("played_by_seat")
    seat_names = [str(player) for player in (seats or ())]
    who = (seat_names[played_by_seat]
           if isinstance(played_by_seat, int)
           and 0 <= played_by_seat < len(seat_names) else None)
    label = (f"Current Trick ({trick_number}) to beat"
             if trick_number is not None else "Pile to beat")
    tail = f" — played by {who}" if who else ""
    return f"{EMOJI_PILE_LIVE} {label}: {cards}{tail}"






def _prompt_header(table: dict[str, object] | None) -> str:
    """The prompt's first line: whose turn it is, and where the game is up to.

    "Your turn" leads every shape this prompt takes, and that is load-bearing
    beyond its words: the live harness classifies a DM as a turn prompt by this
    phrase (`scripts/mm_demo_game.py`), so a shape that lost it would drop out
    of the hand-conservation check silently — the check would see fewer prompts
    and still pass.

    The round counter degrades rather than inventing anything: no projection,
    or a game persisted before the fields existed, yields the heading alone
    instead of "round None of None" — the same rule the board follows for
    absent roles.
    """
    round_number = (table or {}).get("round_number")
    round_limit = (table or {}).get("round_limit")
    if round_number is None:
        return f"{EMOJI_TURN} Your turn"
    if round_limit is None:
        return f"{EMOJI_TURN} Your turn — round {round_number}"
    return f"{EMOJI_TURN} Your turn — round {round_number} of {round_limit}"


def _face(variant: Variant | None, rank: object) -> str:
    """A rank token as the card is written, for a label built from wire text.

    `action_label` reads its rank out of a machine token, so it holds a STRING
    that may not be a number at all. Anything unparseable falls through
    unchanged: a label is not the place to raise.
    """
    try:
        return rank_label(variant, int(str(rank))) if variant else str(rank)
    except ValueError:
        return str(rank)


def action_parts(token: str) -> tuple[str, str]:
    """Split a play-action token into its (verb, value) machine parts.

    The verb is the text before the first space; the value is everything after
    (empty for a bare verb like "pass"). This is the wire contract the platform
    adapters split on to fill a button's action_id/value, and the inbound
    parsers read those back — so a rendered play round-trips to (verb, rank,
    count) (req~q.compatibility~1)."""
    verb, _, value = token.partition(" ")
    return verb, value


def action_label(token: str, variant: Variant | None = None) -> str:
    """A human-readable label for a play-action token (req~ux.accessibility~1).

    Every interactive element carries a label, so the meaning is never lost to
    a machine token alone. "play 5:2:1" -> "Play 2×rank 5 +1 wild"; "pick 5" ->
    "Pick rank 5"; "pass" -> "Pass".

    The two revolution tokens are named explicitly because the fallback below
    (`verb.capitalize()`) would render them "Declare_revolution" — a machine
    token with a capital letter, not a label a player can read, which is the
    accessibility failure this function exists to prevent."""
    verb, value = action_parts(token)
    if verb == "declare_revolution":
        return "Call a revolution"
    if verb == "decline_revolution":
        return "Decline — play the exchange as dealt"
    if verb == "play" and value:
        parts = value.split(":")
        rank = parts[0]
        count = parts[1] if len(parts) > 1 else "1"
        label = f"Play {count}×rank {_face(variant, rank)}"
        if len(parts) > 2 and parts[2] and parts[2] != "0":
            label += f" +{parts[2]} wild"
        return label
    if verb == "pick" and value:
        return f"Pick rank {_face(variant, value)}"
    if verb == "tax" and value:
        # Named per rank, not the bare "Tax" the fallback below produced: the
        # picker renders up to five of these side by side, and five identical
        # labels carry the meaning only by their order — the machine-token
        # failure this function exists to prevent.
        return f"Send rank {_face(variant, value)} down"
    return verb.capitalize()


def render_announcement(view: GameView, public_state: dict[str, object],
                        event_text: str) -> ViewIntent:
    """Render a public announcement of something that already happened.

    Postcondition: audience is PUBLIC and the payload is built from
    `public_state` only; announcements are never actionable.
    """
    return ViewIntent(
        kind="announcement", audience=Audience.PUBLIC, channel_id=view.game_id,
        recipient_id=None, text=event_text, actions=(),
        game_version=view.game_version,
    )


def render_standings_block(standings: "tuple | list") -> str:
    """The final standings as an aligned, fenced code block.

    Postcondition: returns "" when there is nothing to rank, so a caller can
    concatenate unconditionally and a game with no accumulated standings simply
    announces its winner with no empty table under it.
    Postcondition: ordered exactly as `commands._overall_winner` picks the
    winner — points descending, then player_id ascending — so the name in the
    headline is always the first row. Two orderings that could disagree is how
    a scoreboard ends up contradicting its own banner.

    A FENCED CODE BLOCK, deliberately, not a markdown table. Mattermost renders
    `| a | b |` tables; Slack does not render tables at all, so the same text
    would arrive there as a wall of literal pipes. A fenced block is the one
    formatting both platforms honour, and it is also what makes the columns
    line up — proportional text would not align whatever separator was used.
    Column widths are computed from the content, so a long display name widens
    the column instead of ragging the table.
    """
    rows = []
    for entry in standings or ():
        if not isinstance(entry, dict):
            continue
        try:
            rows.append((str(entry["player_id"]), int(entry["points"]),
                         int(entry.get("rounds_played", 0))))
        except (KeyError, TypeError, ValueError):
            continue
    if not rows:
        return ""
    rows.sort(key=lambda r: (-r[1], r[0]))
    # The player column goes LAST and is not padded. Every id in it is
    # rewritten downstream — the Mattermost adapter's `_with_mentions` turns a
    # 26-character user id into a much shorter `@username` AFTER this text is
    # built — so any width computed here is wrong by the time a player reads
    # it, and every column to the right of it visibly shifts. Observed in a
    # real game. Fixed-width columns first, variable-width column last, and
    # substitution cannot misalign anything.
    header = f"{'#':<2} {'Pts':>4} {'Rounds':>7}  Player"
    lines = [f"{EMOJI_STANDINGS} Final standings", "```", header,
             "-" * len(header)]
    for position, (player, points, rounds_played) in enumerate(rows, start=1):
        lines.append(f"{position:<2} {points:>4} {rounds_played:>7}  {player}")
    lines.append("```")
    return "\n".join(lines)


def is_stale(intent: ViewIntent, stored_version: int) -> bool:
    """Whether an intent was rendered from a version older than stored.

    Postcondition: True makes the adapter discard the intent rather than
    overwrite a newer board (req~ux.presentation~1's stale-board obstacle).
    """
    return intent.game_version < stored_version


def named_for_game(intent: ViewIntent, game_token: str) -> ViewIntent:
    """`intent` with its game named on a line above the text it already had.

    A private surface is where a player acts, and a player in two games reads
    both games' messages in one place from one sender — so a prompt that named
    no game left them pressing a button without knowing which table it belonged
    to. The board has always carried its code in its headline; this is the same
    fact on the surfaces that have no channel around them to say it.

    A line of its OWN rather than the trailing code suffix the board headline
    carries: the private surfaces lead with a hand (``Your hand: `5 5` ``) or
    with a note the emitter wrote, so a suffix would put a second code span
    beside a rendering of the player's cards, where it reads as more cards.
    Leading is also what survives `compact_if_oversized`, which truncates from
    the tail.

    `game_token` is the game's code where it has one and its hex id where it
    does not — the caller resolves that, exactly as it does for the hints. The
    token is an IDENTIFIER and not a capability (req~dom.dalmuti4.game-codes~1),
    which is what makes naming it on every private message safe.

    Postcondition: only the text changes. Audience, recipient, actions and
    version are the intent's own, so this cannot turn a private view public or
    make an inert notice pressable.
    """
    # Bound to a typed local rather than returned inline: `dataclasses.replace`
    # is declared as returning a bare dataclass instance, so returning its
    # result directly leaves this function's own return type unchecked.
    named: ViewIntent = replace(
        intent, text=f"{EMOJI_GAME} Game `{game_token}`\n{intent.text}")
    return named


def compact_if_oversized(intent: ViewIntent) -> ViewIntent:
    """Degrade an oversized intent to its compact rendering.

    Postcondition: the returned intent fits MAX_MESSAGE_CHARS. When the text
    exceeds the budget it is truncated to size with a trailing ellipsis — this
    function receives only the rendered text, not the game state, so a
    structural (never-cut-mid-item) compact re-render is not possible here.
    """
    if len(intent.text) <= MAX_MESSAGE_CHARS:
        return intent
    head = intent.text[: MAX_MESSAGE_CHARS - 1]
    return ViewIntent(
        kind=intent.kind, audience=intent.audience, channel_id=intent.channel_id,
        recipient_id=intent.recipient_id, text=head + "…", actions=intent.actions,
        game_version=intent.game_version, game_id=intent.game_id,
        variant=intent.variant,
    )


def escape_for_platform(text: str, platform: str) -> str:
    """Escape user-controlled text for a platform's markup.

    Postcondition: broadcast mentions are never produced from user input, so a
    display name cannot page a channel. Covers Slack's `@channel`/`@here`/
    `@everyone` and `<!...>` command forms and Mattermost's `@channel`/`@all`/
    `@here` — the union is applied on both platforms, since a neutralized
    token that a platform never treated as special renders identically.

    The separator is written as the escape `\u200b` (zero-width space) rather
    than typed literally. It is invisible either way in the rendered output —
    which is the point, a reader sees "@channel" — but a literal one is also
    invisible IN THE SOURCE, where it is the only thing standing between a
    display name and paging everyone in the channel. Security-bearing
    characters should be legible to the next person editing this function.
    """
    zwsp = "\u200b"
    neutralized = (text
                   .replace("@channel", f"@{zwsp}channel")
                   .replace("@here", f"@{zwsp}here")
                   .replace("@everyone", f"@{zwsp}everyone")
                   .replace("@all", f"@{zwsp}all")
                   .replace("<!here>", "")
                   .replace("<!channel>", "")
                   .replace("<!everyone>", ""))
    return neutralized


def as_plain_text(intent: ViewIntent) -> str:
    """The intent's full meaning as unstyled text.

    Postcondition: no meaning is carried by colour or emoji alone, and every
    interactive element has a label — this function's output is the
    accessibility contract (req~ux.accessibility~1).
    """
    if intent.actions:
        return intent.text + "\n" + "\n".join(
            f"- {action_label(a, intent.variant)}" for a in intent.actions)
    return intent.text


_PUBLIC_CARD_FIELDS = ("rank", "count")
"""The `pile` fields that carry a CARD IDENTITY the whole channel may already
see — an ALLOWLIST, and the only one this module has.

The public projection publishes exactly one card: the pile to beat
(`engine/game.py::public_projection`), and `_board_pile_line` is the only PUBLIC
renderer that prints one, as "{count}×rank {rank}". Every other numeral a public
render emits is public by POSITION rather than by value — the seat/hierarchy
ordinal, the per-seat card count, the round number — and is excluded in
`_PUBLIC_QUANTITY` instead, because legitimizing those numerals BY VALUE would
excuse a genuine leak of the same rank anywhere else in the same text.
`hands` needs no exclusion by name any more: nothing outside this list is read
at all."""


def _public_card_tokens(full_state: dict[str, object]) -> set[str]:
    """The card numerals a public render may legitimately name.

    Reads `_PUBLIC_CARD_FIELDS` off the pile and nothing else. This replaced a
    walk of the WHOLE state (every key but `hands`/`roles`, every scalar
    stringified), which could not tell a card identity from a seat index and so
    legitimized both: `engine/trick.py`'s round bookkeeping removes a seat from
    `seats_holding_cards` and appends it to `finish_order` in the same step, so
    those two fields partition `0..n-1` on every engine-reachable state, the
    numerals `0..n-1` were therefore always "public", and a leak of card ranks
    `1..n-1` could not be seen at any seat count
    (docs/findings/2026-07-27-leak-gate-seat-index-masking.md). A seat index is
    not a card and no longer excuses one; neither do `round_limit`,
    `consecutive_passes`, `host_seat`, or any other quantity that merely happens
    to equal a rank.

    Postcondition: empty while the pile is open. The condition mirrors
    `_board_pile_line`'s own — an open pile renders no card at all, so nothing
    needs legitimizing, and a rank left stale in an open pile dict must not
    excuse a leak of that rank.

    Residual, deliberate: while a pile stands, a hidden rank that happens to
    equal that pile's rank or its COUNT is excused. Both numbers are printed on
    the public board in card vocabulary ("4×rank 10"), and `_CARD_CONTEXT`
    makes both candidates by design, so neither can be excused positionally —
    the alternative to allowlisting them is the live board reporting a leak
    every time a set is played. It is two numerals for the life of one pile,
    not the whole band 0..n-1 for the life of the game.
    """
    pile = dict(full_state.get("pile") or {})
    if pile.get("is_open", True):
        return set()
    legit = {str(pile[field]) for field in _PUBLIC_CARD_FIELDS if field in pile}
    # And the pile's rank as it is WRITTEN. A public board names the standing
    # pile in the variant's own card vocabulary ("3×rank Q"), so without the
    # label here the board reports a leak of every hidden Queen every time a
    # Queen is on the table.
    variant = variant_of(full_state)
    if variant is not None and isinstance(pile.get("rank"), int):
        legit.add(rank_label(variant, int(pile["rank"])))
    return legit


_FACE_IN_CARD_CONTEXT = re.compile(r"\brank\s+([JQKA])\b", re.IGNORECASE)
"""A card NAMED by a letter face, in the one shape public text writes one.

President's ranks 11-14 render as J/Q/K/A (`engine.deck.rank_label`), and the
numeral machinery below cannot see a letter — so a leak of "rank Q" was
invisible to the gate while "rank 12" was caught. This is the deliberate
counterpart, and it is CONTEXT-bound rather than a bare letter scan: "A" is a
card and also an English word, so a loose-letter rule would report a leak on
every announcement beginning "A player…" — and a gate that cries wolf on
production output gets its fixture trimmed until it goes quiet, which is how a
real leak ships."""

_CARD_SPAN = re.compile(r"`([^`]+)`")
"""A monospace card span, the shape `hand_inline` writes every hand and pile in.

Face letters inside one are cards by position: nothing else is ever rendered
there. This is what catches a dumped hand (`` `J J · K` ``), which is the shape
a real leak takes."""

_NUMERAL = re.compile(r"(?<![A-Za-z0-9_-])\d+(?![A-Za-z0-9_-])")
"""A whole-token numeral. The lookarounds use the same character class the
token scanner used, so a numeral inside a longer token — a player id like
`p11`, a variant slug, a Slack `U0123` — is not a numeral at all, exactly as
before."""

_CARD_CONTEXT = re.compile(
    r"\brank\s+(\d+)(?![A-Za-z0-9_-])"                       # "rank 11"
    r"|(?<![A-Za-z0-9_-])(\d+)\s*[×x]\s*rank\b"              # the count of "2×rank 7"
    r"|\b(?:play|pick)\s+(\d+)(?![A-Za-z0-9_-])",            # "play 5:2", "pick 5"
    re.IGNORECASE)
"""Numerals that name a CARD, in the only shapes this package writes one:
`_board_pile_line` / `_pile_line` / `render_hand` / `action_label` all render a
card as "{count}×rank {rank}" or "rank {rank}", and `_play_token` writes the
machine form "play {rank}:{count}". A numeral matched here is always a
candidate, even where it also looks like one of the public quantities below —
a sentence ending "…holding rank 11." must never be excused as a list ordinal."""

_PUBLIC_QUANTITY = re.compile(
    r"(?:^|[\n,—]\s*)(\d+)\.(?=\s|$)"                        # list ordinal "1. p0"
    r"|(?<![A-Za-z0-9_-])(\d+)\s+cards?\b"                   # seat count "20 cards"
    r"|(?<![A-Za-z0-9_-])(\d+)\s+pts?\b"                     # seat score "12 pts" / "1 pt"
    r"|\bround\s+(\d+)(?![A-Za-z0-9_-])",                    # headline "round 2"
    re.IGNORECASE)
"""Numerals that are public BY POSITION rather than by value, so they must not
be read as card identities. Four positions exist, all introduced by the board
and the round-end announcement: the seat/hierarchy ORDINAL (`render_board`'s
"{index + 1}. {player}" and `http_api._round_summary`'s "{position + 1}.
{player}"), which enumerates 1..n and so collides with a card rank at every
seat count; the per-seat card COUNT ("20 cards"), which is public by the
rules — how many cards a seat holds is on the table, only WHICH cards are not;
the per-seat cumulative SCORE ("(12 pts)"), which is derived from publicly-
announced finish orders; and the ROUND NUMBER (`_board_headline`'s "— round 2"),
the one state-derived numeral the board prints bare.
None of the four may be legitimized by VALUE instead. The ordinal, count, and
score are not drawn from any secret state field at all, and the round number,
though it is one, ranges over exactly the low integers a card rank does —
adding "2" to the legitimate set at round two would excuse a genuine leak of
rank 2 anywhere in the same text, which is the class of masking
`_public_card_tokens` exists to have removed. Excluding them HERE keeps the
excusal per-occurrence and shape-specific."""


def _card_identity_candidates(haystack: str) -> set[str]:
    """The numerals in public text that could be naming a card.

    Every whole-token numeral is a candidate — a raw hand dump (`{'5': 1}`) or a
    free-form "seat 0 cards: 5, 9" names cards with no card vocabulary around
    them at all, and that is the leak this gate exists to catch — EXCEPT one
    occupying a `_PUBLIC_QUANTITY` position, and even then only when that same
    occurrence is not also a `_CARD_CONTEXT` match. The exclusion is per
    OCCURRENCE, not per token: "1. p0 — …" and "…holds rank 1" in one text
    leaves 1 a candidate, because only the first occurrence is an ordinal."""
    candidates: set[str] = set()
    card_spans: set[tuple[int, int]] = set()
    for match in _CARD_CONTEXT.finditer(haystack):
        for group in range(1, _CARD_CONTEXT.groups + 1):
            if match.group(group) is not None:
                card_spans.add(match.span(group))
                candidates.add(match.group(group))
    public_spans = {
        match.span(group)
        for match in _PUBLIC_QUANTITY.finditer(haystack)
        for group in range(1, _PUBLIC_QUANTITY.groups + 1)
        if match.group(group) is not None
    }
    for match in _NUMERAL.finditer(haystack):
        if match.span() in public_spans and match.span() not in card_spans:
            continue
        candidates.add(match.group())
    # Letter faces, which no numeral rule can see. Both shapes public text
    # writes them in: named after "rank", and inside a monospace card span.
    for match in _FACE_IN_CARD_CONTEXT.finditer(haystack):
        candidates.add(match.group(1).upper())
    for span in _CARD_SPAN.findall(haystack):
        for token in span.replace("·", " ").split():
            if len(token) == 1 and token.upper() in "JQKA":
                candidates.add(token.upper())
    return candidates


def contains_hidden_cards(intent: ViewIntent,
                          full_state: dict[str, object]) -> bool:
    """Whether a public intent leaks any card identity from `full_state`.

    Postcondition: this is the assertion the leak gate runs over every public
    intent; True is always a defect (req~q.security~1).

    A hidden rank counts as leaked when the text names it somewhere a card
    identity could be named (`_card_identity_candidates`) and the projection
    does not already publish that CARD (`_public_card_tokens` — the pile to
    beat, and nothing else). The positional exclusion is what keeps the
    assertion usable on the real board: the board enumerates seats 1..n and the
    announcement enumerates hierarchy positions 1..n, so without it EVERY render
    at n=4, 6, 7, 8 reports a leak that is not one, and a gate that cries wolf
    on production output gets its fixture trimmed until it goes quiet — which is
    how a real leak ships.
    """
    if intent.audience is not Audience.PUBLIC:
        return False
    hands = full_state.get("hands", {})
    haystack = intent.text + " " + " ".join(intent.actions)
    tokens = _card_identity_candidates(haystack)
    legit = _public_card_tokens(full_state)
    variant = variant_of(full_state)
    for _seat, hand in hands.items():
        for rank in hand:                      # inner keys are rank identities
            # BOTH names a hidden card can be published under: the internal
            # rank, and the face it is written as. President's ranks are an
            # encoding (3..15 for 3-10/J/Q/K/A/2), so comparing only the number
            # missed every leaked face card — and missed the deuce entirely,
            # since internal 15 is written "2".
            names = {str(rank)}
            try:
                if variant is not None:
                    names.add(rank_label(variant, int(rank)))
            except (TypeError, ValueError):
                pass
            if names & tokens and not (names & tokens) <= legit:
                return True
    return False


def redact(payload: dict[str, object]) -> dict[str, object]:
    """Strip hand, pile, and deck contents from a payload before diagnostics use it.

    Postcondition: the result is safe to log or attach to an exception
    (delegated to req~sec.errors-logging~1).
    """
    hidden = {"hands", "pile", "deck"}
    return {k: v for k, v in payload.items() if k not in hidden}


def surface_of(view: GameView) -> Surface:
    """The surface a view request names."""
    return view.surface


def audience_of(view: GameView) -> Audience:
    """The audience a view request implies.

    Postcondition: HAND, TURN_PROMPT, RECAP, and RULES always yield PRIVATE;
    there is no configuration under which they render publicly.
    Not on the delivery path: the privacy guarantee is
    enforced by req~q.security~1's renderers, each hardcoding
    `Audience.PRIVATE` for those surfaces rather than calling this function.
    It is the executable statement of the rule those renderers follow, and the
    gate asserts the two agree.
    """
    if view.surface in (Surface.HAND, Surface.TURN_PROMPT, Surface.RECAP,
                        Surface.RULES):
        return Audience.PRIVATE
    return Audience.PUBLIC
