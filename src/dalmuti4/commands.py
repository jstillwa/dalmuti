"""Command routing: validate, authorize, dispatch, persist.

# oft: impl -> req~dom.dalmuti4.command-router~1
# oft: impl -> req~dom.dalmuti4.game-codes~1
# oft: impl -> req~dom.dalmuti4.recovery~1
# oft: impl -> req~sec.input-validation~1
# oft: impl -> req~sec.access-control~1

Shape: parser-validator. This is also the transaction boundary: it loads the
aggregate, calls the pure engine, and commits — which is what lets the engine
stay free of storage imports.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING
from uuid import uuid4

from . import achievements, gamecode, pacing, presentation, telemetry
from .contracts import (
    AppConfig,
    AuditEvent,
    Deadline,
    GameCommand,
    GameRecord,
    GameView,
    PlayerStatsDelta,
    Surface,
    Variant,
)
from .engine import game as engine_game
from .engine import variants
from .store import (
    EventReceipt,
    GameCodeTaken,
    GameExists,
    Play,
    Repository,
    VersionConflict,
)

if TYPE_CHECKING:
    # Type-only: rejection_text's parameter type. Runtime code never
    # constructs a Rejection here — it only reads one back off the engine's
    # EngineResult — so importing the module at runtime is unnecessary.
    from .engine.validation import Rejection


def _now_iso() -> str:
    """Current UTC as an ISO-8601 `...Z` string — the wall clock route() stamps a
    turn's deadline against.

    Kept injectable: route() accepts an explicit `now` so the scheduler can stamp
    a deadline against the tick's clock and a deterministic-seed test can pin it,
    while the live HTTP path falls back to this real clock.
    """
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Role(str, Enum):
    """Authorization roles a handler may require.

    `SEATED_PLAYER` means any player holding a seat; `CURRENT_SEAT` means the
    seat the turn pointer names; `OWNING_PLAYER` gates private hand data.
    """

    ANY_CHANNEL_MEMBER = "any_channel_member"
    SEATED_PLAYER = "seated_player"
    CURRENT_SEAT = "current_seat"
    OWNING_PLAYER = "owning_player"
    HOST = "host"


@dataclass(frozen=True)
class HandlerSpec:
    """One dispatchable command and the role it requires.

    A handler with no declared role cannot exist: `required_role` has no
    default, so forgetting it is a construction error rather than an open door
    (req~sec.access-control~1's deny-by-default clause).
    """

    verb: str
    required_role: Role
    help_text: str


@dataclass(frozen=True)
class TaxationOutcome:
    """What one `tax` command actually moved, and what it could not.

    A typed `tax` may name two ranks, and the second can be refused after the
    first has landed — a state that is neither an acceptance nor a refusal, so
    neither `Dispatch.denial` nor silence describes it. Both halves travel
    together so the ack can report them together.
    """

    sent: tuple[int, ...]
    refused: str | None = None


@dataclass(frozen=True)
class Dispatch:
    """The outcome of routing one command."""

    command: GameCommand
    handler: HandlerSpec | None
    denial: str | None
    views: tuple[GameView, ...]
    audit: tuple[AuditEvent, ...]

    hand_after_play: dict[int, int] | None = None
    """What the acting seat holds after an accepted `play`, for its ack.

    Named for `engine.trick.TrickOutcome.hand_after_play`, which is where the
    value originates, and carrying that field's distinction between None and
    empty: None means THIS dispatch read no post-play hand, `{}` means the seat
    went out holding none. `http_api._confirmation` renders the two differently
    and must be able to tell them apart.

    None covers three cases, not one. Every verb but `play`; every refusal; and
    an accepted `play` REPLAYED from its receipt — that path answers from the
    receipt alone, applying nothing and loading no state, so the original play
    moved cards but this dispatch never saw the hand they left. The ack then
    names the set and claims no remainder, which is the truthful answer: the
    table has moved on since, and a remainder read now would not be the one
    that play produced.

    Taken from the state the ENGINE returned, before route's own round
    boundary re-deals — a play that ends the round commits the NEXT round's
    hands, so a committed-state read would report a hand the player has not
    seen yet as what this play left them. Defaulted, so no existing
    construction site changes."""

    game_code: str | None = None
    """The short code a `create` just minted, for its ack to hand the player.

    On `hand_after_play`'s precedent, and for the same reason: nothing
    downstream can re-derive it. A create returns before any record read, so
    the router is the only thing that ever holds the code, and the ack is the
    one moment a player can act on it — every other route into their hands is a
    turn prompt that has not been sent yet.

    None for every other verb, and for a create whose mint gave up; the ack
    then simply says nothing about a code."""

    taxation: TaxationOutcome | None = None
    """What an accepted `tax` moved, for its ack to name the cards.

    None for every other verb and for a wholly refused `tax`. Set even when a
    second pick was refused after the first landed: that commit is an
    acceptance whose ack owes the player both halves of the story."""

    record: GameRecord | None = None
    """The game as this dispatch LEAVES it, for an ack built from game state.

    The committed aggregate where a turn committed, the aggregate read where
    nothing was written (`status`, a query, a refusal). One field rather than
    two because every reader wants the same thing — the game as it now stands —
    and nothing downstream can re-derive it without a second read of a game
    that may have moved in between.

    Two acks depend on it. `status` summarizes the table and the caller's hand.
    Every ack that NAMES CARDS reads the variant from here, because what a rank
    is called is variant-specific: President numbers its ranks 3..15 as an
    encoding of 3-10/J/Q/K/A/2 (`engine.deck.rank_label`), so an ack without
    the record answers a player who clicked `J` with "you played `11`".

    Every return past route's `_load_target_game` carries whatever that load
    produced — refusals included, since a refusal reports on the game it read.
    The two replayed-acceptance branches (the entry receipt and the
    concurrent-duplicate loser) are the deliberate exceptions: they answer
    from the receipt alone with no record, because the pre-commit record
    would describe a table the winning commit has already moved past.

    None where this dispatch holds no game of its own: an unknown verb never
    reaches one, a receipt replay answers from the receipt alone, and `create`
    names none — the game its "this channel already has a game" refusal reads
    is a DIFFERENT game from the one it was asked to make. The ack then falls
    back to rendering the numbers, which is Great Dalmuti's own vocabulary."""

    achievement_views: tuple[GameView, ...] = ()
    """The badge notices this dispatch earned, ALSO carried in `views`.

    Named separately for one caller: the auto-pass cascade discards a forced
    dispatch's `views` on purpose (D-022, and see that loop), and an unlock a
    cascaded commit earned is the one thing in there nobody chose to suppress.
    The outer loop harvests this field, so the discard stays a rule about
    prompts and announcements rather than about everything.

    Defaulted on `hand_after_play`'s precedent: every other construction
    site, refusals and replays included, carries nothing here."""

    actor_committed_version: int | None = None
    """The version THIS command's own commit produced, before any cascade.

    Distinct from `record.version`, which is post-cascade: the auto-pass loop
    re-reads `committed` after every forced pass, so `record.version` can be
    several bumps past the actor's own commit. The typed-turn prompt rewrite
    keys on this field — the spent prompt was rendered at the version the
    command LOADED, which is exactly `actor_committed_version - 1` whatever
    the cascade did afterwards. Set on every route commit that bumps the
    version (play, pass, tax, revolution MUST); the typed-turn prompt
    retirement is its only reader, and it retires revolution MUST prompts
    through the same field."""

    replayed: bool = False
    """Whether this dispatch REPLAYED a previously decided event rather than
    committing one.

    Set on all three replay shapes — the entry-receipt replay, the
    concurrent-duplicate CAS loser, and `_refuse`'s accepted-receipt replay —
    and on nothing else. The typed-turn follow-ups read it to give one
    platform event exactly one round of side effects: a replay emits no
    second durable DM and no second spent-prompt rewrite. (The ack layer does
    NOT read it — a replayed ack gets its shape from the dispatch's other
    properties, `record=None` degrading one and the carried record naming
    cards on another.) Deliberately a separate flag rather than
    `record is None`, because `_refuse`'s replay CARRIES the record (an
    accepted `play`'s ack names its cards from it) while still being a
    replay."""

    transient: bool = False
    """Whether this dispatch answered a TRANSIENT fault rather than deciding
    the event.

    Set only on the caught datastore-fault denials (a failed turn commit, a
    failed create): nothing committed and no receipt was consumed, so the
    outcome DECIDED NOTHING — `plan` reads this to answer the ack as
    undecided, leaving the pressed prompt's still-live buttons in place for
    the retry the denial asks for. Every ordinary denial — a refusal the
    engine ruled — stays False: a refusal is a decided outcome and retires
    the controls."""



MAX_BODY_BYTES = 100_000
"""Inbound body cap (req~sec.input-validation~1). Bodies above this are refused
before parsing rather than after."""

DEFAULT_ROUND_LIMIT = 4
"""The finite round cap a `create` gets when the command carries no explicit
(or a malformed) `round_limit`. A game MUST terminate — the multi-round loop in
route() advances round after round until `round_number >= round_limit`, so an
unbounded (None) limit would let a game run forever. Four is a deliberately
small, fixed default (independent of the eventual seat count, which is unknown
when the creator opens the lobby alone): enough rounds to rotate roles and
accumulate standings, few enough to reach a winner promptly. An explicit larger
`round_limit` from the create args overrides it."""


_repository: Repository | None = None


def bind_repository(repository: Repository) -> None:
    """Bind the process-wide repository the router loads and commits through.

    Called once by the composition root (app.build_app). route() reads it;
    a test binds a real PostgresRepository against the test database.
    """
    global _repository
    _repository = repository


def _require_repository() -> Repository:
    if _repository is None:
        raise RuntimeError("commands.bind_repository was never called")
    return _repository


def _rng_for(config: AppConfig) -> random.Random:
    """The random source `start`'s deal must draw from.

    # oft: impl -> req~dom.dalmuti4.deal~1

    Postcondition: a seeded `random.Random` when `deterministic_seed` is set
    (test mode only, gated at config construction), else a `random.SystemRandom`
    — a cryptographic source, never the ambient `random` module — so a
    production shuffle is unpredictable while a test can pin the deal
    (delegated to req~dom.dalmuti4.deal~1's injected-source requirement).
    """
    if config.deterministic_seed is not None:
        # B311 is suppressed on the next line, not repo-wide, because this
        # branch is unreachable in production: it requires
        # `deterministic_seed`, which `app.load_config` refuses to populate
        # unless DALMUTI_TEST_MODE=1, precisely because a predictable shuffle
        # is a cheating vector. The production path is the SystemRandom below,
        # which already IS the cryptographic source B311 asks for.
        return random.Random(config.deterministic_seed)  # nosec B311
    return random.SystemRandom()


def _overall_winner(state: dict[str, object]) -> str | None:
    """The overall game winner named at game over.

    Postcondition: prefers the cumulative standings leader — the player with the
    most points, tie-broken by player_id ascending, exactly the order
    `roles.update_standings` sorts by (the engine folds each round's finish into
    `standings` at ROUND_DONE, so by game over it reflects every round played).
    Falls back to the final round's first finisher (`finish_order[0]` mapped to
    its seat's player) when no standings were accumulated, and None only when
    neither is available.
    """
    standings = state.get("standings") or ()
    if standings:
        best = min(
            standings,  # type: ignore[type-var]
            key=lambda s: (-int(s["points"]), str(s["player_id"])),
        )
        return str(best["player_id"])
    finish_order = state.get("finish_order") or ()
    seats = state.get("seats") or []
    if finish_order:
        first = int(finish_order[0])  # type: ignore[index]
        if 0 <= first < len(seats):  # type: ignore[arg-type]
            return str(seats[first])  # type: ignore[index]
    return None


def overall_winner(state: dict[str, object]) -> str | None:
    """Public alias of the game-over winner selector, reused by delivery."""
    return _overall_winner(state)


def rejection_text(rejection: "Rejection") -> str:
    """The player-facing refusal, naming the digest clause it violated.

    `Rejection`'s own docstring says the id exists "so a disputing player can
    be shown the exact rule"; before this the id reached neither the player nor
    the audit log, and the player saw only "that does not beat the current
    pile" (02_logic.md rows 20/26/30).
    """
    return f"{rejection.reason} ({rejection.clause_id})"


HANDLERS: tuple[HandlerSpec, ...] = (
    HandlerSpec("create", Role.ANY_CHANNEL_MEMBER, "Open a new game in this channel"),
    HandlerSpec("join", Role.ANY_CHANNEL_MEMBER, "Take a seat in the open lobby"),
    HandlerSpec("leave", Role.SEATED_PLAYER, "Give up your seat before the game starts"),
    HandlerSpec("start", Role.HOST, "Start the game once enough players have joined"),
    HandlerSpec("cancel", Role.HOST,
                "Cancel the game and free the channel"),
    # Absent-host succession (req~dom.dalmuti4.lobby~1's "absent host" obstacle).
    # SEATED_PLAYER because only a player at the table may inherit the controls;
    # engine/lobby.claim_host additionally refuses when a host is already seated,
    # so authorization and the state machine agree. pacing.notify_host_escalated's
    # announcement names this verb literally ("take over with `claim_host`"), so
    # renaming it here silently breaks the only instruction a player is ever
    # given for acting on an escalation — that announcement carries no button.
    HandlerSpec("claim_host", Role.SEATED_PLAYER,
                "Claim host controls of a game whose host has left"),
    # GD-023's optional declaration, and the other half of the same choice
    # (req~dom.dalmuti4.revolution~1). SEATED_PLAYER because only a player at
    # the table has any standing to cancel the table's exchange;
    # engine/game._apply_revolution_command additionally refuses unless this
    # deal's declaration window is OPEN and names that exact seat, so
    # authorization and the state machine agree. Both are TYPEABLE as well as
    # clickable — the prompt's buttons are a convenience, so a player whose
    # private prompt went astray can still answer — which is why neither is in
    # _INTERNAL_VERBS.
    HandlerSpec("declare_revolution", Role.SEATED_PLAYER,
                "Call a revolution (you were dealt both Jesters)"),
    HandlerSpec("decline_revolution", Role.SEATED_PLAYER,
                "Decline to call a revolution — final for this deal"),
    HandlerSpec("play", Role.CURRENT_SEAT, "Play a set on your turn"),
    HandlerSpec("pass", Role.CURRENT_SEAT, "Pass on your turn"),
    # System verb: the scheduler's stall handler applies an auto-pass for a
    # stalled current seat through this same routed path (so it passes the same
    # validation, authorization, receipt-idempotency, and deadline-writing a
    # human pass does — no privileged back door). CURRENT_SEAT because the
    # synthetic command's actor_id is the stalled seat's player, so it can only
    # ever auto-pass the seat that actually holds the turn. Kept out of the
    # user-facing suggestion list below (`_USER_VERBS`) since players type
    # `pass`, not this.
    HandlerSpec("auto_pass", Role.CURRENT_SEAT, "System auto-pass for a stalled seat"),
    # SEATED_PLAYER, not CURRENT_SEAT: while a taxation window is open NOBODY
    # holds the turn (current_seat is None), so a CURRENT_SEAT gate would
    # refuse the only verb that can close the window. The engine checks that
    # this particular seat owes a return, which is the real authorization.
    HandlerSpec("tax", Role.SEATED_PLAYER, "Send a card down as taxation"),
    # Dual-nature verb: `config` with no arguments SHOWS the table's settings
    # (a query, answered on the ack); `config <setting> <value>` CHANGES one
    # (a mutation, host + open lobby, enforced by req~dom.dalmuti4.lobby~1's
    # engine/lobby.update_settings)
    # — the `cancel` carve-out precedent: the finer rule lives in the state
    # machine, the role label stays broad). `config help` is answered before
    # any game is loaded, exactly like `help`, because it is most useful in
    # the channel where someone is ABOUT to create a game.
    HandlerSpec("config", Role.SEATED_PLAYER,
                "Show the table's settings; the host may change them "
                "before start"),
    HandlerSpec("hand", Role.OWNING_PLAYER, "Privately show your own hand"),
    HandlerSpec("rules", Role.ANY_CHANNEL_MEMBER, "Show the variant's rules digest"),
    HandlerSpec("help", Role.ANY_CHANNEL_MEMBER, "List every command and its arguments"),
    # Read-only query verb: the picker's first step. Players click it, never
    # type it, so it stays out of the unknown-verb suggestion list below.
    HandlerSpec("pick", Role.OWNING_PLAYER, "Choose a rank, then a count"),
    # SEATED_PLAYER on both counts: the summary names a seat's own hand, and
    # the re-issue delivers a playable prompt. Read-only — it is in
    # `_QUERY_VERBS`, so it can neither advance state nor consume an
    # idempotency key, which is the one property a RECOVERY command must have.
    HandlerSpec("status", Role.SEATED_PLAYER,
                "Show the table and re-send your prompt"),
    # ANY_CHANNEL_MEMBER because a player's badge record is theirs and not a
    # table's: there may be no table where they type it, and there is no record
    # to authorize against. Read-only — it is in `_QUERY_VERBS` — and dispatched
    # before any game is loaded, so it answers in a channel that has never held
    # a game and in a DM, which can hold none. That reach is the point: unlock
    # notices are best-effort by decision (D-030), and this is the only place a
    # player who missed one can still find the badge.
    HandlerSpec("achievements", Role.ANY_CHANNEL_MEMBER,
                "Privately show your badges and what is still locked"),
)

_HANDLERS_BY_VERB = {spec.verb: spec for spec in HANDLERS}

VERB_ARGUMENTS: dict[str, str] = {
    "create": "[great-dalmuti|president] [rounds] [manual-pass] [taxation-choice] [lesser-roles]",
    "play": "<rank> <count> [wilds] [game]",
    "tax": "<rank> [rank] [game]",
    "status": "[game] [all]",
    "config": "[help | rounds <n> | manual-pass on|off | taxation-choice on|off | lesser-roles on|off]",
    "rules": "[full]",
    "achievements": "[category]",
}
"""The arguments each verb takes, for `help_text`. Absent means "takes none".

Seven verbs take arguments at all, which is worth saying plainly: every
other verb is the bare word. `play` is the one people get wrong — the rank and
count are two SPACE-separated words (`play 3 2`), never the colon form
(`play 3:2`), because both adapters split slash text on whitespace and the
colon form is the value carried INSIDE a rendered button.

`[game]` on `play`, `tax` and `status` names the game to act on, for the case
the whole option exists to serve: every one of those is printed in, or typed
into, a private DM, and a DM holds no game for the router to resolve an
unqualified command against. One spelling across the three because it is one
argument, and `[game]` rather than `[game_id]` because the value is usually a
short CODE (`gamecode`) — naming it an id would misdescribe what a player
actually types. Omitted means the channel's live game, which is what a player
types at the table (`game_id_from_token`).

`create`'s `[rounds]` is listed because the argument EXISTS, which it did not
appear to: both adapters read only the variant token and silently dropped a
third, so a player who typed `create president 10` got the DEFAULT_ROUND_LIMIT
game with nothing said. An argument that is parsed by route() but undocumented
and unreachable from the wire is worse than one that does not exist. Omitted
means DEFAULT_ROUND_LIMIT (4, not unlimited — D-019).

`status`'s `[all]` is a flag, not a value: it asks for the answer to be
broadcast to the channel as one public post in the board's own words, where
the plain form answers the caller alone. Accepted in any position after the
verb, the same way `create`'s flags are.
"""

_ROLE_LABELS: dict[Role, str] = {
    Role.ANY_CHANNEL_MEMBER: "anyone",
    Role.SEATED_PLAYER: "seated players",
    Role.CURRENT_SEAT: "the current seat",
    Role.OWNING_PLAYER: "seated players",
    Role.HOST: "the host",
}
"""Who may use a verb, rendered from `HandlerSpec.required_role`.

The authority for this is the ENUM, never the description text. Two of the
descriptions used to restate the role in prose ("Start the game (host only)"),
which read as "(host only) (the host)" once the label was added and, worse,
gave the fact two sources that could drift apart. `cancel`'s carve-out — any
seated player may cancel once the host has left — is deliberately not squeezed
in here; it is documented in the README's command table, where there is room
to state it correctly."""


def help_text() -> str:
    """Every typeable verb, its arguments, who may use it, and what it does.

    DERIVED from `HANDLERS` rather than hand-written, so a verb added later
    cannot be silently undocumented — the same discipline this project's gates
    apply to clause lists. `_INTERNAL_VERBS` are excluded because no player
    types them: `pick` arrives only from a rendered button, and `auto_pass` is
    the scheduler acting for a stalled seat.
    """
    lines = ["**The Great Dalmuti** — every command is `/dalmuti <verb>`.", ""]
    for spec in HANDLERS:
        if spec.verb in _INTERNAL_VERBS:
            continue
        arguments = VERB_ARGUMENTS.get(spec.verb, "")
        usage = f"{spec.verb} {arguments}".strip()
        who = _ROLE_LABELS.get(spec.required_role, spec.required_role.value)
        lines.append(f"- `/dalmuti {usage}` — {spec.help_text} ({who})")
    lines += [
        "",
        "Most turns are taken by clicking the buttons on your private turn "
        "prompt rather than by typing. `play` is there for when you would "
        "rather type it, or when a rank has more sets than the prompt can "
        "show as buttons.",
        "",
        "In Great Dalmuti the two `13`s are the Jesters — wild. Add a `13` to "
        "any set to help reach the count; a `13` played alone is the weakest "
        "card in the deck.",
        "",
        config_help_text(),
    ]
    return "\n".join(lines)


def config_help_text() -> str:
    """The static explanation of the table's settings: what each option does,
    its default, and how to change it.

    ONE source for both `/dalmuti config help` (answered before any game is
    loaded, at the moment a would-be creator is choosing options) and
    `help_text`'s closing paragraph, so the two surfaces cannot disagree
    about what an option means. Options are fixed at `start` — every runtime
    read (round termination, auto-pass gating, taxation setup) runs off the
    dealt state — which is why `config`'s setter is lobby-scoped.
    """
    return (
        "**Game settings** — set at `create`, changeable by the host until "
        "the game starts:\n"
        "- `variant` — `great-dalmuti` (default) or `president`. Fixed at "
        "create: cancel and re-create to change it.\n"
        "- `rounds` — how many rounds the game runs. Default 4. Change with "
        "`/dalmuti config rounds <n>`.\n"
        "- `manual-pass` — `on`: every pass is a deliberate click; `off` "
        "(default): idle seats are auto-passed. Change with "
        "`/dalmuti config manual-pass on|off`.\n"
        "- `taxation-choice` — `on`: the high roles choose which cards to "
        "send for tax; `off` (default): the exchange is automatic. Change "
        "with `/dalmuti config taxation-choice on|off`.\n"
        "- `lesser-roles` — `on` or `off`: include Lesser Dalmuti / Lesser Peon "
        "(or Vice-President / Vice-Scum). Defaults to off for 5 or fewer players, "
        "on for 6 or more. Change with `/dalmuti config lesser-roles on|off`.\n"
        "`/dalmuti config` shows the table's current settings."
    )

_INTERNAL_VERBS = frozenset({"auto_pass", "pick"})
"""Verbs a player never TYPES, for two different reasons: `auto_pass` is driven
by the scheduler and has no human author at all, and `pick` is driven by a
player CLICKING a rendered button, never by typing. Both are excluded from the
supported-command suggestion an unknown verb receives, because suggesting a verb
whose only real form is a button would be advice a player cannot act on."""

_QUERY_VERBS = ("rules", "hand", "pick", "status", "achievements")


def _read_only_shape(command: GameCommand) -> bool:
    """Whether THIS command, as shaped, cannot mutate anything.

    `_QUERY_VERBS` is verb-level and `config` is deliberately absent from it —
    the verb's setter half consumes receipts like any mutation. But the
    no-argument SHOW shape is a query in every property that matters, and its
    denials (no game in the channel, actor holds no seat) must not consume an
    idempotency key a redelivered copy then replays as a refusal — the same
    outside-the-receipt-boundary rule the query verbs follow in both
    directions. `config help` never reaches a denial site: it is answered
    before the repository is required.
    """
    if command.verb in _QUERY_VERBS:
        return True
    return (command.verb == "config"
            and not command.args.get("text", "").split())
"""The read-only verbs. They sit entirely OUTSIDE the event-receipt boundary —
accepted and refused alike — because a query cannot advance state, so nothing a
redelivered one re-evaluates can mutate; consuming an idempotency key for a
read would only make the second look at a hand silently blank.

`achievements` is the one that never reaches the branches below: it is dispatched
before the record load, because a badge record belongs to a player and not to a
table. It is named here all the same — the set is the statement of which verbs
cannot move state, and a reader checking that property would find the verb
missing from it."""

_REFUSED_PREFIX = "refused:"
"""What a terminal refusal's receipt outcome starts with, so the replay branch
can tell a refusal from an accepted outcome and answer accordingly."""

_ACCEPTED_EVENT = "command.accepted"
"""The audit event every accepted command writes, whatever the verb.

One name for the whole accepted class, because that is what an operator
reading the audit log filters on: a per-verb event name would make "what did
this player actually do" a query over a list of names nobody keeps in step.
The verb rides in the event's payload instead."""

_REJECTED_EVENT = "command.rejected"
"""The audit event a command refused before dispatch writes. Every create
refusal site shares it with the same `"rejected"` outcome and a payload
naming the verb, so the four sites stay one vocabulary rather than four
near-identical literals (S1192)."""


def _event_already_accepted(repo: Repository, command: GameCommand) -> bool:
    """Whether THIS event id already carries an accepted (non-refusal) receipt.

    The entry receipt check runs once; a concurrent duplicate delivery of the
    same event can miss it, lose the create race to its sibling, and land in a
    refusal branch for an event the sibling committed successfully — the
    receipt was written atomically with the game it created. Re-reading here
    is what lets the loser replay the accepted outcome instead of answering
    the same event with both "created" and a refusal.
    """
    try:
        prior = repo.find_event_receipt(command.platform, command.event_id)
    except Exception:
        return False
    if prior is None:
        return False
    outcome = getattr(prior, "outcome", "") or ""
    return not (isinstance(outcome, str)
                and outcome.startswith(_REFUSED_PREFIX))


def _refuse(repo: Repository, command: GameCommand, handler: HandlerSpec | None,
            denial: str, audit: tuple[AuditEvent, ...], *,
            to_telemetry: bool = False, rejected_play: bool = False,
            views: tuple[GameView, ...] = (),
            record: GameRecord | None = None) -> Dispatch:
    """Write the audit, consume the platform event id for a TERMINAL refusal,
    and return its Dispatch.

    A refusal is an outcome, and the receipt is what makes an outcome stick:
    without one, a platform REDELIVERY of the same event id re-evaluates the
    old command against whatever the table looks like by then — a `start`
    refused for too few players could start the game when redelivered after
    the joins, carrying an intent its sender no longer holds
    (req~q.compatibility~1's redelivery clause). Replaying the refusal costs
    a legitimate human retry nothing: every fresh attempt arrives under a
    fresh event id — slash commands mint a new trigger id per submission, and
    a button's key carries the game version, which moves with any state
    change that could alter the answer.

    `views` lets a refusal carry outbound views of its own, WITHOUT a commit.
    One refusal needs that: a stale-refused taxation pick whose seat still owes
    (`_stale_taxation_reissue`). Deliberately not delivered on the
    accepted-replay path below — that event succeeded, so its sibling already
    emitted whatever was owed.

    NOT used for transient datastore failures (retrying is the point there)
    and never for `_QUERY_VERBS` (see that constant). The receipt write is
    best-effort: the refusal the player sees must not become an internal
    error because the receipt insert failed — without it, that one event
    merely keeps the re-evaluate-on-redelivery behaviour.

    Every terminal refusal first re-reads its own event's receipt: a
    concurrent DUPLICATE delivery can pass the entry check, lose every race
    to its sibling, and then meet this refusal against a table its own event
    already moved — as a stale-capability or no-game or authorization denial
    shaped by the sibling's commit. Refusing would answer one event with
    both an acceptance and a refusal and audit the failure of something that
    succeeded; the acceptance is replayed instead, exactly as the entry
    check would have done had it run after the sibling's commit. EVERY
    refusal side effect sits behind that re-read — the audit write, the
    `telemetry.audit` line, and the `plays_rejected` counter arrive via the
    flags below rather than firing at the call sites, so a replayed
    duplicate emits no refusal-shaped operator signal either.

    `record` is the aggregate the caller had already read, and every call site
    past `_load_target_game` passes it: `Dispatch.record` is where an ack that
    NAMES CARDS reads the variant from, and the replayed acceptance above is an
    accepted `play`'s ack — reached, unlike the receipt replay in route(), only
    after the game was loaded. Without it a president player who pressed `J`
    and lost the race was answered "You played `11`". It stays None for the
    callers that genuinely read no game: the unknown verb and `create`, which
    both refuse before any target game exists.
    """
    if _event_already_accepted(repo, command):
        # replayed=True even though the record is carried: the ack needs the
        # record (an accepted `play`'s ack names its cards), but the delivery
        # layer must not give this duplicate a second round of typed-turn
        # follow-ups — one platform event, one outcome DM, one rewrite.
        return Dispatch(command, handler, None, (), (), record=record,
                        replayed=True)
    for event in audit:
        repo.write_audit(event)
    if to_telemetry and audit:
        telemetry.audit(audit[0])
    if rejected_play:
        telemetry.increment("plays_rejected")
    outcome = audit[0].outcome if audit else "denied"
    try:
        repo.record_event_receipt(EventReceipt(
            command.platform, command.event_id, command.game_id,
            _REFUSED_PREFIX + outcome, ""))
    except Exception as exc:
        telemetry.log_event("receipt.refusal_write_failed", {
            "game_id": command.game_id, "event_id": command.event_id,
            "error": f"{type(exc).__name__}: {exc}"})
    return Dispatch(command, handler, denial, views, audit, record=record)


def resolve_handler(verb: str) -> HandlerSpec | None:
    """Find the single handler for `verb`.

    Postcondition: returns None for an unknown verb, which the caller answers
    with the supported command list and no state change.
    """
    return _HANDLERS_BY_VERB.get(verb)


def _authorize_host_verb(command: GameCommand, seats: list,
                        host_seat: object) -> str | None:
    """The HOST role's check, with `cancel`'s hostless carve-out.

    # oft: impl -> req~sec.access-control~1

    `cancel` follows the lobby rule "the host, or ANY seated player when
    there is no host" (engine `lobby.cancel`, and the lobby invariant "an
    absent host never strands a lobby"). This is deliberately NOT scoped to
    an open lobby: the host may cancel in ANY state, and when host_seat is
    None any seated player may cancel — INCLUDING a started/active game.
    That widened scope is the recovery path for an abandoned ACTIVE game:
    host-escalation unsets host_seat and clears the deadline on a stalled
    active game. `start` still needs a host, and `claim_host` (also
    routable) lets a seated player reclaim the controls and keep playing
    but does not end the game, so cancel remains the only way to free the
    channel. (start_game PRESERVES host_seat — an active game normally
    HAS a host; host_seat only becomes None via a leave or escalation. The
    real reason a non-host cancel used to be refused on an active game was
    the engine's non-open lobby rejection, now lifted for cancel too.)
    A non-host cancel while a host is present stays STRICTLY refused.
    """
    actor_is_host = (isinstance(host_seat, int) and 0 <= host_seat < len(seats)
                     and seats[host_seat] == command.actor_id)
    if command.verb != "cancel":
        # Every other HOST-gated verb (start) is strictly host-only.
        if not actor_is_host:
            return "denied: only the host may do that"
        return None
    if actor_is_host:
        return None
    if host_seat is None:
        if command.actor_id in seats:
            return None
        return "denied: only a seated player may cancel the game"
    return "denied: only the host may cancel the game"


def authorize(handler: HandlerSpec, command: GameCommand,
              record: GameRecord) -> str | None:
    """Check the actor against the handler's required role.

    Postcondition: returns a denial naming the required role, or None to allow.
    Postcondition: a handler whose `required_role` is absent is refused
    dispatch outright — deny-by-default, so a route added later without an
    authorization decision fails closed.
    """
    if not isinstance(handler.required_role, Role):
        return "denied: handler declares no recognized role"
    role = handler.required_role
    seats = record.state.get("seats", [])
    if role is Role.ANY_CHANNEL_MEMBER:
        return None
    if role in (Role.SEATED_PLAYER, Role.OWNING_PLAYER):
        if command.actor_id not in seats:
            return f"denied: {command.verb} requires a seated player"
        return None
    if role is Role.CURRENT_SEAT:
        current = record.state.get("current_seat")
        if current is None or not (0 <= current < len(seats)) or seats[current] != command.actor_id:
            return "denied: it is not your turn"
        return None
    if role is Role.HOST:
        return _authorize_host_verb(command, seats,
                                    record.state.get("host_seat"))
    return "denied: unhandled role"


def _seat_must_pass(variant: Variant, hand: dict[int, int],
                    pile: dict[str, object], seat: int) -> bool:
    """Whether this seat has NO legal play and so has nothing to decide.

    The digest permits passing at any time, "including when they hold a legal
    play" — so a pass is normally a real strategic choice and must stay
    manual. It stops being a choice only when the legal set is empty, which is
    the sole case auto-pass may act on.

    An OPEN pile is excluded: leading is a play, not a reply, and a seat
    holding any card can always lead. A `True` here on an open pile would mean
    the seat holds nothing, which the trick machinery has already handled.
    

    Precondition: `hand` is INT-keyed, as the annotation says. A str-keyed
    hand -- which is how state stores it -- does not raise: every proposal
    fails the deck-membership check, the enumeration comes back empty, and
    this returns True for a seat holding a full hand of legal plays. Silent,
    and in the unsafe direction, so the caller converts before calling.
    """
    from .engine.validation import Pile, enumerate_legal_plays

    if not hand or pile.get("is_open", True):
        return False
    return not enumerate_legal_plays(
        variant, hand,
        Pile(is_open=False, rank=int(pile.get("rank", 0)),
             count=int(pile.get("count", 0)),
             played_by_seat=int(pile.get("played_by_seat", -1))),
        seat)


def _play_log_action(verb: str, prior_state: dict[str, object]) -> str:
    """What the append-only play log records for one accepted action.

    Four values where there were two, both additions carrying a fact that is
    knowable HERE and nowhere downstream. A play onto an open pile LED a fresh
    trick rather than answering the standing one, and the committed state keeps
    only the pile the play left behind, so the pile it answered is gone by the
    time anything reads the row. A pass the scheduler made for a stalled seat
    is not a pass its player chose, and both verbs reach the trick machine as
    the same event.

    `presentation._recap_blocks` reads "lead" back: collapsed to "play" a recap
    spanning several tricks renders as one exchange in which a fresh lead looks
    like a beating play.

    "auto_pass" is recorded for the dispute record and for the skipped seat's
    own notice, NOT to be published. The recap names it only to the seat it was
    made for and renders every other seat's as an ordinary pass, because the
    cascade fires exactly when a seat holds no legal reply, so marking it
    reports that seat's cards.

    `plays.action` is unconstrained TEXT (migration 0001), so widening the
    vocabulary needs no migration; rows written before these values existed
    carry "play"/"pass" and render exactly as they always did.
    """
    if verb in ("pass", "auto_pass"):
        return verb
    return ("lead" if dict(prior_state.get("pile") or {}).get("is_open", True)
            else "play")


def _is_rank_token(token: str) -> bool:
    """Whether `token` could be a RANK rather than a game.

    A bare integer, or a single letter — the two shapes a rank is typed in
    (`engine.deck.rank_from_label`). The one discipline: a token that is a
    VALID game shape (a code or a 32-hex id — including an all-digit one) is
    never a rank; an overlong decimal like `123` IS rank-shaped — it is not a
    valid game, so it reaches the engine, whose named refusal (the deck does
    not deal it) is the honest answer instead of a misrouted game lookup.
    Neither shape can be a game code, which is two
    or three letters PLUS three digits, so this is what keeps `tax k` from
    reading `k` as the game to act on. Both adapters' typed `tax` parsers use
    this through their `commands` import, so a President face pick
    (`tax Q K <code>`) occupies a rank position instead of being dropped by a
    digit-only filter while the layer's variant-aware `rank_from_label`
    still refuses faces in Great Dalmuti.
    """
    if len(token) == 1 and token.isalpha():
        return True
    return token.isdigit() and not _is_game_shaped(token)


def game_id_from_token(token: str) -> str | None:
    """The game a trailing `play` token names, or None when it names none.

    `/dalmuti play <rank> <count> [wilds] [game_id]` accepts the trailing game
    token so the command works where the prompt advertising it lives — a
    private DM, which holds no game of its own for `route` to resolve against.

    Two forms are accepted and neither is a bare RANK, which is the whole
    disambiguation rule: a short CODE is a word plus three digits (`ace351`,
    `gamecode.CODE_PATTERN`) and a game ID is `uuid4().hex`, 32 lowercase hex
    characters, while a rank is a bare integer or a single letter face
    (`engine.deck.rank_label`: J/Q/K/A in President). Neither rank shape can be a
    code, so the position stays free for a second rank — which `tax` uses — and
    for the wild count, which the typed `play` grammar now supplies between the
    count and this token (a bare integer is never a game shape, so the split is
    positional and clean).

    Whether a token that clears this bar names a LIVE game is `route`'s
    decision rather than the parser's, so an unknown or malformed token is
    passed through and refused there in words — the same division `create`'s
    round count follows (D-019), and the reason a mistyped token gets
    `NO_LIVE_GAME_BY_ID` rather than silence.
    """
    token = token.strip()
    if not token or _is_rank_token(token):
        return None
    return token


_HEX_GAME_ID = re.compile(r"\A[0-9a-f]{32}\Z")


def _is_game_shaped(token: str) -> bool:
    """Whether `token` has one of the two shapes that NAME a game.

    The strict discriminator `tax`'s positional grammar applies to its second
    token: a short code (`gamecode.looks_like_code`) or a 32-lowercase-hex
    `uuid4().hex` id — and nothing else. `game_id_from_token` is deliberately
    MORE permissive: its pass-through is the fail-closed contract `play` and
    `status` refuse on, so it stays untouched while `tax` discriminates with
    THIS, keeping a garbage second token in the rank position it was typed in
    instead of letting the permissive helper read it as the game and drop the
    real trailing code.
    """
    stripped = token.strip()
    return bool(_HEX_GAME_ID.fullmatch(stripped)
                or gamecode.looks_like_code(stripped))


ALREADY_REFUSED = ("that action was already refused; nothing has been applied")
"""What a REDELIVERY of an already-refused event is answered with.

Not a fresh refusal: this event was decided once and its receipt consumed the
id, so nothing is re-evaluated and nothing changes. Named rather than inline
because the live harness has to recognize it — a replay is a tolerated
duplicate, not a control the server denied — and `scripts/mm_demo_game.py` is
stdlib-only, so it carries its own copy of the literal that a test holds
against this one."""

NO_LIVE_GAME_BY_ID = "no live game with that code or id"
"""What a command naming a game nobody can act on is refused with.

Deliberately not "no active game in this channel": the player named a GAME, so
answering about their channel explains nothing — and that answer, given in a
DM, is the defect the trailing game token exists to fix.

Names BOTH forms, because both are accepted: a player who typed a short code
correctly and was told their "id" was wrong would go looking for the wrong
thing."""


def mint_game_code(repo: Repository, rng: random.Random) -> str | None:
    """A short code no LIVE game currently holds, or None.

    Postcondition: None rather than an exception when no free code is found in
    `gamecode.MINT_ATTEMPTS` tries. A vanity code must never be able to fail a
    game's creation — the game is created without one and its hex id keeps
    working everywhere a code would have.

    The free-code check is a courtesy, not the guarantee: it cannot see a
    creation racing this one. The partial unique index `one_live_game_code`
    (migration 0006) is what actually enforces uniqueness, and route absorbs
    its `GameCodeTaken` by minting again.

    A repository that cannot answer yields an UNCHECKED code rather than
    blocking creation — best-effort on the same terms as every other read on
    this path, and safe for the same reason: the index still refuses a genuine
    duplicate.
    """
    for _ in range(gamecode.MINT_ATTEMPTS):
        candidate = gamecode.mint(rng)
        try:
            if repo.load_live_game(candidate) is None:
                return candidate
        except Exception:
            return candidate
    return None


def _create_with_code(repo: Repository, record: GameRecord,
                      installation_id: str, channel_id: str,
                      receipt: EventReceipt,
                      audits: tuple[AuditEvent, ...],
                      deadline: Deadline | None,
                      rng: random.Random) -> GameRecord:
    """Insert a new game, minting a fresh code past any that a racing creation
    took first.

    The pre-insert check in `mint_game_code` cannot see a concurrent creation,
    so `one_live_game_code` is where a race is actually decided. The loser gets
    `GameCodeTaken` and tries again with a new code; the LAST attempt inserts
    with no code at all, because a game must be created either way and the hex
    id is sufficient everywhere a code is.

    Every other failure — `GameExists`, a datastore fault — propagates
    untouched to the caller's own branches: a duplicate GAME is a refusal the
    player must see, where a duplicate CODE is a retry they must never hear
    about.

    Postcondition: returns the record actually INSERTED, whose `game_code` is
    the one the game now holds. A caller reading the code off the record it
    passed in would name the first candidate, which a race may have replaced —
    and the create ack prints that code to the player.
    """
    for _ in range(gamecode.MINT_ATTEMPTS):
        try:
            repo.create_game(record, installation_id, channel_id, receipt,
                             audits, deadline=deadline)
            return record
        except GameCodeTaken:
            record = replace(record, game_code=mint_game_code(repo, rng))
    # Every candidate lost a race. Insert with no code: the partial index
    # ignores NULL, so this attempt cannot collide with anything.
    record = replace(record, game_code=None)
    repo.create_game(record, installation_id, channel_id, receipt, audits,
                     deadline=deadline)
    return record


def _stale_taxation_reissue(command: GameCommand,
                            record: GameRecord) -> tuple[GameView, ...]:
    """The picker a stale-refused taxation pick must get back, or ().

    Two seats picking in one window race, and the loser is refused
    `stale_capability` — correctly; the version it claimed is gone. But its
    picker's buttons were stripped when it pressed (a spent prompt must not stay
    clickable), it STILL OWES, and the re-prompt cadence only fires for a seat
    whose remaining count changed — which a refusal does not change. So nobody
    re-prompted it, and the window blocked the whole table until the reminder,
    +24h. Observed live: four hours idle, twice in one game.

    Rendered from `record`, the CURRENT aggregate — the version that beat
    them — so the fresh buttons carry a live claim. Rendering from the version
    the press named would mint controls born as stale as the ones it just lost.

    Postcondition: () unless this is a `tax` from a SEATED actor that still owes
    in the open window. A seat whose obligation is already met would be handed a
    control that exists only to be refused — reachable, not hypothetical: a
    double-press has its first land (consuming the last owed card and moving the
    version) and its second arrive stale.
    Postcondition: () for every other verb. A stale press on a turn prompt
    usually means the TURN moved, so no prompt is owed to that seat, and
    re-delivering one would offer controls the router must refuse.
    Postcondition: emits no commit and no state change — the caller adds these
    to a refusal, which by definition changed nothing.
    """
    if command.verb != "tax":
        return ()
    seats = list(record.state.get("seats") or ())
    if command.actor_id not in seats:
        return ()
    seat = seats.index(command.actor_id)
    window = record.state.get(engine_game.TAXATION_WINDOW_KEY) or {}
    if int(window.get(str(seat), 0) or 0) <= 0:
        return ()
    return pacing.notify_taxation_owed(record, only_seat=seat)


def _with_internal_ranks(command: GameCommand,
                         variant: Variant) -> GameCommand:
    """Rewrite typed rank tokens into the variant's INTERNAL ranks.

    A surface prints the card's face — President's ranks 3..15 encode
    3-10/J/Q/K/A/2 — and a player types back what they read, so `play q 2` has
    to mean internal rank 12. The adapters cannot do this: they have not loaded
    the game and so do not know which deck this is. Here the record does.

    Postcondition: a token this variant does not name is left EXACTLY as it
    arrived, so it reaches the engine's own unknown-rank refusal (which names it
    back to the player) rather than being mapped into some other card. That is
    what makes a face token in Great Dalmuti a clean refusal instead of a
    silent substitution.
    Postcondition: internal numbers pass through unchanged, so every DM printed
    before the faces existed still works, and Great Dalmuti is untouched.
    """
    from .engine.deck import rank_from_label

    args = dict(command.args)
    changed = False
    for key in ("rank", "rank2"):
        token = args.get(key)
        if not token:
            continue
        internal = rank_from_label(variant, token)
        if internal is not None and str(internal) != token:
            args[key] = str(internal)
            changed = True
    return replace(command, args=args) if changed else command


def _apply_taxation_picks(
        state: dict[str, object],
        command: GameCommand) -> "tuple[engine_game.EngineResult, TaxationOutcome | None]":
    """Apply a `tax` naming one or two ranks, as SEQUENTIAL engine picks.

    The engine takes one card per call (`engine.game._apply_taxation_command`,
    heavily pinned) and that stays exactly as it is: the loop lives here, above
    it, so two named cards settle in ONE route commit rather than leaving the
    exchange half-chosen between two.

    Postcondition: stops at the first refusal, keeping every pick before it.
    Nothing applied means an ordinary refusal, returned as the engine's own so
    route audits and receipts it like any other. Something applied means an
    ACCEPTANCE whose `TaxationOutcome` carries both what moved and what did
    not — a commit landed, so calling it a denial would be false, and dropping
    the refusal would leave a player believing they sent two cards.
    """
    ranks = [command.args.get("rank")]
    if command.args.get("rank2"):
        ranks.append(command.args["rank2"])

    result = engine_game.apply_command(state, command)
    if result.rejection is not None or len(ranks) == 1:
        sent = () if result.rejection is not None else (int(ranks[0]),)
        return result, (TaxationOutcome(sent) if sent else None)

    try:
        second = engine_game.apply_command(
            result.state, replace(command, args={**command.args,
                                                 "rank": ranks[1]}))
    except ValueError:
        # A second token this variant cannot name (a face where faces are
        # not ranks, or any non-rank token) refuses THE SECOND PICK while the
        # first lands — the same sequential contract an engine rejection of
        # the second pick follows. Letting it raise would refuse the whole
        # command and discard a valid first pick the player already chose.
        return result, TaxationOutcome(
            (int(ranks[0]),),
            f"second card {ranks[1]!r} is not a rank this game deals")
    if second.rejection is not None:
        return result, TaxationOutcome((int(ranks[0]),),
                                       rejection_text(second.rejection))
    return second, TaxationOutcome((int(ranks[0]), int(ranks[1])))


def _awaited_from(state: dict[str, object], seat: int) -> bool:
    """Whether the table is waiting on THIS seat for an actionable answer.

    The three shapes a pending prompt takes: the seat holds the turn, it owes a
    taxation return, or it holds this deal's open revolution window. The last
    is included because it is the same defect class the whole verb exists for —
    a declaration prompt buried in scrollback blocks the entire table, and
    `http_api.render_view` already renders it from a TURN_PROMPT view.
    """
    if state.get("current_seat") == seat:
        return True
    window = (state.get(engine_game.TAXATION_WINDOW_KEY) or {})
    if int(window.get(str(seat), 0) or 0) > 0:
        return True
    revolution = engine_game.revolution_window(state)
    return (revolution.get("window") == "open"
            and revolution.get("seat") == str(seat))


def _status_answer(repo: Repository, command: GameCommand,
                   record: GameRecord,
                   ) -> tuple[tuple[GameView, ...], tuple[AuditEvent, ...]]:
    """The views and the audit a `status` answers with.

    Read-only by construction — the caller returns before `apply_command` and
    `commit_turn`, so no version moves, no receipt is consumed and no pacing
    deadline is touched. That property is the whole reason a recovery command
    is safe to offer: a player reaches for it precisely when they are unsure
    what state they are in, and it must not be able to change that state.

    The `Dispatch` itself is built at the router's own branch rather than
    returned from here: route's receipt discipline is read from the shape each
    branch returns, and an opaque helper call says nothing about whether the
    answer is an acceptance or a refusal.

    Postcondition: at most ONE private view, addressed to the caller, and only
    when something is actually pending on their seat. A status that re-prompted
    the table would turn one player's lost message into everyone's interrupted
    one (the same cadence rule `pacing.notify_taxation_owed` follows), and one
    that prompted an off-turn caller would deliver controls that exist only to
    be refused.
    Postcondition: `status all` (the adapters' `broadcast` flag) adds exactly
    ONE public view — an ANNOUNCEMENT whose `text` is the board's own current
    rendering — and nothing else changes. The text is minted here from the
    record already loaded, and a text-carrying ANNOUNCEMENT is delivered
    verbatim without a version guard (`http_api._renders_from_state`), which
    is the right semantics for a snapshot: it quotes the table as it stood at
    the moment the player asked. No throttle by recorded decision
    (2026-08-22 audit): one public post per invocation, self-limiting because
    the poster spams their own channel, and the in-place board already
    updates on every turn.
    """
    seats = list(record.state.get("seats") or ())
    seat = seats.index(command.actor_id)
    views: tuple[GameView, ...] = ()
    if _awaited_from(record.state, seat):
        views = (GameView(game_id=record.game_id, game_version=record.version,
                          audience_id=command.actor_id,
                          surface=Surface.TURN_PROMPT),)
    if command.args.get("broadcast"):
        board = presentation.render_board(
            GameView(game_id=record.game_id, game_version=record.version,
                     audience_id="channel", surface=Surface.BOARD),
            engine_game.public_projection(record.state),
            game_token=record.game_code)
        views = views + (GameView(game_id=record.game_id,
                                  game_version=record.version,
                                  audience_id="channel",
                                  surface=Surface.ANNOUNCEMENT,
                                  text=board.text),)
    audit = (AuditEvent(_ACCEPTED_EVENT, record.game_id, command.actor_id,
                        "accepted", {"verb": "status"}),)
    repo.write_audit(audit[0])
    return views, audit


def _commit_turn_and_badges(repo: Repository, record: GameRecord,
                            expected_version: int, receipt: EventReceipt,
                            audit_events: tuple[AuditEvent, ...],
                            deadline: Deadline | None,
                            play: Play | None,
                            deltas: tuple[PlayerStatsDelta, ...],
                            retire_board: bool = False,
                            ) -> tuple[GameRecord, dict[str, tuple[str, ...]]]:
    """Commit one turn, folding this turn's badges into the same transaction.

    The stats commit is a SUPERSET of the plain one, probed with getattr. The
    probe is not tidiness: two dozen hand-rolled repository doubles in the test
    suite implement `commit_turn` and nothing else, and a repository without the
    stats variant must commit exactly as before and simply award nothing. The
    plain path is also taken when the fold produced nothing, so a verb no badge
    counts opens no claim transaction.

    Postcondition: raises whatever the repository raises — `VersionConflict` for a
    lost race, anything else for a datastore fault — so the caller's existing
    branches decide what the player is told. A fault in the ACHIEVEMENTS layer is
    not among them: the store absorbs its own (see `commit_turn_with_stats`).
    Postcondition: the returned claim map names only badges this transaction
    inserted, and is empty on the plain path.
    """
    commit_with_stats = getattr(repo, "commit_turn_with_stats", None)
    if deltas and commit_with_stats is not None:
        return commit_with_stats(record, expected_version, receipt, audit_events,
                                 deadline=deadline, play=play, deltas=deltas,
                                 retire_board=retire_board)
    return repo.commit_turn(record, expected_version, receipt, audit_events,
                            deadline=deadline, play=play,
                            retire_board=retire_board), {}


def _unlock_notices(committed: GameRecord,
                    claimed: dict[str, tuple[str, ...]],
                    ) -> tuple[GameView, ...]:
    """One private notice per earner for the badges a commit just claimed.

    `claimed` names only the keys the claim transaction actually INSERTED, so a
    badge already held announces nothing however many later turns re-clear its
    bar, and a redelivery short-circuits on its receipt long before the fold.

    `Surface.RULES` because its renderer hands `view.text` to the reader
    verbatim, hardcodes PRIVATE, addresses the view's own audience and carries no
    actions. The hand surfaces are wrong for it: both print the seat's cards
    under the text, which is noise on an unlock, false at game over, and the
    shape the live table harness parses out of every DM to check the deck.

    Postcondition: ordered by player id, and a player whose claims name no known
    badge gets no notice — a key the catalog has since dropped is a row nobody
    can render, not an empty message.
    """
    notices: tuple[GameView, ...] = ()
    for player_id, keys in sorted(claimed.items()):
        badges = [achievements.CATALOG_BY_KEY[key] for key in keys
                  if key in achievements.CATALOG_BY_KEY]
        if badges:
            notices += (GameView(
                game_id=committed.game_id, game_version=committed.version,
                audience_id=player_id, surface=Surface.RULES,
                text=presentation.render_achievement_unlocks(badges)),)
    return notices


def _load_target_game(repo: Repository,
                      command: GameCommand) -> GameRecord | None:
    """The live game a command acts on: the one it NAMES, else the one its
    channel holds.

    Naming a game changes only where the record comes from. It comes back under
    the same live-status filter `load_by_channel` applies, and every
    authorization, turn and legality check downstream runs against it unchanged
    — a game id appears in a private prompt and a prompt can be forwarded, so
    the id must buy the holder nothing.

    `getattr`, matching route's `load_deadline` read: a repository without this
    read resolves no named game rather than raising, which is the fail-closed
    direction — the command is refused, never applied to a game nothing could
    confirm.
    """
    named = command.args.get("game_id", "")
    if not named:
        return repo.load_by_channel(command.channel_id)

    # A named slash command is authenticated in one platform/workspace, and
    # that installation must own the game the token resolves. Raw actor ids
    # are not tenant-global — resolving globally before the seat check lets a
    # same-id stranger in another installation inherit that seat's authority
    # (status leaks the hand; play/tax mutate the game). Missing identity seams
    # fail closed; a one-argument compatibility fallback would reopen it.
    workspace_id = command.args.get("workspace_id", "")
    resolver = getattr(repo, "resolve_installation", None)
    loader = getattr(repo, "load_live_game", None)
    if not workspace_id or resolver is None or loader is None:
        return None
    installation_id = resolver(command.platform, workspace_id)
    if installation_id is None:
        return None
    return loader(named, installation_id)


def _route_pre_apply_guards(repo: Repository, command: GameCommand,
                             handler: HandlerSpec,
                             record: GameRecord) -> Dispatch | None:
    """The refusals that stand between a loaded record and the apply.

    A command naming a game the channel no longer holds, a capability signed
    for an earlier version, and the actor failing the handler's role — each
    is a terminal refusal and each is decided before the engine sees the
    command. Returns None when the command may proceed to the apply; the
    guard order and every rationale comment is preserved verbatim from
    `route`'s original inline text.
    """
    # A command carrying a game id must name the game the channel actually
    # holds. Three producers populate one: the scheduler's SYNTHETIC commands
    # (stamping the game id of the deadline that fired), and Mattermost ACTION
    # commands, which carry the signed `g` their button was rendered for — a
    # channel hosts a sequence of games whose versions each restart at 1, so
    # the `expected_version` guard below cannot catch a stale button replayed
    # against a rematch that reached the same version; only this id comparison
    # can. Slash commands still carry `game_id=""` on both platforms (a typed
    # verb names no game and always means the channel's live one), as do Slack
    # interactions, whose payload signs no game claim.
    #
    # The hazard it closes: the scheduler names the game from the record it
    # SCANNED, but resolves the channel separately and route() then loads by
    # CHANNEL — so the two can disagree. `store.games_with_due_deadlines` now
    # filters on `g.status IN ('lobby', 'active')`, which removes the steady
    # state where a cancelled game G1's surviving deadline is rescanned forever.
    # What remains is the window: G1 is live when the scan reads it, and is
    # cancelled and replaced by a new live game G2 in channel C before the
    # dispatch reaches route(). `load_by_channel` then returns G2, and G1's
    # actor and seat index get applied to it. The receipt key is
    # `{G1_id}:{version}:stall`, so idempotency does not stop it: it names G1,
    # and G2 has never seen it.
    #
    # A `record.status` guard in `classify_due_action` does not fix this either
    # — it reads G1's scan-time status, which was live. G2 is active; it is the
    # one being written to. Only comparing the two game ids does, so this stays
    # as defence in depth behind the scan's predicate.
    if command.game_id and command.game_id != record.game_id:
        audit = (AuditEvent("command.game_mismatch", command.game_id,
                            command.actor_id, "game_mismatch",
                            {"verb": command.verb,
                             "loaded_game_id": record.game_id}),)
        return _refuse(repo, command, handler,
                       "that game is no longer the live game in this channel",
                       audit, to_telemetry=True, record=record)

    # A capability signed for an earlier version of this game is stale: the
    # table has moved, and the prompt it came from no longer describes it.
    # Buttons live in persistent DMs (D-020), so they outlive their turn.
    # Refused here rather than left to the engine, which would answer with a
    # rules refusal that does not explain what actually happened.
    if (command.expected_version is not None
            and command.expected_version != record.version):
        audit = (AuditEvent("command.stale_capability", record.game_id,
                            command.actor_id, "stale_capability",
                            {"verb": command.verb,
                             "expected_version": str(command.expected_version),
                             "record_version": str(record.version)}),)
        return _refuse(repo, command, handler,
                       "the table has moved on since that prompt — "
                       "ask for your turn prompt again", audit,
                       to_telemetry=True,
                       views=_stale_taxation_reissue(command, record),
                       record=record)

    denial = authorize(handler, command, record)
    if denial is not None:
        audit = (AuditEvent("command.denied", record.game_id, command.actor_id,
                            "denied", {"verb": command.verb}),)
        if _read_only_shape(command):
            # Queries sit outside the receipt boundary in BOTH directions
            # (see _QUERY_VERBS); their denials re-evaluate on redelivery,
            # which can mutate nothing.
            telemetry.audit(audit[0])
            repo.write_audit(audit[0])
            return Dispatch(command, handler, denial, (), audit, record=record)
        return _refuse(repo, command, handler, denial, audit,
                       to_telemetry=True, record=record)
    return None



def _route_deadline(new_record: GameRecord, record: GameRecord,
                    command: GameCommand, now: str,
                    repo: Repository) -> tuple[bool, "Deadline | None"]:
    """The pacing deadline a commit writes in the SAME transaction as itself.

    Returns `(writes_deadline, deadline)` — the first tells the caller
    whether a prior deadline must be CLEARED (nothing is awaited), the
    second is the row the commit writes when something is.

    # oft: impl -> req~dom.dalmuti4.scheduler~1

    A turn that leaves a current seat awaiting an action gets its next
    reminder/stall deadline (req~dom.dalmuti4.scheduler~1) written IN THE
    SAME transaction as the commit; a commit that leaves nothing awaited
    writes no deadline at all, and the caller clears any prior one. Every
    rationale comment is preserved verbatim from the original inline text;
    `route`'s docstring names the postconditions.
    """
    # Pacing deadline: a turn that leaves a current seat awaiting an action gets
    # its next reminder/stall deadline (req~dom.dalmuti4.scheduler~1) written IN
    # THE SAME transaction as the commit. Atomicity matters — a committed turn
    # must ALWAYS carry the deadline a later stall check reads; a best-effort
    # post-commit write could be permanently lost, because a redelivery replays
    # through the receipt short-circuit above and would skip it. The deadline's
    # game_version is the COMMITTED version (record.version + 1) so the
    # scheduler's stall event_id keys the turn that is actually awaited. A commit
    # that leaves no current seat (round over) or a `cancel` writes no deadline
    # and clears any prior one below.
    #
    # `current_seat is not None` is NOT the whole test for "something is
    # awaited", and treating it as one is what left an unanswered declaration
    # window waiting forever: GD-025a's window pauses the round with NO current
    # seat at all, so a paused round got no deadline, so no tick ever fired for
    # it and nothing could resolve it (req~dom.dalmuti4.stall-handling~1). A
    # round awaiting a DECLARATION is awaiting an action just as much as a round
    # awaiting a play, so it gets a deadline too — one whose `awaiting_seat` is
    # the holder (see `contracts.Deadline`). Gated on the COMMITTED status for the
    # reason the declaration prompt below is: a `cancel`, or any other path to an
    # absorbing status, can commit a state whose window is still open, and an
    # ended game awaits nothing.
    next_current = new_record.state.get("current_seat")
    awaits_declaration = (new_record.status == "active"
                          and engine_game.revolution_window_is_open(
                              new_record.state))
    # An OPEN lobby awaits the host just as much as a round awaits a play, so
    # it gets a deadline too — without one, nothing is ever due and
    # `AppConfig.lobby_expiry_days` (parsed by the composition root) was
    # referenced nowhere else.
    lobby_is_open = str(new_record.state.get("lobby_state", "")) == "open"
    # An open taxation window pauses the round with NO current_seat, so without
    # this the paused state would get no deadline at all and nothing would ever
    # come due to rescue it -- the window would be unreachable by the scheduler
    # and one absent player could block the table forever.
    awaits_taxation = bool(new_record.state.get(
        engine_game.TAXATION_WINDOW_KEY))
    writes_deadline = command.verb != "cancel" and (next_current is not None
                                                    or awaits_declaration
                                                    or awaits_taxation
                                                    or lobby_is_open)
    turn_deadline = None
    if writes_deadline:
        projected = GameRecord(new_record.game_id, record.version + 1,
                               new_record.variant, new_record.status,
                               new_record.state)
        turn_deadline = pacing.next_deadline(projected, now, repo.config)
        turn_deadline = _restore_prior_lobby_clocks(
            turn_deadline, new_record, record, command, repo,
            lobby_is_open=lobby_is_open, next_current=next_current,
            awaits_declaration=awaits_declaration,
            awaits_taxation=awaits_taxation)
    return writes_deadline, turn_deadline




def _restore_prior_lobby_clocks(turn_deadline: "Deadline | None",
                                 new_record: GameRecord,
                                 record: GameRecord,
                                 command: GameCommand,
                                 repo: Repository,
                                 *,
                                 lobby_is_open: bool,
                                 next_current: object,
                                 awaits_declaration: bool,
                                 awaits_taxation: bool) -> "Deadline | None":
    """Carry a prior deadline's clocks forward when a NON-HOST moved the lobby.

    An open lobby's clocks measure HOST inactivity — the logic table's
    trigger is `host_inactive`, "no host action" (req~dom.dalmuti4.lobby~1) —
    so a NON-HOST's join or leave must not re-arm them. Recomputing
    unconditionally let bystander churn push the 7-day expiry forward
    forever, holding the channel's one live-game slot for a lobby whose
    host was long gone. The fresh clocks stand only when the committing
    actor holds the host seat (creation and claim_host both do); otherwise
    a prior row for THIS loaded game version carries its due times and
    reminder count into the new row. A mismatched row is stale state, so
    the fresh clocks win instead of hiding that mismatch inside a
    current-version row.
    """
    if (lobby_is_open and next_current is None
            and not awaits_declaration and not awaits_taxation):
        # An open lobby's clocks measure HOST inactivity — the logic
        # table's trigger is `host_inactive`, "no host action"
        # (req~dom.dalmuti4.lobby~1) — so a NON-HOST's join or leave must
        # not re-arm them. Recomputing unconditionally let bystander
        # churn push the 7-day expiry forward forever, holding the
        # channel's one live-game slot for a lobby whose host was long
        # gone. The fresh clocks stand only when the committing actor
        # holds the host seat (creation and claim_host both do);
        # otherwise a prior row for THIS loaded game version carries its
        # due times and reminder count into the new row. A mismatched row
        # is stale state, so the fresh clocks above win instead of hiding
        # that mismatch inside a current-version row.
        host_seat = new_record.state.get("host_seat")
        seats_now = list(new_record.state.get("seats") or ())
        actor_is_host = (isinstance(host_seat, int)
                         and 0 <= host_seat < len(seats_now)
                         and seats_now[host_seat] == command.actor_id)
        if not actor_is_host:
            loader = getattr(repo, "load_deadline", None)
            prior_deadline = loader(record.game_id) if loader else None
            if (prior_deadline is not None
                    and prior_deadline.game_version == record.version):
                turn_deadline = replace(
                    turn_deadline,
                    reminder_due_at=prior_deadline.reminder_due_at,
                    stall_due_at=prior_deadline.stall_due_at,
                    reminders_sent=prior_deadline.reminders_sent)
    return turn_deadline


def _route_read_markers(result: object,
                        command: GameCommand) -> tuple[bool, "_RouteViewFlags", bool]:
    """Read the engine's marker strings back into route's own facts.

    # oft: impl -> req~dom.dalmuti4.round-lifecycle~1

    A marker string in `announcements` is the only channel that survives
    the state -> dict round trip, so each delivered view keys on one of
    these substrings; every rationale comment is preserved verbatim from
    the original inline text. Returns `(round_over, flags,
    exchange_settled)` — the boundary and view assemblies read the
    markers from the bundled flags.
    """
    from .engine import round as round_module

    round_over = (result.state.get(engine_game.ROUND_LIFECYCLE_KEY)
                  == round_module.RoundState.COMPLETE.value)
    # The engine records an auto-pass in `announcements` (the
    # `"seat {seat} auto-passed"` append in `engine_game.apply_command`);
    # without reading it here the string is discarded and the table is told
    # nothing — req~dom.dalmuti4.stall-handling~1's "the table is told".
    auto_passed = any("auto-passed" in a for a in result.announcements)
    # A seat EMPTYING ITS HAND is public news the same way an auto-pass is:
    # the engine marks the one accepted play that does it with its own
    # announcement string ("seat N went out"), read back here exactly like
    # the markers around it. Only an accepted `play` ever produces the
    # marker — a pass changes no hand and every other verb returns before
    # the trick-outcome serialization — so the playing seat named by the
    # command IS the seat that went out.
    seat_went_out = any("went out" in a for a in result.announcements)
    # A declared revolution cancels the whole table's exchange, and a GREATER
    # one reverses everybody's place (GD-024), so both are public events the
    # channel has to be told about. The engine reports which happened the same
    # way it reports an auto-pass — through `announcements` — because the
    # distinction is not recoverable from committed state alone: after a
    # reversal the declarer IS the leader, but so is a Greater Dalmuti who
    # declared an ordinary revolution.
    declared_revolution = any("revolution was declared" in a
                              for a in result.announcements)
    greater_revolution = any("greater revolution was declared" in a
                             for a in result.announcements)
    # Finding 1 (req~dom.dalmuti4.lobby~1): a claimed host is invisible
    # without its own announcement, detected the same way an auto-pass is
    # detected above — the engine's `announcements` marker string is the only
    # channel that survives the state -> dict round trip, so it is read back
    # here rather than re-derived from committed state (a claim and a state
    # where host_seat already happened to equal the actor's seat look
    # identical otherwise).
    host_claimed = any("host controls were claimed" in a
                       for a in result.announcements)
    # The engine marks a committed settings change the same way it marks a
    # claimed host: the settings keys are invisible on a board refresh, so
    # without this marker's announcement the table would never learn their
    # game's terms just changed under them.
    settings_changed = any("game settings were changed" in a
                           for a in result.announcements)
    # The CHOICE path settles on the final `tax` commit, not at a round
    # boundary -- the engine marks that commit with its own announcement
    # string, read back here exactly like the auto-pass marker above. The
    # round_over emission below covers the default path, where settling and
    # advancing are one commit; without this branch a chosen exchange was
    # never announced at all (confirmed live: a 4-round taxation-choice game
    # delivered zero settle notices for its middle windows), because the next
    # deal clears `taxation_result` before the next boundary can read it.
    exchange_settled = any("exchange is settled" in a
                           for a in result.announcements)
    flags = _RouteViewFlags(
        round_over=round_over, settled_this_commit=False,
        exchange_settled=exchange_settled,
        declared_revolution=declared_revolution,
        greater_revolution=greater_revolution, auto_passed=auto_passed,
        seat_went_out=seat_went_out, host_claimed=host_claimed,
        settings_changed=settings_changed)
    return round_over, flags, exchange_settled




def _route_load_target(repo: Repository, command: GameCommand,
                       handler: HandlerSpec
                       ) -> "tuple[GameRecord, str, GameCommand] | Dispatch":
    """Load the game this command acts on, or refuse when none is live.

    The game the command NAMES when it names one, else the game its
    channel holds; a command naming a game nobody can act on is refused in
    words rather than by silence. Every rationale comment is preserved
    verbatim from the original inline text. Returns `(record,
    named_game_id, command)` — the COMMAND is returned because the typed
    token is NORMALIZED to the loaded game's id here, and the cascade's
    synthetic passes stamp that id — or the Dispatch the no-game refusal
    answers with.
    """
    named_game_id = command.args.get("game_id", "")
    record = _load_target_game(repo, command)
    if record is None:
        denial = (NO_LIVE_GAME_BY_ID if named_game_id
                  else "no active game in this channel")
        audit = (AuditEvent("command.no_game", named_game_id or command.game_id,
                            command.actor_id, "no_active_game", {}),)
        if _read_only_shape(command):
            repo.write_audit(audit[0])
            return Dispatch(command, handler, denial, (), audit)
        return _refuse(repo, command, handler, denial, audit)

    if named_game_id:
        # NORMALIZE, once, the moment the record is confirmed. `args["game_id"]`
        # arrives as whatever the player TYPED — a short code or a hex id — and
        # everything downstream treats it as an id: `_delivery_channel` looks
        # the game up with it to send the board to the table rather than the
        # DM, and the auto-pass cascade stamps it into synthetic commands. Both
        # resolve by id exactly, so a code left standing there resolves nothing
        # and the turn's views are silently suppressed. Doing it here is what
        # keeps the rest of route from having to know a code exists at all.
        command = replace(command,
                          args={**command.args, "game_id": record.game_id})
        named_game_id = record.game_id
    return record, named_game_id, command



def _route_telemetry(command: GameCommand) -> None:
    """The health counters an accepted command moves.

    # oft: impl -> req~ops.observability~1

    Every rationale comment is preserved verbatim from the original inline
    text.
    """
    if command.verb in ("play", "pass", "auto_pass"):
        telemetry.increment("plays_accepted")
        if command.verb == "auto_pass":
            telemetry.increment("auto_actions_taken")
    elif command.verb == "decline_revolution" and command.platform == "system":
        # An unanswered declaration window resolved by the stall handler is an
        # auto-action taken, and `auto_actions_taken` is a health-endpoint
        # counter (req~ops.observability~1), so omitting it would under-report
        # every one of them. Discriminated on the PLATFORM, not the verb,
        # because the auto-decline deliberately routes the same verb a human
        # clicks — `pacing.auto_action_command` is the only thing that stamps
        # platform="system". Not `plays_accepted`: a decline plays nothing.
        telemetry.increment("auto_actions_taken")


def _route_turn_facts(record: GameRecord, new_record: GameRecord,
                       command: GameCommand, result: object,
                       round_over: bool, flags: "_RouteViewFlags",
                       exchange_settled: bool, settled_this_commit: bool,
                       now: str
                       ) -> tuple[dict[int, int] | None, object,
                                  tuple[PlayerStatsDelta, ...]]:
    """The play log row, the acting seat's remainder, and the badge deltas.

    Every rationale comment is preserved verbatim from the original inline
    text: the remainder comes off the state the ENGINE returned (never the
    committed record, which a round boundary has already re-dealt), the
    play log derives from the engine's own accepted shapes, and a fold
    fault degrades to "no badge this turn" (D-030). Returns
    `(hand_after_play, played, deltas)`.
    """
    # What the acting seat is left holding, for the ack that names it
    # (`Dispatch.hand_after_play`). Read off the state the ENGINE returned,
    # never off `new_record`: the round-boundary branch above deals the next
    # round into the same commit, so a committed-state read would report a
    # hand the player has not seen yet as what this play left them.
    hand_after_play: dict[int, int] | None = None
    if command.verb == "play":
        hand_after_play = {
            int(rank): int(held) for rank, held
            in dict(dict(result.state.get("hands") or {})
                    .get(str(command.args.get("seat") or 0), {})).items()}

    # The append-only play log, written with the turn. `sequence` counts
    # plays within a ROUND and is derived from the state the engine just
    # produced rather than from a table read, so it needs no extra query
    # and cannot drift from the turn it belongs to.
    played = None
    if command.verb in ("play", "pass", "auto_pass"):
        rank_arg = command.args.get("rank")
        played = Play(
            game_id=record.game_id,
            round_number=int(result.state.get("round_number", 1) or 1),
            sequence=int(result.state.get("play_sequence", 0) or 0),
            seat_index=int(command.args.get("seat") or 0),
            action=_play_log_action(command.verb, record.state),
            # The log records the rank the ENGINE accepted, so its gate must
            # agree with int(): a signed decimal ("+3") commits as rank 3 —
            # an isdigit-only gate would write NULL for it and every
            # rank-conditional badge would silently lose the play.
            # Mirror the engine's own int(): the log records the rank the
            # engine accepted, so every spelling int() accepts — signed
            # ("+3"), underscore-separated ("1_3") — logs the same rank.
            rank=(int(rank_arg) if rank_arg else None),
            count=int(command.args.get("count") or 0),
            wilds=int(command.args.get("wilds") or 0),
            played_at="",
        )

    # This turn's badge-relevant facts, as one delta per affected player. Every
    # parameter is keyword-only: fourteen arguments of which six are booleans,
    # two of them one word apart, is a call site nobody can read.
    #
    # Wrapped, and the fault degrades to "no badge this turn" (D-030). The
    # catalog is an adornment and the game is the product: a counter that met a
    # state shape nobody anticipated would refuse this player's every retry with
    # the same raise, because the state and the command are the same each time.
    # The store makes the matching promise on its own half (its fold runs under
    # a SAVEPOINT); a fault in the COMMIT is not caught here and still fails the
    # turn, which is what keeps a claim from outliving it.
    deltas: tuple[PlayerStatsDelta, ...] = ()
    try:
        deltas = achievements.fold(
            verb=command.verb, actor_id=command.actor_id,
            pre_state=record.state, post_state=new_record.state,
            committed_status=new_record.status,
            round_over=round_over,
            game_complete=round_over and new_record.status == "complete",
            declared_revolution=flags.declared_revolution,
            greater_revolution=flags.greater_revolution,
            auto_passed=flags.auto_passed,
            # Both halves of "this commit settled an exchange": the engine
            # announces the CHOICE path's final `tax`, and the round-boundary
            # branch above derives the DEFAULT path, where settling and
            # advancing are the same commit.
            exchange_settled=exchange_settled or settled_this_commit,
            play=played,
            # Route holds the clock as the ISO-`Z` string it stamps deadlines
            # with; the two time-of-day counters need the instant. Parsed by the
            # module that OWNS that stored format rather than re-parsed here,
            # which would give one string shape two readers.
            now=pacing.parse_absolute(now))
    except Exception as exc:  # noqa: BLE001 - logged, then degraded
        telemetry.log_event("achievements.fold_failed", {
            "game_id": record.game_id, "actor_id": command.actor_id,
            "verb": command.verb, "error": f"{type(exc).__name__}: {exc}"})

    return hand_after_play, played, deltas



def _route_apply(repo: Repository, command: GameCommand,
                  handler: HandlerSpec, record: GameRecord
                  ) -> tuple[object, "TaxationOutcome | None", GameCommand] | Dispatch:
    """Derive the acting seat, apply the engine, or refuse the malformed.

    The seat is derived from the loaded roster (CURRENT_SEAT authorization
    already proved the actor holds the current seat) so the command reaches
    the engine well-formed; only filled when absent, so an explicit seat
    (auto_pass, or a test driver) is preserved. Every rationale comment is
    preserved verbatim from the original inline text. Returns
    `(result, taxation, command)` — the COMMAND is returned because this
    helper's rebinds (typed ranks to internal, the derived seat) must reach
    the caller's play log and ack — or the Dispatch a malformed or refused
    command is answered with.
    """
    if command.verb in ("play", "tax"):
        command = _with_internal_ranks(command, record.variant)
    if command.verb in ("play", "pass", "tax") and "seat" not in command.args:
        seats = record.state.get("seats", [])
        if command.actor_id in seats:
            command = replace(command,
                              args={**command.args,
                                    "seat": str(seats.index(command.actor_id))})

    taxation: TaxationOutcome | None = None
    try:
        if command.verb == "tax":
            result, taxation = _apply_taxation_picks(record.state, command)
        else:
            result = engine_game.apply_command(record.state, command)
    except ValueError as exc:
        # A malformed play is a PLAYER MISTAKE, not a server fault. `play`'s
        # arguments arrive as free text — `proposal_from_command` raises
        # ValueError for a missing, non-integer or out-of-deck rank/count — and
        # nothing caught it, so `/dalmuti play abc 1` propagated out of route()
        # through http_api.plan() into do_POST's catch-all and answered HTTP
        # 500. The README already warns that `/dalmuti play 3:2` is the natural
        # typo (the colon form belongs inside a button, never typed), so the
        # mistake the docs anticipate was the one that returned an internal
        # error instead of an explanation.
        #
        # Audited as a rejection like any other refused play, so the event is
        # not lost by being answered politely.
        audit = (AuditEvent("play.rejected", record.game_id, command.actor_id,
                            "rejected", {"reason": "malformed arguments",
                                         "verb": command.verb}),)
        return _refuse(repo, command, handler, str(exc), audit,
                       to_telemetry=True, rejected_play=True, record=record)
    if result.rejection is not None:
        audit = (AuditEvent("play.rejected", record.game_id, command.actor_id,
                            "rejected", {"reason": result.rejection.reason,
                                         "clause_id": result.rejection.clause_id}),)
        return _refuse(repo, command, handler,
                       rejection_text(result.rejection), audit,
                       to_telemetry=True, rejected_play=True, record=record)

    # Decide the persisted status + state. `start` is a two-step transition:
    # apply_command marks the lobby "started" (no deal), then deal_new_game
    # builds the round-one playable state with an injected random source so the
    # shuffle is unpredictable in production and pinnable under a test seed
    # (req~dom.dalmuti4.deal~1). cancel goes absorbing; everything else keeps its
    # loaded status (join/leave stay 'lobby', play/pass stay 'active').
    #
    # The multi-round loop lives on top of the play/pass path: a play or pass
    # that ends the round makes the engine emit "the round is over" (and leaves
    # `current_seat` None — the reliable ROUND_DONE signal, the same one the
    # post-commit announcement already keys on). When that fires, this step is a
    # round boundary, not an ordinary turn:
    #   * at the round_limit the game is OVER — persist the completed round
    #     absorbing at "complete" (load_by_channel returns only lobby/active, so
    #     no further play is accepted afterwards) and name the overall winner;
    #   * otherwise ADVANCE — advance_to_next_round deals the next round with
    #     role assignment, persisted "active". In the ORDINARY case it also runs
    #     taxation (its own conserved, top-role-leads state) and the new leader is
    #     seated and awaited. NOT in every case: a Great-Dalmuti deal that gives a
    #     seat both Jesters PAUSES at GD-025a's declaration window and returns
    #     UNTAXED, with no current seat at all — taxation runs later, in
    #     settle_taxation, if the holder declines. That case is what the
    #     `awaits_declaration` half of `writes_deadline` below exists for; a
    #     "seated and awaited" reading of this branch is exactly what left a
    #     paused round with no deadline and nothing to resolve it.
    # `round_limit` is read from state (the flat state dict carries it from the
    # lobby through every deal/advance); a missing `round_number` means round one
    # (deal_new_game does not stamp one), matching advance_to_next_round.
    # The round machine's own verdict, stamped by `apply_command` under

    return result, taxation, command



def _route_commit(repo: Repository, command: GameCommand,
                  handler: HandlerSpec, record: GameRecord,
                  new_record: GameRecord, audit_events: tuple[AuditEvent, ...],
                  turn_deadline: object, played: object,
                  deltas: tuple[PlayerStatsDelta, ...],
                  round_over: bool
                  ) -> tuple[GameRecord, dict, int | None] | Dispatch:
    """Commit one accepted command; answer its races and faults as a Dispatch.

    R-1: state + receipt + audit (+ deadline, + play, + this turn's badges)
    commit as ONE atomic transaction, on ONE pooled connection — the
    repository call is the single transaction boundary (design). A datastore
    failure aborts the WHOLE thing so a redelivery can safely retry (no
    half-commit, no D-010 receipt hole). Returns
    `(committed, new_claims, actor_committed_version)` on success, or the
    Dispatch the race/fault answers the player with. Every rationale comment
    is preserved verbatim from the original inline text; the actor version is
    captured BEFORE the auto-pass cascade can rebind the caller's `committed`
    to the post-cascade aggregate, because the spent-prompt rewrite
    reconstructs the acted-on prompt's version from it (`- 1`).
    """
    # R-1: state + receipt + audit (+ deadline, + play, + this turn's badges)
    # commit as ONE atomic transaction, on ONE pooled connection — the
    # repository call is the single transaction boundary (design). A datastore
    # failure aborts the WHOLE thing so a redelivery can safely retry (no
    # half-commit, no D-010 receipt hole).
    try:
        committed, new_claims = _commit_turn_and_badges(
            repo, new_record, record.version,
            EventReceipt(command.platform, command.event_id, record.game_id,
                         "accepted", ""),
            audit_events, turn_deadline, played, deltas,
            retire_board=round_over)
        # Captured BEFORE the auto-pass cascade can rebind `committed` to the
        # post-cascade aggregate: this is the one version bump THIS command
        # made, and the spent-prompt rewrite reconstructs the acted-on prompt's
        # version from it (`- 1`).
        actor_committed_version = committed.version
        return committed, new_claims, actor_committed_version
    except VersionConflict:
        if _event_already_accepted(repo, command):
            # The lock loser of a concurrent DUPLICATE delivery: its sibling
            # committed this very event's accepted receipt in the winning
            # transaction. Answering "the table has moved; try again" would
            # report failure — and audit a conflict — for an event that
            # succeeded; replay the acceptance instead, exactly as the
            # create path does after `GameExists`.
            #
            # record=None, like the entry-replay branch: the pre-commit
            # record names the table as it was BEFORE the sibling's commit,
            # so an ack built from it would report stale facts as current
            # (a `config` ack naming the old settings) and the typed-turn
            # follow-ups would fire a second time for an event that already
            # had its round — a duplicate outcome DM and a spent-prompt
            # rewrite keyed on the wrong version.
            return Dispatch(command=command, handler=handler, denial=None,
                            views=(), audit=(), replayed=True)
        conflict_audit = AuditEvent("commit.conflict", record.game_id,
                                    command.actor_id, "version_conflict", {})
        repo.write_audit(conflict_audit)
        return Dispatch(command, handler,
                        "the table has moved; please try again", (),
                        (conflict_audit,), record=record)
    except Exception as exc:
        # Log + counter, deliberately NOT an audit — see `create.failed` above
        # for why: the audit sink IS the thing that just failed. This branch is
        # otherwise the only one in route() that tells the player something went
        # wrong while telling the operator nothing at all.
        telemetry.log_event("commit.failed", {
            "game_id": record.game_id, "actor_id": command.actor_id,
            "verb": command.verb, "error": f"{type(exc).__name__}: {exc}"})
        telemetry.increment("datastore_failures")
        return Dispatch(command, handler,
                        "a temporary problem prevented saving; please try again",
                        (), (), record=record, transient=True)



def _cascade_is_eligible(command: GameCommand, committed: GameRecord,
                         cascade: bool) -> bool:
    """Whether the committed turn may drive an auto-pass cascade at all.

    Gated on the VERB as well as the re-entrancy flag and the manual-pass
    opt-out: the cascade is a consequence of a turn being taken, and only
    play/pass/auto_pass take one. Without this it ran after any committed
    verb on an active game -- `claim_host` on an active game with a forced
    current seat made the claiming player trigger a pass on someone else's
    behalf, which is a turn nobody asked for attributed to nobody's action.
    """
    return (cascade and command.verb in ("play", "pass", "auto_pass")
            and committed.status == "active"
            and not committed.state.get("manual_pass"))



def _cascade_seat_hand(committed: GameRecord, seat: object) -> dict[int, int]:
    """The current seat's hand, INT-keyed for `_seat_must_pass`.

    # oft: impl -> req~dom.dalmuti4.stall-handling~1

    `committed.variant` off the record, not a subscript into state: several
    doubles build a state with no "variant" key, and a KeyError here would
    fail a turn that has already committed.
    """
    return {int(r): int(n) for r, n
            in (committed.state.get("hands") or {}).get(str(seat), {}).items()}


def _cascade_seat_is_forcible(committed: GameRecord, seat: object) -> bool:
    """Whether the cascade may pass the CURRENT seat on the table's behalf.

    False — with a logged fault — for a pointer outside the roster: that is
    corrupt state, and this runs AFTER the turn committed, so letting the
    IndexError escape would 500 a request whose state change is already
    durable, which reads to the player as a lost turn that was not lost.
    """
    roster = committed.state.get("seats") or []
    if not 0 <= int(seat) < len(roster):
        telemetry.log_event("route.auto_pass_bad_seat",
                            {"game_id": committed.game_id,
                             "seat": str(seat)})
        return False
    return True


def _route_preamble(command: GameCommand, repo: Repository,
                   handler: HandlerSpec | None) -> Dispatch | None:
    """The pre-load answers: help, config help, redelivery replay, unknown
    verbs, achievements — or None when the command reaches the load.

    # oft: impl -> req~dom.dalmuti4.recovery~1

    Every rationale comment is preserved verbatim from the original inline
    text; `route`'s docstring names the postconditions. `now` is accepted for
    signature symmetry with the routes that stamp a deadline.
    """
    # HELP is answered before the repository is even required. It reads no
    # state, writes none, and emits no view — its whole answer is a pure
    # function of the handler table — so nothing is gained by routing it
    # through the record load, the receipt check or the audit write, and
    # something is lost: the one command that explains the system would stop
    # working exactly when the system is degraded. It also needs to answer in
    # a channel that has never had a game, which is where someone stands when
    # they need it.
    if command.verb == "help":
        return Dispatch(command, resolve_handler("help"), None, (), ())

    # `config help` is answered here for the same reason `help` is: its whole
    # answer is static text, and it is most useful in a channel that has no
    # game yet — the moment a would-be creator is choosing options.
    if (command.verb == "config"
            and command.args.get("text", "").strip() == "help"):
        return Dispatch(command, resolve_handler("config"), None, (), ())

    prior = repo.find_event_receipt(command.platform, command.event_id)
    if prior is not None:
        # A REFUSED receipt replays the refusal shape, never the verb's
        # success confirmation: the accepted-replay branch below acks with
        # the verb's confirmation text, which would claim success for an
        # event that was refused. (`getattr`, because a receipt double may
        # be a bare tuple — anything without an outcome replays as accepted,
        # which is what every pre-refusal receipt was.)
        outcome = getattr(prior, "outcome", "") or ""
        if isinstance(outcome, str) and outcome.startswith(_REFUSED_PREFIX):
            return Dispatch(command, None, ALREADY_REFUSED, (), ())
        return Dispatch(command=command, handler=None, denial=None,
                        views=(), audit=(), replayed=True)

    if handler is None:
        verbs = ", ".join(spec.verb for spec in HANDLERS
                          if spec.verb not in _INTERNAL_VERBS)
        audit = (AuditEvent("command.unknown", command.game_id, command.actor_id,
                            "unknown_verb", {"verb": command.verb}),)
        return _refuse(repo, command, None,
                       f"unknown command; try: {verbs}", audit)

    # ACHIEVEMENTS: answered before any game is loaded, and the only verb whose
    # answer has nothing to do with a table. A badge record is keyed by
    # installation and player, so the verb has to work in a channel that has
    # never held a game and in a DM, which can hold none — and reaching
    # `_load_target_game` would refuse it with "no active game in this channel",
    # which is the wrong answer to a question about the player. `help` is the
    # same shape one step earlier; this one needs the repository, for the audit
    # here and for the read the ack makes.
    #
    # Nothing here calls `authorize`: it reads its roles off a record, and there
    # is none. The verb is open to anyone by DECLARATION — ANY_CHANNEL_MEMBER on
    # its HandlerSpec, as `help` and `create` are for the same reason — so a
    # stricter role written there later would read as a restriction that is
    # enforced by nothing, because req~sec.access-control~1 never runs on this
    # path. The tests pin the three.
    #
    # Only the audit happens here. The PAGE is rendered on the ack path
    # (`http_api._achievements_page`), where the whole answer is already a
    # private document rather than a delivered view: a view carries a game id,
    # and a delivery loads the game to find its channel — neither of which a
    # gameless verb has.
    if command.verb == "achievements":
        audit = AuditEvent(_ACCEPTED_EVENT, command.game_id,
                           command.actor_id, "accepted",
                           {"verb": "achievements"})
        repo.write_audit(audit)
        return Dispatch(command, handler, None, (), (audit,))
    return None


def _cascade_auto_pass_command(committed: GameRecord, command: GameCommand,
                               named_game_id: str, seat: object,
                               before: int) -> GameCommand:
    """The synthetic auto-pass for the CURRENT seat, routed like a human's.

    The named game rides along: `replace` builds fresh args, and a synthetic
    pass that dropped the name would be resolved against the DM the
    triggering play was typed in and refused there. `expected_version=None`
    is REQUIRED, not tidiness: every button press carries an
    `expected_version`, and `route` refuses a command whose claim no longer
    matches the freshly loaded record — inheriting it through `replace`
    means the first auto-pass is refused as `stale_capability` the moment
    the triggering turn committed its version bump.
    """
    roster = committed.state.get("seats") or []
    auto_args = {"seat": str(seat)}
    if named_game_id:
        auto_args["game_id"] = named_game_id
        auto_args["workspace_id"] = command.args["workspace_id"]
    return replace(command, verb="auto_pass",
                   args=auto_args,
                   expected_version=None,
                   event_id=f"{committed.game_id}:{before}:autopass",
                   actor_id=str(roster[int(seat)]))


def _route_autopass_cascade(committed: GameRecord,
                              command: GameCommand,
                              named_game_id: str,
                              repo: Repository,
                              now: str,
                              *, cascade: bool
                              ) -> tuple[GameRecord, tuple[GameView, ...]]:
    """Force the passes a committed turn leaves unavoidable.

    # oft: impl -> req~dom.dalmuti4.stall-handling~1

    ONE loop drives a request. `cascade=False` on the nested call is what
    makes the seat-count bound real: without it the inner `route` runs this
    same loop, so the bound applies per LEVEL and nothing bounds the DEPTH.
    Every rationale comment is preserved verbatim from the original inline
    text; `route`'s docstring names the postconditions. Returns the FINAL
    committed record (re-read after every forced pass) and the unlock
    notices any cascaded commit earned — the one thing in a forced
    dispatch's discarded `views` that nobody chose to suppress (D-022).
    """
    cascaded_unlocks: tuple[GameView, ...] = ()
    if not _cascade_is_eligible(command, committed, cascade):
        return committed, cascaded_unlocks
    for _ in range(len(committed.state.get("seats") or ())):
        seat = committed.state.get("current_seat")
        if seat is None:
            break
        hand = _cascade_seat_hand(committed, seat)
        if (not _seat_must_pass(committed.variant, hand,
                                dict(committed.state.get("pile") or {}),
                                int(seat))
                or not _cascade_seat_is_forcible(committed, seat)):
            break
        before = committed.version
        forced = route(_cascade_auto_pass_command(
                           committed, command, named_game_id, seat, before),
                       now=now, cascade=False)
        # `forced.views` is DISCARDED on purpose (D-022, "Deliberately
        # not done"): a no-legal-play pass is instant and deterministic,
        # not a response to lateness, so the stall handler's "has not
        # acted in time" announcement would be false here and a per-skip
        # post would make a fast trick noisier than the manual one it
        # replaced. The skipped seats stay visible in the play log and
        # each player's own since-your-last-turn summary; the outer
        # dispatch's board and next prompt are rebuilt from the FINAL
        # committed record below, so nothing rendered goes stale.
        #
        # Its UNLOCK notices are harvested instead of discarded. That
        # discard is a rule about prompts and announcements — a per-skip
        # post the table did not need — and a badge a cascaded commit
        # earned is neither: it is private, it names a lifetime fact, and
        # nothing else will ever mention it. Kept even though today's fold
        # credits an auto-pass nothing, so the silence stays a property of
        # the catalog rather than of this loop.
        cascaded_unlocks += forced.achievement_views
        if forced.denial is not None:
            # The engine refused the pass we thought was forced. Stop and
            # let the human be prompted rather than looping on a refusal.
            break
        # Re-read the way the turn was loaded, not always by channel: a
        # command that NAMED its game was typed in a DM, whose channel
        # holds no game at all, so a by-channel re-read would answer None
        # and freeze this loop's progress check on a stale record.
        committed = _load_target_game(repo, command) or committed
        if committed.version <= before:
            # No commit landed, so the next iteration would read the same
            # state and pass the same seat again. Progress is this loop's
            # variant; stop the moment it stops holding rather than trust
            # the seat count to save us.
            break
    return committed, cascaded_unlocks




def _route_revolution_views(committed: GameRecord,
                            flags: "_RouteViewFlags") -> tuple[GameView, ...]:
    """The declaration-window prompt and the declared-revolution announcement.

    # oft: impl -> req~dom.dalmuti4.revolution~1
    """
    views: tuple[GameView, ...] = ()
    declared_revolution = flags.declared_revolution
    greater_revolution = flags.greater_revolution
    # GD-025a's declaration window: the round paused after dealing because one
    # seat holds both Jesters, so nobody has the turn and the ONLY thing that
    # can move the table on is that seat's answer. Prompt it privately — which
    # player holds both Jesters is hidden information, so this must never be a
    # channel post (req~q.security~1), and for the same reason the pending
    # window is not announced at all. The OUTCOME is announced (below, for a
    # declaration); a decline is deliberately silent, because play then begins
    # exactly as it would have if nobody had ever qualified.
    # Gated on the committed status, not on the verb: a `cancel` (or any other
    # path to an absorbing status) can commit a state whose window is still
    # open, and prompting the holder to answer a game that has ended would ask
    # for a decision nothing can apply.
    window = (engine_game.revolution_window(committed.state)
              if committed.status == "active" else {})
    if window.get("window") == "open":
        views = views + pacing.notify_revolution_window(committed,
                                                        int(window["seat"]))
    if declared_revolution:
        views = views + pacing.notify_revolution_declared(
            committed, greater=greater_revolution)
    return views




def _route_taxation_prompts(committed: GameRecord,
                            command: GameCommand) -> tuple[GameView, ...]:
    """The picker prompts for a commit that opened or narrowed an exchange.

    Seats owing a taxation return get their private prompt — nobody holds
    the turn while that window is open, so `notify_turn` emits nothing and
    without this the round would sit paused with no way for anyone to
    answer it. Emitted after every ACTIVE commit so each pick re-issues
    the prompt with the remaining count; narrowed to the acting seat for a
    `tax` commit, where only that seat's owed count moved and every other
    chooser's picker is still live and still correct.
    """
    taxed_seat = (int(command.args["seat"])
                  if command.verb == "tax" and "seat" in command.args
                  else None)
    return pacing.notify_taxation_owed(committed, only_seat=taxed_seat)




def _route_marker_views(committed: GameRecord, command: GameCommand,
                         flags: "_RouteViewFlags") -> tuple[GameView, ...]:
    """The announcements keyed on the engine's marker strings or the verb.

    The declaration-window prompt, a declared revolution, a go-out, an
    auto-pass, a claimed host, a settings change, a join, a cancel — each
    is invisible on a bare board refresh, each carries its own delivered
    view, and each rationale comment is preserved verbatim from the
    original inline text. Read-only with respect to `flags`; nothing here
    commits.
    """
    views: tuple[GameView, ...] = ()
    auto_passed = flags.auto_passed
    seat_went_out = flags.seat_went_out
    host_claimed = flags.host_claimed
    settings_changed = flags.settings_changed

    views = views + _route_revolution_views(committed, flags)
    # A go-out is invisible without its own announcement for the same
    # reason: the board view below edits the same message in place, and the
    # next seat's prompt is private — the channel is never told who just
    # left the round.
    if seat_went_out:
        out_seat = command.args.get("seat")
        if out_seat is not None:
            views = views + pacing.notify_went_out(committed, int(out_seat))
    # C11: an auto-pass is invisible without its own announcement — the board
    # view below is identical to the one every ordinary turn posts.
    if auto_passed:
        seat = command.args.get("seat")
        if seat is not None:
            views = views + pacing.notify_auto_passed(committed, int(seat))
    # Finding 1 (req~dom.dalmuti4.lobby~1): a claimed host is likewise
    # invisible without its own announcement — the board view below renders
    # identically whether or not host_seat changed
    # (`presentation.render_board` never reads it).
    if host_claimed:
        claimed_seat = committed.state.get("host_seat")
        if claimed_seat is not None:
            views = views + pacing.notify_host_claimed(committed,
                                                        int(claimed_seat))
    if settings_changed:
        views = views + pacing.notify_settings_changed(committed)
    # A join is likewise invisible without its own announcement — the board
    # view below is edited in place as one message, and an edit notifies
    # nobody, so seats fill in silence while the host waits for a table the
    # channel can see forming. Detected on the VERB rather than an engine
    # marker string: a committed `join` always ADDED a seat (an
    # already-seated actor is refused and never reaches the commit), and the
    # joiner is recoverable from the committed roster — the two facts a
    # marker would carry are both knowable here.
    if command.verb == "join":
        seats_now = list(committed.state.get("seats") or ())
        if command.actor_id in seats_now:
            views = views + pacing.notify_player_joined(
                committed, seats_now.index(command.actor_id))
    # Finding 5b (req~dom.dalmuti4.lobby~1, must): a cancel is likewise
    # invisible without its own announcement — the trailing board below
    # renders identically because `presentation.render_board` never reads
    # `lobby_state`, so the only visible effect used to be an ephemeral ack
    # to the actor alone.
    if command.verb == "cancel":
        views = views + pacing.notify_game_cancelled(committed)
    return views




def _route_boundary_views(committed: GameRecord, round_over: bool,
                          settled_this_commit: bool,
                          exchange_settled: bool) -> tuple[GameView, ...]:
    """The round-boundary announcements: the C9 completion notice and the
    per-trader taxation settlement notices.

    One view covers both round boundaries — an ADVANCE (committed carries
    the next round, whose new leader was already notified by the caller) and
    a GAME OVER (committed.status is "complete", so the adapter renders the
    winner via `presentation.render_announcement` reading the committed
    standings). Each trader is told what the exchange moved — but ONLY when
    the caller's commit is the one that settled it; every rationale comment
    is preserved verbatim from the original inline text.
    """
    # C9: emit the public announcement when the engine ends the round. This one
    # view covers both round boundaries — an ADVANCE (committed carries the next
    # round, whose new leader was already notified above) and a GAME OVER
    # (committed.status is "complete", so the adapter renders the winner via
    # presentation.render_announcement reading the committed standings).
    views: tuple[GameView, ...] = ()
    if round_over:
        views = views + pacing.notify_round_complete(committed)
        # Each trader told what the exchange moved — but ONLY when this commit
        # is the one that settled it. An ADVANCING boundary is: it re-deals and
        # runs the next round's taxation in the same commit. GAME OVER is not —
        # it does not advance, so the committed state is still the finished
        # round's and still carries the `taxation_result` settled rounds ago.
        # Announcing there re-sent every participant a byte-identical copy of an
        # old settlement, with a hand line rendered from the post-game state; one
        # player read theirs as round-one taxation in the NEXT game. Observed
        # live at a game's end.
        if settled_this_commit:
            views = views + pacing.notify_taxation_settled(committed)
        # Forget the stored board so the NEXT one is a fresh post rather than
        # another edit of the same message.
        #
        # req~ux.presentation~1's "updated in place" is about a round: within
        # one, editing a single message is exactly right, and is what keeps the
        # channel from filling with a board per turn. Across a boundary it is
        # wrong — one message was being rewritten for the whole GAME, so
        # scrolling back showed no record of how any earlier round ended, and
        # the round-over announcement pointed at a board that had already moved
        # on to the next deal.
        #
        # The retirement fact rides the round-over COMMIT itself — the delete
        # moves INSIDE the turn transaction (a `retire_board` on the commit
        # call), so no reader can observe the post-boundary version while the
        # retired row still names the old ref (kimi/qwen v57: a best-effort
        # trailing delete left a commit→delete gap every board reader could
        # trust a lying row through, and a lost delete entrenched the retired
        # post as the new round's live board).
    if exchange_settled and not round_over:
        views = views + pacing.notify_taxation_settled(committed)
    return views




def _route_views(committed: GameRecord, command: GameCommand,
                new_claims: dict,
                cascaded_unlocks: tuple[GameView, ...],
                flags: "_RouteViewFlags") -> tuple[tuple[GameView, ...],
                                                   tuple[GameView, ...]]:
    """Assemble every post-commit view a committed turn owes its audiences.

    Post-commit (state + receipt + audit are durable). A freshly-dealt game
    names its dealt current_seat — round one's randomly-drawn leader
    (D-031) — so `start` notifies that seat here exactly the way an
    accepted play notifies the next seat.

    Both actionable prompts below are gated on the COMMITTED status, the
    same rule the revolution-window prompt further down states: a `cancel`
    (or any path to an absorbing status) preserves `current_seat` and any
    open `taxation_window`, and a prompt soliciting an act on a game that
    has ended invites a click nothing can apply — delivered, on Mattermost,
    as a persistent DM (D-020) that outlives the game it names.

    Every per-branch obligation and gate documented on this assembly's
    original inline comments is preserved verbatim below; `route`'s own
    docstring names the postconditions.

    Returns `(views, achievement_views)` — the second is carried separately
    in `Dispatch` because the auto-pass cascade discards a forced
    dispatch's `views` on purpose while keeping its unlock notices
    (D-022).
    """
    round_over = flags.round_over
    settled_this_commit = flags.settled_this_commit
    exchange_settled = flags.exchange_settled

    views: tuple[GameView, ...] = ()
    current = committed.state.get("current_seat")
    if current is not None and committed.status == "active":
        views = pacing.notify_turn(committed, current)
    # The seat that just PLAYED, shown what it now holds. Only `play`: a pass
    # leaves the hand untouched, so a hand view after one is noise, and an
    # auto_pass was not the player acting at all.
    #
    # Without this the actor sees nothing after a slash command -- the ack is an
    # ephemeral reply in the channel they typed in, with no reach into their DM,
    # so their pre-play prompt stays the newest thing they can see, still
    # listing the cards they just played. Reported as an engine bug; the engine
    # was right and the feedback was missing.
    if committed.status == "active":
        views = views + _route_taxation_prompts(committed, command)
    if command.verb == "play":
        played_seat = command.args.get("seat")
        if played_seat is not None:
            views = views + pacing.notify_hand_after_acting(committed,
                                                            int(played_seat))
    if round_over or exchange_settled:
        views = views + _route_boundary_views(
            committed, round_over, settled_this_commit, exchange_settled)
    views = views + _route_marker_views(committed, command, flags)
    # Badges this commit earned, told to each earner and to nobody else, plus
    # any a forced pass earned inside the cascade above. Best-effort like every
    # other notice here, deliberately: the AWARD is atomic with the turn, and a
    # notice lost to a crash is recovered by the browse command rather than by an
    # outbox that would make this message more reliable than the turn prompt
    # beside it (D-030).
    achievement_views = _unlock_notices(committed, new_claims) + cascaded_unlocks
    views = views + achievement_views
    # C10: the public board follows every committed turn. It is the only
    # surface that shows shared table state, so req~ux.presentation~1's
    # "public channel game board updated in place" is unmet without it.
    # Delivery keeps it a single message via store.board_messages.
    views = views + (GameView(game_id=committed.game_id,
                              game_version=committed.version,
                              audience_id="channel", surface=Surface.BOARD),)
    return views, achievement_views


@dataclass(frozen=True)
class _RouteViewFlags:
    """The engine markers `route` reads, passed to `_route_views` together.

    Each is derived once in `route` from `result.announcements` (or the
    boundary outcome), and bundling them keeps the helper's signature one
    parameter rather than eight booleans a caller could transpose.
    """

    round_over: bool
    settled_this_commit: bool
    exchange_settled: bool
    declared_revolution: bool
    greater_revolution: bool
    auto_passed: bool
    seat_went_out: bool
    host_claimed: bool
    settings_changed: bool




def _route_boundary(record: GameRecord, command: GameCommand,
                    result: object, round_over: bool,
                    repo: Repository
                    ) -> tuple[GameRecord, tuple[AuditEvent, ...], bool]:
    """Decide the persisted status + state for an accepted command.

    # oft: impl -> req~dom.dalmuti4.round-lifecycle~1

    `start` is a two-step transition: apply_command marks the lobby
    "started" (no deal), then deal_new_game builds the round-one playable
    state with the injected random source (req~dom.dalmuti4.deal~1).
    `cancel` goes absorbing. A `round_over` outcome is the multi-round
    loop's boundary: at the round_limit the game completes and names the
    overall winner; otherwise advance_to_next_round deals the next round
    with role assignment and taxation, persisted "active". Everything else
    keeps its loaded status (join/leave stay 'lobby', play/pass stay
    'active').

    Returns `(new_record, extra_audits, settled_this_commit)`. The third
    value is True only when THIS commit's advance settled a taxation
    exchange — `deal_next_round` does not carry `taxation_result`
    forward, so a result present after an advance can only have been
    settled by this commit, which is what makes it safe to announce and
    what makes announcing on any other round_over commit a re-send of
    old news.
    """
    if command.verb == "start":
        playing_state = engine_game.deal_new_game(
            result.state, _rng_for(repo.config))
        return (replace(record, status="active", state=playing_state),
                (), False)
    if command.verb == "cancel":
        return replace(record, status="cancelled", state=result.state), (), False
    if not round_over:
        return replace(record, state=result.state), (), False

    round_number = int(result.state.get("round_number", 1) or 1)
    state_limit = result.state.get("round_limit")
    round_limit = int(state_limit) if state_limit is not None else None  # type: ignore[arg-type]
    # Defense-in-depth: a state that somehow reached a round boundary without
    # a `round_limit` (created games always stamp one) must still terminate
    # rather than advance forever, so a missing/None limit floors to
    # DEFAULT_ROUND_LIMIT before the >= comparison.
    effective_round_limit = (round_limit if round_limit is not None
                             else DEFAULT_ROUND_LIMIT)
    if round_number >= effective_round_limit:
        winner = _overall_winner(result.state)
        return (
            replace(record, status="complete", state=result.state),
            (AuditEvent("game.completed", record.game_id, command.actor_id,
                        "complete",
                        {"winner": winner or "", "round": str(round_number)}),),
            False)
    next_state = engine_game.advance_to_next_round(
        result.state, _rng_for(repo.config))
    audits = (AuditEvent(
        "game.round_advanced", record.game_id, command.actor_id, "advanced",
        {"round": str(int(next_state.get("round_number",  # type: ignore[arg-type]
                                         round_number + 1)))}),)
    return (replace(record, status="active", state=next_state),
            audits, bool(next_state.get("taxation_result")))




def _route_query(repo: Repository, command: GameCommand,
                 handler: HandlerSpec, record: GameRecord) -> Dispatch | None:
    """Answer the read-only verbs straight from the loaded record, or None.

    `status` (with its `[all]` shapes), `config`'s SHOW half, and every
    `_QUERY_VERBS` answer (rules, hand, pick) produce a private view or an
    ack WITHOUT `engine_game.apply_command` or `repo.commit_turn`:
    `commit_turn` is the only place a version gets bumped, a receipt gets
    written, or a turn deadline gets set — skipping it is what makes a query
    a query. The accepted-query audit is written directly, since there is no
    commit_turn transaction to carry it. Every postcondition of `route`'s
    query paths applies here unchanged; see that docstring.
    """
    if command.verb == "status":
        views, audit = _status_answer(repo, command, record)
        return Dispatch(command, handler, None, views, audit, record=record)

    if (command.verb == "config"
            and not command.args.get("text", "").split()):
        audit = (AuditEvent(_ACCEPTED_EVENT, record.game_id,
                            command.actor_id, "accepted",
                            {"verb": "config"}),)
        repo.write_audit(audit[0])
        return Dispatch(command, handler, None, (), audit, record=record)

    if command.verb in _QUERY_VERBS:
        surface = {
            "rules": Surface.RULES,
            "hand": Surface.HAND,
            "pick": Surface.TURN_PROMPT,
        }[command.verb]
        # `rules full` asks for the clause-by-clause digest instead of the
        # player-facing summary. Carried on the view's own `text`, which is
        # exactly what that field is for — words the emitter knows and a
        # generic per-surface renderer cannot derive from state. A mistyped
        # tail is refused in words, not silently downgraded to the summary
        # (D-019's consumption rule applies to queries too).
        rules_text = command.args.get("text", "").strip()
        if command.verb == "rules" and rules_text and rules_text != "full":
            # A terminal refusal is an auditable outcome like any other
            # denial — route's own postcondition — so the audit is written
            # here rather than left empty, the same write the read-only
            # denial path performs (external review v63, codex finding 2).
            audit = (AuditEvent("command.denied", record.game_id,
                                command.actor_id, "denied",
                                {"verb": "rules", "tail": rules_text}),)
            telemetry.audit(audit[0])
            repo.write_audit(audit[0])
            return Dispatch(command, handler,
                            f"rules takes [full] — {rules_text!r} is not a page",
                            (), audit, record=record)
        digest = (variants.render_digest(record.variant)
                  if command.verb == "rules" and rules_text == "full"
                  else None)
        view = GameView(game_id=record.game_id, game_version=record.version,
                        audience_id=command.actor_id, surface=surface,
                        text=digest)
        audit = (AuditEvent(_ACCEPTED_EVENT, record.game_id, command.actor_id,
                            "accepted", {"verb": command.verb}),)
        repo.write_audit(audit[0])
        return Dispatch(command, handler, None, (view,), audit, record=record)
    return None


def _route_create(repo: Repository, command: GameCommand,
                 handler: HandlerSpec, now: str) -> Dispatch:
    """Route the one verb with no existing record to load or authorize against.

    CREATE (ANY_CHANNEL_MEMBER) runs before load_by_channel and creates the
    game the rest of the verbs mutate: it validates the variant, enforces
    one-live-game-per-channel, resolves the workspace installation, and
    inserts a fresh version-1 lobby game (creator seated as host) as one
    atomic unit. Every postcondition of `route`'s create path applies here
    unchanged; see that docstring.
    """
    variant_id = command.args.get("variant", "great-dalmuti")
    try:
        variants.resolve(variant_id)
    except KeyError:
        denial = (f"unknown variant {variant_id!r}; supported: "
                  f"{', '.join(variants.supported_variants())}")
        audit = (AuditEvent(_REJECTED_EVENT, command.game_id,
                            command.actor_id, "rejected",
                            {"verb": "create", "variant": variant_id}),)
        return _refuse(repo, command, handler, denial, audit)

    if repo.load_by_channel(command.channel_id) is not None:
        # A concurrent duplicate delivery whose sibling created this very
        # game is caught by `_refuse`'s own accepted-receipt re-read. That
        # replay carries no `record`, unlike every refusal past
        # `_load_target_game`: the game read here is the one already
        # sitting in the channel, not the one this command names, and a
        # create's ack names no card and so reads none.
        audit = (AuditEvent(_REJECTED_EVENT, command.game_id,
                            command.actor_id, "rejected", {"verb": "create"}),)
        return _refuse(repo, command, handler,
                       "this channel already has a game", audit)

    workspace_id = command.args.get("workspace_id", "")
    installation_id = repo.resolve_installation(command.platform, workspace_id)
    if installation_id is None:
        audit = (AuditEvent(_REJECTED_EVENT, command.game_id,
                            command.actor_id, "rejected", {"verb": "create"}),)
        return _refuse(repo, command, handler,
                       "the app is not installed for this workspace", audit)

    # A finite round_limit is what makes the multi-round loop terminate, so
    # an absent, malformed, or non-positive value falls back to
    # DEFAULT_ROUND_LIMIT rather than to None (an unbounded game that would
    # never reach the game-over branch below). An explicit positive value is
    # honored verbatim, including one larger than the default.
    round_limit: int = DEFAULT_ROUND_LIMIT
    raw_limit = command.args.get("round_limit")
    if raw_limit is not None:
        try:
            parsed_limit = int(raw_limit)
        except (TypeError, ValueError):
            parsed_limit = DEFAULT_ROUND_LIMIT
        round_limit = parsed_limit if parsed_limit >= 1 else DEFAULT_ROUND_LIMIT

    # PRESENCE is the flag, so there is no value to mistype and no
    # "manual-pass=flase" that silently reads as off. The adapters set this
    # key only when the token appeared.
    manual_pass = command.args.get("manual_pass") is not None
    taxation_choice = command.args.get("taxation_choice") is not None
    lesser_roles = True if command.args.get("lesser_roles") is not None else None

    variant = Variant(variant_id)
    lobby_state = engine_game.open_new_lobby(
        command.channel_id, command.actor_id, variant, round_limit,
        manual_pass=manual_pass, taxation_choice=taxation_choice,
        lesser_roles=lesser_roles)
    game_id = uuid4().hex
    create_rng = _rng_for(repo.config)
    new_record = GameRecord(game_id, 1, variant, "lobby", lobby_state,
                            mint_game_code(repo, create_rng))
    receipt = EventReceipt(command.platform, command.event_id, game_id,
                           "created", "")
    created_audit = AuditEvent("game.created", game_id, command.actor_id,
                               "created", {"variant": variant_id})
    # A freshly opened lobby is `lobby_state="open"` from the first
    # instant it exists, so it is owed its expiry deadline immediately —
    # otherwise a lobby nobody ever joins or leaves never reaches route()'s
    # general commit path below, never gets a deadline at all, and
    # req~dom.dalmuti4.lobby~1's auto-cancel obstacle stays unreachable for
    # exactly the case it names (an abandoned, never-touched lobby).
    # `next_deadline` reads `new_record.state["lobby_state"] == "open"` and
    # derives `stall_due_at` from `config.lobby_expiry_days` and
    # `awaiting_seat` from `host_seat` (seat 0, the creator) the same way
    # it does for any other open lobby.
    initial_deadline = pacing.next_deadline(new_record, now, repo.config)
    try:
        new_record = _create_with_code(
            repo, new_record, installation_id, command.channel_id, receipt,
            (created_audit,), initial_deadline, create_rng)
    except GameExists:
        # The unique-index loser of a duplicate-create race is caught by
        # `_refuse`'s own accepted-receipt re-read.
        audit = (AuditEvent(_REJECTED_EVENT, game_id, command.actor_id,
                            "rejected", {"verb": "create"}),)
        return _refuse(repo, command, handler,
                       "this channel already has a game", audit)
    except Exception as exc:
        # Log + counter, deliberately NOT an audit: `repo.write_audit`
        # targets the datastore that just failed, so an audit here would
        # raise inside the handler in exactly the outage case it reports.
        # stdout works whether or not Postgres does.
        telemetry.log_event("create.failed", {
            "game_id": game_id, "actor_id": command.actor_id,
            "verb": "create", "error": f"{type(exc).__name__}: {exc}"})
        telemetry.increment("datastore_failures")
        return Dispatch(command, handler,
                        "a temporary problem prevented creating the game; "
                        "please try again", (), (), transient=True)
    telemetry.increment("games_created")
    return Dispatch(command, handler, None,
                    pacing.notify_game_created(new_record),
                    (created_audit,), game_code=new_record.game_code)


def route(command: GameCommand, now: str | None = None,
          cascade: bool = True) -> Dispatch:
    """Route one command end to end.

    `cascade` is the re-entrancy guard on auto-pass. The top-level call for a
    request owns the forced-pass loop; the synthetic passes it drives come back
    through here with `cascade=False` so exactly one loop is ever live per
    request. Without it the bound on that loop applies per recursion level and
    nothing bounds the depth.

    `now` is the wall clock a turn-advancing commit stamps its next pacing
    deadline against; it defaults to `_now_iso()` for the live HTTP path and is
    passed explicitly by the scheduler (the tick's clock) and by deterministic
    tests, so the deadline a turn writes is reproducible.

    Postcondition: `create` is a pre-load special path — there is no existing
    record to load or authorize against, so it validates the variant, enforces
    one-live-game-per-channel, resolves the workspace installation, and inserts
    a fresh version-1 lobby game (creator seated as host) as one atomic unit;
    every other verb loads the one live game first — the game the command NAMES
    (`args["game_id"]`, which only the typed `play` grammar supplies) when it
    names one, else the game its channel holds. Naming a game moves nothing but
    the lookup: the record comes back under the same live-status filter, and
    authorization, turn order and legality all run against it unchanged, so a
    forwarded game id buys its holder no standing it did not already have.
    Postcondition: loads the aggregate, applies the engine, and commits in one
    transaction; on a version conflict the command is refused with a
    "table has moved" denial and re-prompted, never merged
    (delegated to req~data.persistence~1).
    Postcondition: a command carrying a non-empty `game_id` that does not match
    the loaded record's is refused before authorization. Only the scheduler
    produces such a command (both adapters construct platform commands with an
    empty `game_id`), and it stamps the game the DEADLINE belonged to — which
    a failed best-effort `clear_deadline` can outlive, leaving a dead game's
    actor and seat pointed at whatever live game the channel holds now.
    Postcondition: a successful `start` deals the round-one hands with an
    injected random source (`_rng_for`) and persists the game as `active`; a
    successful `cancel` persists it as `cancelled`; join/leave stay `lobby` and
    play/pass stay `active`.
    Postcondition: an event id with an existing receipt replays the recorded
    outcome and applies nothing — an accepted outcome as the verb's
    confirmation, a refused one as a refusal. Terminal refusals consume the
    event id exactly as acceptances do (`_refuse`); only transient datastore
    failures (which must retry) and the read-only `_QUERY_VERBS` (which
    cannot mutate) sit outside the boundary.
    Postcondition: every denial and every rejected play emits an AuditEvent.
    """
    repo = _require_repository()
    handler = resolve_handler(command.verb)
    if now is None:
        now = _now_iso()
    answered = _route_preamble(command, repo, handler)
    if answered is not None:
        return answered

    # CREATE: the one verb with no existing record to load or authorize against
    # (ANY_CHANNEL_MEMBER). It runs before load_by_channel and creates the game
    # the rest of the verbs mutate.
    if command.verb == "create":
        return _route_create(repo, command, handler, now)

    loaded = _route_load_target(repo, command, handler)
    if isinstance(loaded, Dispatch):
        return loaded
    record, named_game_id, command = loaded
    guarded = _route_pre_apply_guards(repo, command, handler, record)
    if guarded is not None:
        return guarded

    # Read-only verbs (`status`, `config`'s SHOW half, the `_QUERY_VERBS`)
    # answer from the loaded record without apply or commit — the query
    # contract lives in `_route_query`.
    if _read_only_shape(command):
        answered = _route_query(repo, command, handler, record)
        if answered is not None:
            return answered

    applied = _route_apply(repo, command, handler, record)
    if isinstance(applied, Dispatch):
        return applied
    result, taxation, command = applied
    round_over, flags, exchange_settled = _route_read_markers(result, command)
    new_record, extra_audits, settled_this_commit = _route_boundary(
        record, command, result, round_over, repo)
    # The boundary's own marker — whether THIS commit settled an exchange —
    # rides with the flags the view assembly reads.
    flags = replace(flags, settled_this_commit=settled_this_commit)

    accepted_audit = AuditEvent(_ACCEPTED_EVENT, record.game_id,
                                command.actor_id, "accepted", {"verb": command.verb})
    audit_events = (accepted_audit,) + extra_audits
    writes_deadline, turn_deadline = _route_deadline(
        new_record, record, command, now, repo)
    hand_after_play, played, deltas = _route_turn_facts(
        record, new_record, command, result, round_over, flags,
        exchange_settled, settled_this_commit, now)
    committed_or_refused = _route_commit(
        repo, command, handler, record, new_record, audit_events,
        turn_deadline, played, deltas, round_over)
    if isinstance(committed_or_refused, Dispatch):
        return committed_or_refused
    committed, new_claims, actor_committed_version = committed_or_refused

    if not writes_deadline:
        # Round over / cancelled: no turn is awaited, so drop any prior deadline
        # so a later scan never treats an already-resolved game as stalled. A lost
        # clear is harmless (a stale deadline over a seatless or absorbing state
        # classifies as NONE), so this stays a best-effort post-commit call rather
        # than widening commit_turn's atomic surface.
        try:
            repo.clear_deadline(record.game_id)
        except Exception as exc:  # a failed clear must not fail an accepted turn
            telemetry.log_event("deadline.clear_failed", {
                "game_id": record.game_id,
                "error": f"{type(exc).__name__}: {exc}"})

    committed, cascaded_unlocks = _route_autopass_cascade(
        committed, command, named_game_id, repo, now, cascade=cascade)
    views, achievement_views = _route_views(committed, command, new_claims,
                                            cascaded_unlocks, flags)

    _route_telemetry(command)
    return Dispatch(command, handler, None, views, audit_events,
                    hand_after_play, taxation=taxation, record=committed,
                    achievement_views=achievement_views,
                    actor_committed_version=actor_committed_version)
