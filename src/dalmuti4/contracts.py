"""Data contracts crossing component boundaries.

One class per `ct.*` contract declared in decomposition/03_components.md, save
`ct.board-message`: the board slot is a stored row and lives with the SQL that
maintains it, in `store`. These are the only shapes permitted on a dependency
edge; a component that needs to hand another component something not described
here is a component-boundary defect, not a missing field.

A shape defined here is also how two components share a type without importing
each other — `Deadline` is written by `store` and derived by `pacing`, and
neither reaches for the other to name it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Variant(str, Enum):
    """The supported rule sets. Values are the identifiers players type."""

    GREAT_DALMUTI = "great-dalmuti"
    PRESIDENT = "president"


CONFIG_TOKEN_REF = "config:slack"  # nosec B105 - a source TAG, not a secret
"""The `bot_token_ref` of a row self-installed under the CONFIGURED Slack bot
token (`SLACK_BOT_TOKEN`). Shared rather than duplicated because the adapter
writes it, the seam reads it, and a second literal is a silent drift waiting to
make every v1 row unresolvable.

Not a credential, and deliberately not shaped like one: it is a TAG naming which
of two sources a row came from. The secret itself lives in
`installations.bot_token` and never appears in source."""

OAUTH_TOKEN_REF = "oauth:slack"  # nosec B105 - a source TAG, not a secret
"""The `bot_token_ref` of a row installed through OAuth. Its real token lives in
`installations.bot_token`, so the reference names the SOURCE and not the secret."""


@dataclass(frozen=True)
class InstallDecision:
    """ct.install-decision - what a verified request's lazy self-install may do.

    `installed` is True when the workspace already holds an installation of its
own (an OAuth row, typically), so there is nothing to write: a verified
request must never relabel a workspace's real token as a config-token install,
nor resurrect a tombstoned one by being typed into.

    `token_ref` is the reference to self-install under, or None when this
    deployment holds no token for this workspace and the caller must answer
    "install Dalmuti here" pointing at /slack/install. None is the whole safety
    property: a config token must never serve a foreign workspace, where Slack
    refuses it and nobody ever hears about the lost post.
    """

    installed: bool
    token_ref: str | None


class Audience(str, Enum):
    """Who may see an intent's payload.

    PUBLIC payloads are built from the public projection of game state only;
    PRIVATE payloads may carry hand contents and are addressed to exactly one
    player.
    """

    PUBLIC = "public"
    PRIVATE = "private"


class Surface(str, Enum):
    """The six rendered surfaces of req~ux.presentation~1."""

    BOARD = "board"
    HAND = "hand"
    TURN_PROMPT = "turn_prompt"
    RECAP = "recap"
    ANNOUNCEMENT = "announcement"
    RULES = "rules"


@dataclass(frozen=True)
class AppConfig:
    """ct.app-config - validated deployment configuration.

    Constructed once, in the composition root, from environment variables only.
    Invariant: every field is present and usable, or construction raised; there
    is no partially-configured AppConfig.
    """

    database_url: str
    port: int
    enabled_platforms: tuple[str, ...]
    reminder_interval_hours: int
    stall_threshold_hours: int
    lobby_expiry_days: int
    scheduler_tick_seconds: int
    # The taxation window's own pacing pair, faster than the turn pair above
    # and separate from it (D-029). A turn waits on one player choosing which
    # cards to spend; a window waits on several, each owing a card they
    # already hold, while nobody at the table can act. These two carry
    # defaults where the pair above does not, so the pair is additive over
    # every existing construction; `app.load_config` still names each
    # variable and its own fallback, which `test_gate_rt_config` holds to
    # these numbers.
    taxation_reminder_interval_hours: int = 4
    taxation_stall_threshold_hours: int = 24
    slack_signing_secret: str | None = None
    slack_bot_token: str | None = None
    # The OAuth client pair, for the multi-workspace install flow. Both unset is
    # a valid deployment (`/slack/install` answers 503 without them), so the boot
    # guard does not require them — the routes check the pair themselves
    # (req~rt.config~1: recognized-but-unusable refuses, a missing optional
    # feature does not).
    slack_client_id: str | None = None
    slack_client_secret: str | None = None
    # Two Mattermost credentials, because Mattermost has two and they are not
    # interchangeable: `mattermost_token` is the slash-command token that
    # authenticates requests coming IN (and is the HMAC key rendered buttons
    # are signed with), while `mattermost_bot_token` is a bot access token that
    # authorizes REST calls going OUT as `Authorization: Bearer`. One value
    # cannot be both — set only the slash token and every outbound post 401s;
    # set only the bot token and every inbound slash command 401s. Slack has
    # had this pair separate (`slack_signing_secret` / `slack_bot_token`) since
    # the beginning; this is the parity that had been missing.
    mattermost_token: str | None = None
    mattermost_bot_token: str | None = None
    mattermost_url: str | None = None
    # OUR OWN public base URL, deliberately not folded into `mattermost_url`:
    # that one is the Mattermost server we post to, this one is the host a
    # click comes back to, and they are different machines. Mattermost has no
    # server-wide callback setting — each rendered button carries its own
    # `integration.url` — so without this there is no address to put on a
    # button and no press ever reaches the app. The Slack OAuth redirect URI is
    # built from it for the same reason.
    public_base_url: str | None = None
    deterministic_seed: int | None = None


@dataclass(frozen=True)
class InboundRequest:
    """ct.inbound-request - one unverified HTTP request from a chat platform.

    Carries the raw body because signature verification must run over the exact
    bytes received, before any parsing.
    """

    platform: str
    headers: dict[str, str]
    body: bytes
    received_at: str


@dataclass(frozen=True)
class GameCommand:
    """ct.game-command - one authenticated, schema-valid player intention.

    `actor_id` is always taken from the authenticated payload, never from a
    user-supplied field (invariant enforced by req~sec.authn~1).
    `event_id` is the platform's event identifier, used as the idempotency key.
    """

    game_id: str
    channel_id: str
    actor_id: str
    verb: str
    args: dict[str, str]
    event_id: str
    platform: str
    expected_version: int | None = None
    """The game version the capability that produced this command was signed
    or measured for, or None when the producer carries no such claim.

    Two producers set it: the Mattermost action path (the signed `v` of a
    button that lives in a persistent DM and outlives the turn it was
    rendered for), and the scheduler's routed auto-actions
    (`pacing.auto_action_command` stamps the deadline's own version — the
    one the stall was measured against — so an auto-action racing a human
    commit is refused as stale instead of consuming the seat's fresh turn).
    None means "no freshness claim" and is never treated as version 0: a
    slash command names no version, Slack buttons carry none (D-026), and
    the route-internal no-legal-play cascade deliberately claims none
    because its commands derive from the version the triggering commit just
    created (D-022, defect 1)."""


@dataclass(frozen=True)
class GameRecord:
    """ct.game-record - the persisted Game aggregate at one version.

    Invariant: `version` is the version the state was read at; committing a
    mutation derived from this record succeeds only if the stored version is
    still `version` (req~data.persistence~1).
    """

    game_id: str
    version: int
    variant: Variant
    status: str
    state: dict[str, object]
    game_code: str | None = None
    """The game's short, sayable name (`gamecode`), or None.

    A second IDENTIFIER, never a second identity: `game_id` remains the key
    every write and every foreign key uses. This is what the turn prompt prints
    for a player to retype, because a `uuid4().hex` is not a thing a person can
    carry across to their keyboard.

    None for a game minted before codes existed, and for one whose mint gave up
    — a vanity code must never be able to fail a game's creation, so the hex id
    stays sufficient everywhere. Defaulted last, so no existing construction
    site changes."""


@dataclass(frozen=True)
class GameView:
    """ct.game-view - a request to render one surface for one audience.

    `text` lets the emitter hand the renderer surface-specific words it
    already knows and a generic per-surface renderer cannot derive from state
    alone (e.g. a host escalation naming the stalled seat, distinct from a
    round-end announcement). None (the default) means "derive the text from
    state the ordinary way" — every pre-existing emitter keeps doing exactly
    that, unchanged. Defaulted last, so no existing construction site changes.
    Invariant: when set, `text` must contain only publicly-projectable
    information — `render_view` (http_api.py) delivers it verbatim on any
    surface that supplies it, with no leak check of its own, so it is the
    only thing standing between an emitter and req~q.security~1 for a view
    carrying its own text.
    """

    game_id: str
    game_version: int
    audience_id: str
    surface: Surface
    text: str | None = None


@dataclass(frozen=True)
class ViewIntent:
    """ct.view-intent - a platform-neutral instruction to show something.

    Invariant: when `audience` is PUBLIC, `text` and `actions` are derived from
    the public projection of game state and contain no hidden card data
    (enforced by req~dom.dalmuti4.rendering~1).
    `game_version` lets an adapter discard a render that lost a race with a
    newer one.
    `message_ref` is the platform id of an already-posted message this intent
    should REPLACE rather than duplicate. None means "post a new one"; it is
    what makes the public board a single message updated in place
    (req~ux.presentation~1). Defaulted, so no non-board construction changes.
    `game_id` is defaulted last for the same reason `message_ref` is: no
    existing construction site changes. It is what a Mattermost action
    button's signed context is keyed on for the action idempotency key
    (`adapters.mattermost._derive_action_event_id`) instead of `channel_id`.
    A CHANNEL can host a SEQUENCE of games -- a rematch restarts at
    `game_version = 1` -- so keying on `(action_id, channel_id, recipient_id,
    game_version)` alone let a rematch's first `pass` collide with the
    previous game's receipt: same button, same channel, same player, same
    early version. `game_id` is minted fresh (`uuid4().hex`, `commands.
    route`) for every game, so it is unique across that sequence where the
    channel is not.
    """

    kind: str
    audience: Audience
    channel_id: str
    recipient_id: str | None
    text: str
    actions: tuple[str, ...]
    game_version: int
    message_ref: str | None = None
    game_id: str = ""
    variant: Variant | None = None
    """The variant this intent's ranks belong to, for LABELLING its controls.

    An adapter renders each action token's button text through
    `presentation.action_label`, and what a rank is CALLED is variant-specific:
    President numbers its ranks 3..15 as an encoding of 3-10/J/Q/K/A/2, so a
    button labelled from the token alone offered "Play 2×rank 12" for a pair of
    Queens. The token itself stays INTERNAL — it is the wire contract the
    parsers read back — so only the label consults this.

    None means "render ranks as their numbers", which is Great Dalmuti's own
    rendering and therefore byte-identical for every existing caller. Defaulted
    last, so no construction site changes."""


@dataclass(frozen=True)
class PlayProposal:
    """ct.play-proposal - a proposed set of cards, before validation.

    Cards are named as a rank plus a count plus a wild count, never as card
    instances (req~data.model~1).
    """

    variant: Variant
    seat_index: int
    rank: int
    count: int
    wilds: int


@dataclass(frozen=True)
class Deadline:
    """ct.deadline - an absolute time by which a game expects an action.

    Absolute rather than relative so a tick missed during a restart still fires
    (req~dom.dalmuti4.scheduler~1's catch-up policy).

    `awaiting_seat` is THE SEAT THE GAME IS WAITING ON — not, more narrowly, the
    seat whose turn it is. Three shapes satisfy that, and all are real states
    this build persists:
      - the seat holding the turn (`state["current_seat"]`), the ordinary case;
      - while GD-025a's revolution declaration window is open, the seat owed the
        declaration — a round paused at the window has NO current seat, so
        nothing else could name who is being waited on;
      - an OPEN lobby's host seat (`state["host_seat"]`) — the lobby awaits the
        host's `start` or `cancel`, and its expiry clock is what makes an
        abandoned lobby recoverable at all.
    That widening was deliberate (see `pacing.next_deadline`, which derives it,
    and `commands.route`, which decides when a deadline is owed at all). The
    narrower reading is what left an unanswered window with no deadline, hence no
    tick, hence no resolution. `None` means "no SINGLE seat is awaited", which is
    not the same as "nothing is awaited" — two persisted shapes carry None and
    are ACTED on, each from a branch deliberately above
    `pacing.classify_due_action`'s null-seat guard: a `taxation-choice` window's
    deadline, while several seats owe picks (TAXATION_DEFAULT at the threshold,
    and `_send_reminder` re-issues each owing seat's private picker — D-023,
    D-027); and a HOSTLESS open lobby's, after the host `leave`s (EXPIRE_LOBBY at
    the threshold — the auto-cancel is exactly what that lobby awaits, and a
    lobby's reminder clock equals its expiry clock, so the single-seat sink is
    never asked). Only a None outside both shapes reaches the guard, which
    returns NONE and delivers nothing. The branch ordering these carve-outs rest
    on is load-bearing; see the classifier's own comments before moving anything.

    What the widening does NOT change: a reminder still nudges exactly the seat
    named here, and for a paused round that is correct AND leak-safe — the nudge
    is a `Surface.TURN_PROMPT`, which `presentation.audience_of` forces PRIVATE,
    and which `http_api.render_view` renders as the DECLARATION prompt while the
    window is open rather than as plays that do not exist yet.
    """

    game_id: str
    game_version: int
    awaiting_seat: int | None
    reminder_due_at: str
    stall_due_at: str
    reminders_sent: int


@dataclass(frozen=True)
class PlayerStatsDelta:
    """ct.player-stats-delta - one player's counter movements from one commit.

    Three kinds because the three merge differently under the row lock, and a
    single dict could not say which was meant: `adds` accumulate, `maxes` keep
    the greater of the stored and the offered value, and `events` describe a
    RUN rather than a total — a streak that extends or breaks, which only
    `achievements.apply_delta` can turn into the pair of counters it moves.

    One delta per player per commit: the claim fold takes one row lock per
    delta in player order, so two deltas naming one player would take the same
    lock twice.
    Invariant: every value is an integer count. Nothing here carries a card, a
    hand, or a display name, so a stats row can never become a disclosure
    surface (req~q.security~1).
    """

    player_id: str
    adds: dict[str, int] = field(default_factory=dict)
    maxes: dict[str, int] = field(default_factory=dict)
    events: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class AchievementRow:
    """ct.achievement-row - one badge's status for one player, ready to render.

    The evaluated shape `achievements.evaluate` produces and every reader of a
    badge page consumes. Typed rather than a bare mapping because it crosses a
    seam in both directions — `http` asks `achievements` for it and hands it to
    `presentation` — and a renderer reaching for a key the evaluator stopped
    writing must fail at the seam rather than print a blank.

    Invariant: a LOCKED SECRET carries its hint and no other prose. `name`,
    `emoji` and `description` come back empty for one, so a row handed to any
    reader cannot leak a solution its holder has not earned. The blanking is
    enforced by `achievements.evaluate` (req~q.security~1) rather than by any
    renderer, and earning the badge is what fills the three in.
    """

    key: str
    name: str
    emoji: str
    description: str
    category: str
    secret: bool
    hint: str
    earned: bool
    current: float
    goal: float
    progress_label: str


@dataclass(frozen=True)
class AuditEvent:
    """ct.audit-event - a security or integrity event for the audit log.

    Invariant: no field of this record carries hand contents or secrets
    (enforced by req~sec.errors-logging~1).
    """

    event: str
    game_id: str
    actor_id: str
    outcome: str
    detail: dict[str, str] = field(default_factory=dict)
