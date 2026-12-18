"""Persistence: the Game aggregate in PostgreSQL, with optimistic locking.

# oft: impl -> req~data.model~1
# oft: impl -> req~data.persistence~1
# oft: impl -> req~data.migration~1
# oft: impl -> req~data.privacy~1
# oft: impl -> req~dom.dalmuti4.repository~1
# oft: impl -> req~dom.dalmuti4.achievements~1
# oft: impl -> req~rt.backing-services~1
# oft: impl -> req~rt.processes-stateless~1
# oft: impl -> req~rt.dev-prod-parity~1

Shape: crud-entity. The Game is the aggregate root and the unit of concurrency
control: everything mutable hangs off it, so one version column guards the
whole mutation.

Concurrency model: the app serves through `http.server.ThreadingHTTPServer`, so
each request runs on its own thread. A single shared connection is not
thread-safe, so this port holds a `psycopg_pool.ConnectionPool` and checks out a
connection per operation via `with self.pool.connection() as conn:`. Pool
connections are autocommit=True, so a read is a bare `execute` (no explicit
transaction) and every write wraps its statements in `with conn.transaction():`.
psycopg / psycopg_pool live only in this module — the engine and every other
layer stay driver-free.

One pure module is called from inside a transaction rather than merely written
to: `commit_turn_with_stats` folds a turn's badge statistics by handing each
player's stored row to `achievements.apply_delta` and `achievements.evaluate`
while holding that row's lock. That is why `achievements` may import nothing
but its contracts and the engine's rank constants — anything that could block
in there would block under the lock. That fold is the one write here nested in a
SAVEPOINT rather than sharing its transaction outright: badges may not be able to
refuse the turn that earned them.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import psycopg
import psycopg_pool
from psycopg.types.json import Jsonb

from . import achievements, telemetry
from .contracts import (
    AppConfig,
    AuditEvent,
    Deadline,
    GameRecord,
    PlayerStatsDelta,
    Variant,
)

_POOL_MAX_SIZE = 10
"""Upper bound on pooled connections. Small on purpose: enough to serve the
threading server's concurrent requests without over-provisioning the database
(req~ops.cost~1); the process is otherwise stateless (req~rt.processes-stateless~1)."""

_CONNECT_TIMEOUT_SECONDS = 10.0
"""How long `connect` waits for the pool to establish its first connection
before declaring the configured URL unusable and refusing to start."""

_POOL_CHECKOUT_TIMEOUT_SECONDS = 2.0
"""How long ANY checkout waits for a free pooled connection before raising.

The platform ack window is ~3s, and the request path checks out the
repository BEFORE the ack is written, so a checkout that could wait out the
pool's ~30s library default would hold a handler slot and miss the ack. A
timeout raise flows into the existing transient-fault handling — the player
is told the problem is temporary and can retry."""

REDACTED_DSN = "[redacted DSN]"
"""What replaces a connection string quoted back by a driver error."""

_CREDENTIALS_IN_URL = re.compile(r"://[^/\s@]*:[^/\s@]*@")
"""`scheme://user:password@` inside any URL-shaped run of text."""


def redact_dsn(message: str, dsn: str) -> str:
    """Strip the connection string, and any credentials inside it, from a
    driver error before it is raised or logged.

    A boot failure's message goes straight to the deploy log, which is retained
    and widely readable — so a driver that quotes the conninfo it was handed
    publishes DATABASE_URL's password there (req~sec.errors-logging~1).

    Deliberately NOT done by routing the message through `telemetry.scrub`,
    which is what the review proposed: `scrub` matches KEY NAMES against
    `_SECRET_KEYS`, and the key here is `"error"`, so it would pass the value
    through untouched. Verified — it is a no-op on this shape.

    Two passes, because either can fire without the other: the exact configured
    DSN (a driver echoing it verbatim), then any residual `user:password@` in
    URL-shaped text (a driver that reformatted it, or a second connection
    string in the same message).
    """
    cleaned = message.replace(dsn, REDACTED_DSN) if dsn else message
    return _CREDENTIALS_IN_URL.sub("://[redacted]@", cleaned)


@dataclass(frozen=True)
class Installation:
    """An authorized workspace or server the bot serves.

    `bot_token` is the real per-workspace Slack token obtained through OAuth,
    and NULL for every row that predates it (a v1 self-install, or a Mattermost
    server, which has no per-workspace token at all). `bot_token_ref` keeps its
    v1 meaning — which config an un-tokened row was installed under — so a row
    holding a real token keeps naming itself (`oauth:slack`) instead of
    overloading the reference with the secret.

    PLAINTEXT, deliberately. The game data already lives in this Postgres, so a
    dump now yields live per-workspace credentials — a genuinely new exposure
    class. The mitigation is operational: the database is not internet-
    reachable, backups are the existing restic set, and `pgcrypto` can be
    layered on later without a schema change. Recorded here rather than
    re-decided per reader.

    `is_active` FALSE is a tombstone: Slack called the token dead
    (`invalid_auth` / `account_inactive` / `token_revoked`), so the scheduler
    skips this workspace's games instead of retrying into a workspace that
    uninstalled the app. The row stays because the games it owns key on it.
    """

    installation_id: str
    platform: str
    workspace_id: str
    bot_token_ref: str
    installed_at: str
    bot_token: str | None = None
    bot_user_id: str | None = None
    is_active: bool = True


@dataclass(frozen=True)
class Game:
    """The aggregate root: one game in one channel.

    Invariant: `version` increments by exactly one per committed mutation and
    is the only concurrency control in the system.
    """

    game_id: str
    installation_id: str
    channel_id: str
    variant: Variant
    status: str
    version: int
    round_limit: int | None
    created_at: str


@dataclass(frozen=True)
class Seat:
    """A player's place in one game.

    Distinct from a global player record because one person may hold seats in
    several concurrent games.
    """

    game_id: str
    seat_index: int
    player_id: str
    display_name: str
    role_name: str | None
    is_host: bool


@dataclass(frozen=True)
class Round:
    """One deal-to-exhaustion cycle within a game."""

    game_id: str
    round_number: int
    state: str
    finish_order: tuple[int, ...]
    taxation_done: bool


@dataclass(frozen=True)
class Hand:
    """The private cards held by one seat in one round.

    Invariant: read only on behalf of the owning player; never serialized into
    a public intent or a log record (delegated to req~q.security~1).
    """

    game_id: str
    round_number: int
    seat_index: int
    cards: dict[int, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Trick:
    """The current pile and pass state within a round."""

    game_id: str
    round_number: int
    trick_number: int
    pile_rank: int | None
    pile_count: int
    consecutive_passes: int
    last_seat_to_play: int | None


@dataclass(frozen=True)
class Play:
    """An immutable record of one action, append-only for dispute resolution."""

    game_id: str
    round_number: int
    sequence: int
    seat_index: int
    action: str
    rank: int | None
    count: int
    played_at: str
    wilds: int = 0
    """Wild cards spent alongside the naturals, kept APART from `count`.

    The engine folds them together into the pile (`engine.trick.apply_play`),
    and the renderers fold them for display so one table never shows two card
    counts — but "four nines and a Jester" and "five nines" are different
    events, and this is the append-only dispute record. Defaulted last, so no
    existing construction site changes; a row read back from a database
    predating the column reports 0, which is what those rows have always
    rendered as."""


@dataclass(frozen=True)
class EventReceipt:
    """A processed platform event and the outcome it produced.

    Invariant: the primary key is (platform, event_id); its presence is what
    makes redelivery idempotent rather than duplicative.
    """

    platform: str
    event_id: str
    game_id: str
    outcome: str
    processed_at: str


@dataclass(frozen=True)
class BoardMessage:
    """The public board's platform message id and the version it last showed.

    Invariant: one row per game (the PK is game_id), so the board is a single
    message updated in place rather than one post per turn.
    """

    game_id: str
    channel_id: str
    message_ref: str
    game_version: int


@dataclass(frozen=True)
class PromptMessage:
    """One player's current DM turn-prompt: its platform message id, the text
    it showed, and the game version it was rendered for.

    Invariant: one row per (game, player). A typed play/pass/tax rewrites
    this prompt in place with the outcome appended, so the DM keeps a durable
    record of the turn exactly as a button press does (the button path
    rewrites via the interaction response; a typed command has no message
    binding of its own). `text` is stored so the rewrite appends to the
    prompt's own words without a second platform call to re-read the post.
    """

    game_id: str
    player_id: str
    message_ref: str
    game_version: int
    text: str
    delivered_at: float
    """The delivery's ordering stamp, in epoch seconds — the intra-version
    tiebreak.

    The platform SERVER's own timestamp for the delivered post when the
    reply carries one (Mattermost `create_at` divided down from ms, Slack
    `ts`), else the capturing process's wall clock at delivery completion.
    Same-version prompts are identical in content but distinct posts, and
    two can race (a `status` re-send against a reminder); the row must name
    the one the player saw LAST, which the version alone cannot say.
    """


class VersionConflict(Exception):
    """Raised when a commit's expected version is no longer the stored one."""


class GameCodeTaken(RuntimeError):
    """Raised when another LIVE game already holds the short code being minted.

    Backed by the partial unique index `one_live_game_code` (migration 0006).
    `commands.mint_game_code` checks for a free code BEFORE inserting, but that
    check cannot see a creation racing it, so this is the backstop: the loser
    of the race is told loudly and its retry loop mints again, which is the
    only reason two games can never share a name.

    Distinct from `GameExists` because the two mean opposite things to route:
    a duplicate game is a refusal to show the player, a duplicate code is a
    retry they must never hear about.
    """


class GameExists(RuntimeError):
    """Raised when a channel already holds a live (lobby or active) game.

    Backed by the partial unique index `one_live_game_per_channel`
    (migration 0002): `create_game` catches the resulting
    `psycopg.errors.UniqueViolation` specifically (not any exception) and
    raises this instead, so route() can map it to a user denial while a
    genuinely transient datastore fault still surfaces as itself.
    """


def _play_from_row(row: Sequence[object]) -> "Play":
    """Build a Play from a `plays` row shaped (game_id, round_number, sequence,
    seat_index, action, rank, count, wilds, played_at), shared by both read
    paths so they cannot disagree about the column order."""
    return Play(
        game_id=str(row[0]), round_number=int(row[1]), sequence=int(row[2]),
        seat_index=int(row[3]), action=str(row[4]),
        rank=None if row[5] is None else int(row[5]),
        count=int(row[6]), wilds=0 if row[7] is None else int(row[7]),
        played_at=str(row[8]),
    )


def _record_from_row(row: Sequence[object]) -> GameRecord:
    """Build a GameRecord from a `games` row shaped (game_id, version, variant,
    status, state), shared by every read path that returns one."""
    return GameRecord(
        game_id=row[0], version=row[1], variant=Variant(row[2]),
        status=row[3], state=row[4],
        game_code=None if len(row) < 6 or row[5] is None else str(row[5]),
    )


class Repository:
    """The persistence port. Constructed once, in the composition root.

    Thread-safe: every public method checks a connection out of the pool for the
    duration of one operation and returns it, so concurrent request threads never
    share a connection. The SQL for each operation lives once, in a
    `_<op>_sql(conn, ...)` helper that takes an already-checked-out connection;
    the standalone public method opens a connection (and, for writes, a
    transaction) around that helper, and `commit_turn` reuses the same helpers to
    fold several writes into one atomic transaction.
    """

    def __init__(self, config: AppConfig) -> None:
        """Hold configuration; open no pool until `connect` is called.

        Wired at Phase 5 so the composition root can construct this object and
        boot; the operational methods below are all implemented, invoked once
        `connect` has opened the pool.
        """
        self.config = config
        self.pool: psycopg_pool.ConnectionPool | None = None

    def connect(self) -> None:
        """Open the connection pool against the configured database.

        The pool hands out autocommit=True connections, so reads need no
        transaction and writes use an explicit `with conn.transaction():`.
        Postcondition: raises naming the configured value when the URL is
        unusable — including a well-formed URL whose driver is not installed or
        whose host never answers, which counts as unusable and must never fall
        back silently (delegated to req~rt.config~1). Waits for the pool to
        establish one connection so an unusable URL fails fast here rather than
        surfacing later on the first request.
        Postcondition: the raised message never carries the DSN or the
        credentials inside it. A driver error can quote the connection string
        it was handed, and this message is what a boot failure prints to the
        deploy log — where it is retained and widely readable
        (req~sec.errors-logging~1).
        """
        try:
            self.pool = psycopg_pool.ConnectionPool(
                self.config.database_url,
                min_size=1,
                max_size=_POOL_MAX_SIZE,
                open=True,
                kwargs={"autocommit": True},
            )
            self.pool.wait(timeout=_CONNECT_TIMEOUT_SECONDS)
        except Exception as exc:
            if self.pool is not None:
                self.pool.close()
                self.pool = None
            raise RuntimeError(
                "DATABASE_URL is unusable: "
                f"{type(exc).__name__}: "
                f"{redact_dsn(str(exc), self.config.database_url)}"
            ) from exc

    def close(self) -> None:
        """Close the pool. Idempotent, so shutdown may call it unconditionally."""
        if self.pool is not None:
            self.pool.close()
            self.pool = None

    @contextmanager
    def connection(self) -> Iterator[psycopg.Connection]:
        """Check one autocommit connection out of the pool for the block's
        duration, returning it on exit. Used by tests and seed helpers that need
        raw SQL access; every operational method checks out its own connection
        the same way."""
        # Reaching here before connect() is a programmer error, not a runtime
        # condition to handle: every operational path opens the pool during
        # construction, so there is no recovery to write.
        assert self.pool is not None  # nosec B101
        # Every checkout that can delay a platform ack is bounded by a
        # code-owned deadline inside the platform's ack window.
        with self.pool.connection(
                timeout=_POOL_CHECKOUT_TIMEOUT_SECONDS) as conn:
            yield conn

    def is_ready(self) -> bool:
        """Whether the datastore answers, for the health endpoint.

        Postcondition: False makes the composition root report not-ready rather
        than serve a health check it cannot honour.
        Postcondition: returns promptly on an outage — the checkout rides the
        same 2s bound every checkout carries
        (`_POOL_CHECKOUT_TIMEOUT_SECONDS`), so /healthz never hangs on a
        stalled pool.
        """
        if self.pool is None:
            return False
        try:
            with self.pool.connection(
                    timeout=_POOL_CHECKOUT_TIMEOUT_SECONDS) as conn:
                conn.execute("SELECT 1")
            return True
        except Exception:
            return False

    def truncate_all(self) -> None:
        """Empty every data table. Test support only.

        The list is hardcoded, so a new table missing from it does not fail —
        it silently leaks rows into the next postgres-lane test.
        """
        with self.connection() as conn:
            conn.execute(
                "TRUNCATE audit_log, board_messages, deadlines, event_receipts, "
                "plays, player_achievements, player_stats, games, "
                "installations, prompt_messages, slack_oauth_states "
                "RESTART IDENTITY CASCADE"
            )

    def load_game(self, game_id: str) -> GameRecord:
        """Read the aggregate at its current version.

        Postcondition: the returned `version` is what a later commit must
        match; nothing is cached in process memory between requests
        (delegated to req~rt.processes-stateless~1).
        """
        with self.connection() as conn:
            return self._load_game_sql(conn, game_id)

    def _load_game_sql(self, conn: psycopg.Connection, game_id: str) -> GameRecord:
        row = conn.execute(
            "SELECT game_id, version, variant, status, state, game_code "
            "FROM games WHERE game_id = %s",
            (game_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"no game {game_id!r}")
        return _record_from_row(row)

    def load_by_channel(self, channel_id: str) -> GameRecord | None:
        """The one LIVE game (lobby or active) in a channel, or None.

        Postcondition: at most one live game per channel is ever returned; the
        partial unique index `one_live_game_per_channel` (migration 0002)
        guarantees this, so a lobby game is loadable for join/leave/start/
        cancel the same way an active game is loadable for play/pass.

        The bare channel id is the whole key — no installation or workspace
        qualifier — which is sound only while channel ids are unique across
        the deployment. D-025 ratifies that assumption (Slack ids are globally
        unique; Mattermost ids are unique per server, and a deployment holds
        one server) and names the change that would break it: a second
        same-platform credential set requires installation-scoped identity
        end to end BEFORE launch.
        """
        with self.connection() as conn:
            return self._load_by_channel_sql(conn, channel_id)

    def _load_by_channel_sql(self, conn: psycopg.Connection,
                             channel_id: str) -> GameRecord | None:
        row = conn.execute(
            "SELECT game_id, version, variant, status, state, game_code "
            "FROM games WHERE channel_id = %s AND status IN ('lobby', 'active')",
            (channel_id,),
        ).fetchone()
        if row is None:
            return None
        return _record_from_row(row)

    def load_live_game(self, token: str,
                       installation_id: str | None = None) -> GameRecord | None:
        """The LIVE game a token names — its short code or its hex id — or None.

        `installation_id` scopes a player-supplied token to the authenticated
        workspace's installation. None keeps the one global reader: game-code
        minting checks the deployment-wide live namespace before INSERT, whose
        unique index is the actual guarantee. A typed command always supplies
        the installation — a code is an identifier, never a capability.

        The by-name sibling of `load_by_channel`, carrying that method's status
        predicate verbatim so a game reachable one way is reachable the other
        and no more. `commands.route` resolves a command that NAMES its game
        through here — `/dalmuti play <rank> <count> [wilds] <token>`, typed in
        the private DM its turn prompt lives in, where resolving by channel
        finds nothing.

        BOTH forms, in one read. A code is matched case-insensitively (players
        retype them from a DM, and phone keyboards capitalize) and wins the
        ordering, though the precedence is belt and braces: a code is a word
        plus three digits and an id is 32 hex characters, so no token can match
        both. The hex id keeps resolving forever because every prompt this
        build replaces printed one into DM history.

        `load_game` is the wrong read for this path: it answers for a cancelled
        or completed game too, so a token outliving its game would reopen it to
        plays the channel route has already stopped accepting — and would hold
        a code the namespace has already released.
        """
        with self.connection() as conn:
            return self._load_live_game_sql(conn, token, installation_id)

    def _load_live_game_sql(self, conn: psycopg.Connection,
                            token: str,
                            installation_id: str | None = None,
                            ) -> GameRecord | None:
        lowered = token.strip().lower()
        if installation_id is None:
            row = conn.execute(
                "SELECT game_id, version, variant, status, state, game_code "
                "FROM games WHERE status IN ('lobby', 'active') "
                "AND (game_code = %s OR game_id = %s) "
                "ORDER BY (game_code = %s) DESC LIMIT 1",
                (lowered, token, lowered),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT game_id, version, variant, status, state, game_code "
                "FROM games WHERE installation_id = %s "
                "AND status IN ('lobby', 'active') "
                "AND (game_code = %s OR game_id = %s) "
                "ORDER BY (game_code = %s) DESC LIMIT 1",
                (installation_id, lowered, token, lowered),
            ).fetchone()
        if row is None:
            return None
        return _record_from_row(row)

    def resolve_installation(self, platform: str,
                             workspace_id: str) -> str | None:
        """The installation_id for a (platform, workspace_id) pair, or None.

        Postcondition: a hit means the installation is already known and its
        id may be used as a foreign key (e.g. by `create_game`); None means
        route() must resolve/create the installation before a game can be
        created in this workspace.
        """
        with self.connection() as conn:
            return self._resolve_installation_sql(conn, platform, workspace_id)

    def _resolve_installation_sql(self, conn: psycopg.Connection, platform: str,
                                  workspace_id: str) -> str | None:
        row = conn.execute(
            "SELECT installation_id FROM installations "
            "WHERE platform = %s AND workspace_id = %s",
            (platform, workspace_id),
        ).fetchone()
        return row[0] if row is not None else None

    def upsert_installation(self, platform: str, workspace_id: str,
                            bot_token_ref: str) -> str:
        """Ensure an installations row exists for (platform, workspace_id).

        Lazy self-install: a real deployment seeds no installations row (tests
        do), so this is how a verified request's workspace becomes an
        installation `create` can resolve. A valid platform signature proves the
        event is from the app's configured workspace(s), so self-installing with
        the config token reference is correct for single-app v1; per-workspace
        OAuth (a distinct per-workspace `bot_token_ref`) is a follow-up.
        Postcondition: idempotent — a second call with the same pair inserts no
        duplicate row (the UNIQUE (platform, workspace_id) from migration 0003 is
        the ON CONFLICT target) and returns the same installation_id
        (deterministic `f"{platform}:{workspace_id}"` for a fresh insert, or the
        already-stored id for a pre-seeded row). Checks out a pooled connection
        and wraps the write in `with conn.transaction():`, committing standalone.
        """
        with self.connection() as conn, conn.transaction():
            return self._upsert_installation_sql(
                conn, platform, workspace_id, bot_token_ref)

    def _upsert_installation_sql(self, conn: psycopg.Connection, platform: str,
                                 workspace_id: str, bot_token_ref: str) -> str:
        installation_id = f"{platform}:{workspace_id}"
        # DO UPDATE (not DO NOTHING) so RETURNING always yields the stored
        # installation_id — on a conflict DO NOTHING would return no row. The
        # update is a harmless no-op refresh of the token reference; it never
        # rewrites the primary key, so a pre-seeded row keeps its own id.
        #
        # The reference refresh is SKIPPED for a row that already holds a real
        # per-workspace token: that row was installed through OAuth and keeps
        # naming OAuth as its source, so a later verified request from the same
        # workspace (the lazy self-install runs on every command) cannot relabel
        # it as a config-token install. A row with no token — every v1 row, every
        # Mattermost row — refreshes exactly as it always did.
        row = conn.execute(
            "INSERT INTO installations "
            "(installation_id, platform, workspace_id, bot_token_ref) "
            "VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (platform, workspace_id) DO UPDATE "
            "SET bot_token_ref = CASE WHEN installations.bot_token IS NULL "
            "THEN EXCLUDED.bot_token_ref "
            "ELSE installations.bot_token_ref END "
            "RETURNING installation_id",
            (installation_id, platform, workspace_id, bot_token_ref),
        ).fetchone()
        return row[0] if row is not None else installation_id

    def load_installation(self, installation_id: str) -> Installation | None:
        """One installation row by id, or None."""
        with self.connection() as conn:
            return self._load_installation_sql(conn, installation_id)

    def _load_installation_sql(self, conn: psycopg.Connection,
                               installation_id: str) -> Installation | None:
        row = conn.execute(
            "SELECT installation_id, platform, workspace_id, bot_token_ref, "
            "to_char(installed_at AT TIME ZONE 'UTC', '"
            "YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'), bot_token, bot_user_id, "
            "is_active FROM installations WHERE installation_id = %s",
            (installation_id,),
        ).fetchone()
        return None if row is None else Installation(*row)

    def installation_of_game(self, game_id: str) -> Installation | None:
        """The installation a game belongs to, or None.

        The scheduler holds a game and needs its workspace's token; the game row
        is where that identity already lives, so no per-game token column and no
        second lookup key is introduced. One query, so the token seam costs one
        checkout per delivery rather than two.
        """
        with self.connection() as conn:
            row = conn.execute(
                "SELECT i.installation_id FROM games g "
                "JOIN installations i ON i.installation_id = g.installation_id "
                "WHERE g.game_id = %s", (game_id,),
            ).fetchone()
            if row is None:
                return None
            return self._load_installation_sql(conn, str(row[0]))

    def find_slack_installation(self, workspace_id: str) -> Installation | None:
        """The LIVE Slack installation for a workspace, or None.

        None covers three shapes a caller must not act on: no row at all, a
        row with no token of its own, and a tombstoned row.
        """
        with self.connection() as conn:
            row = conn.execute(
                "SELECT installation_id FROM installations "
                "WHERE platform = 'slack' AND workspace_id = %s "
                "AND is_active AND bot_token IS NOT NULL", (workspace_id,),
            ).fetchone()
            if row is None:
                return None
            return self._load_installation_sql(conn, str(row[0]))

    def deactivate_slack_workspace(self, workspace_id: str) -> int:
        """Tombstone a workspace's Slack installation. Returns rows changed."""
        with self.connection() as conn, conn.transaction():
            cur = conn.execute(
                "UPDATE installations SET is_active = FALSE "
                "WHERE platform = 'slack' AND workspace_id = %s",
                (workspace_id,))
            return cur.rowcount

    def save_slack_installation(self, workspace_id: str, bot_token: str,
                                bot_user_id: str | None) -> str:
        """Persist a workspace's OAuth token, replacing any previous one.

        Postcondition: a REINSTALL overwrites the stored token in place (the
        UNIQUE (platform, workspace_id) is the ON CONFLICT target) and clears
        any tombstone, and returns the installation_id the games key on.
        """
        with self.connection() as conn, conn.transaction():
            row = conn.execute(
                "INSERT INTO installations (installation_id, platform, "
                "workspace_id, bot_token_ref, bot_token, bot_user_id, "
                "is_active) VALUES (%s, 'slack', %s, %s, %s, %s, TRUE) "
                "ON CONFLICT (platform, workspace_id) DO UPDATE SET "
                "bot_token = EXCLUDED.bot_token, "
                "bot_user_id = EXCLUDED.bot_user_id, "
                "bot_token_ref = EXCLUDED.bot_token_ref, "
                "is_active = TRUE "
                "RETURNING installation_id",
                (f"slack:{workspace_id}", workspace_id, "oauth:slack",
                 bot_token, bot_user_id),
            ).fetchone()
        return str(row[0]) if row is not None else f"slack:{workspace_id}"

    def deactivate_slack_token(self, bot_token: str) -> int:
        """Tombstone whichever installation holds a token Slack called dead.

        Postcondition: returns the number of rows tombstoned (0 or 1 in
        practice) so a caller can tell an unknown token from a real
        deactivation.
        """
        with self.connection() as conn, conn.transaction():
            cur = conn.execute(
                "UPDATE installations SET is_active = FALSE "
                "WHERE bot_token = %s", (bot_token,))
            return cur.rowcount

    def issue_slack_oauth_state(self, state: str, ttl_seconds: int) -> None:
        """Record a minted OAuth state, sweeping aged rows on the way.

        The sweep rides this statement pair so the table needs no cron and is
        capped at (install rate x ttl) rows: unbounded growth from an
        unauthenticated route is what this closes.
        """
        with self.connection() as conn, conn.transaction():
            # The interval is a BOUND PARAMETER, not interpolated text
            # (`now() - make_interval(secs => %s)`): the value is an int today,
            # but a query string built by concatenation is the shape review has
            # to re-verify every time it changes. This is the same statement,
            # with nothing left to verify.
            conn.execute(
                "DELETE FROM slack_oauth_states WHERE created_at < "
                "now() - make_interval(secs => %s)", (int(ttl_seconds),))
            conn.execute("INSERT INTO slack_oauth_states (state) VALUES (%s)",
                         (state,))

    def consume_slack_oauth_state(self, state: str, ttl_seconds: int) -> bool:
        """Atomically take and delete a live state; True when it was valid.

        Postcondition: single-use and expiry-bounded — the DELETE ... RETURNING
        makes check-and-consume one atomic step, and expiry is judged by the
        DATABASE clock so the app and the database cannot disagree about it.
        """
        with self.connection() as conn, conn.transaction():
            row = conn.execute(
                "DELETE FROM slack_oauth_states WHERE state = %s AND "
                "created_at > now() - make_interval(secs => %s) "
                "RETURNING 1", (state, int(ttl_seconds)),
            ).fetchone()
        return row is not None

    def commit_game(self, record: GameRecord, expected_version: int) -> GameRecord:
        """Write the aggregate if the stored version is still `expected_version`.

        Precondition: `record` was derived from a read at `expected_version`.
        Postcondition: on success the stored version is `expected_version + 1`
        and `record.state`/`record.status` are written as a single
        version-checked update, so a crash mid-write leaves the prior state
        untouched. Checks out a pooled connection and wraps the update in
        `with conn.transaction():`, committing standalone; the multi-write atomic
        unit route() needs is `commit_turn`, which reuses this operation's SQL
        via `_commit_game_sql` to bump the version, record the receipt, and
        write the audit together. commit_game alone does not append a play.
        Postcondition: raises VersionConflict without writing when the version
        moved; exactly one of two concurrent commits succeeds.
        """
        with self.connection() as conn, conn.transaction():
            return self._commit_game_sql(conn, record, expected_version)

    def _commit_game_sql(self, conn: psycopg.Connection, record: GameRecord,
                         expected_version: int) -> GameRecord:
        """The version-checked UPDATE, run inside the caller's transaction.
        Raises VersionConflict on a moved version (rowcount 0) so the enclosing
        transaction rolls back and nothing is written."""
        cur = conn.execute(
            "UPDATE games SET state = %s, status = %s, "
            "version = version + 1 "
            "WHERE game_id = %s AND version = %s",
            (Jsonb(record.state), record.status, record.game_id,
             expected_version),
        )
        if cur.rowcount == 0:
            raise VersionConflict(
                f"game {record.game_id} moved past version {expected_version}"
            )
        return GameRecord(
            game_id=record.game_id, version=expected_version + 1,
            variant=record.variant, status=record.status, state=record.state,
            game_code=record.game_code,
        )

    def append_play(self, play: Play) -> None:
        """Append to the immutable play log.

        Checks out a pooled connection and wraps its write in
        `with conn.transaction():`, committing standalone.
        """
        with self.connection() as conn, conn.transaction():
            self._append_play_sql(conn, play)

    def _append_play_sql(self, conn: psycopg.Connection, play: Play) -> None:
        conn.execute(
            "INSERT INTO plays (game_id, round_number, sequence, seat_index, "
            "action, rank, count, wilds) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (play.game_id, play.round_number, play.sequence, play.seat_index,
             play.action, play.rank, play.count, play.wilds),
        )

    def lead_sequences(self, game_id: str,
                       round_number: int) -> tuple[int, ...] | None:
        """The round's lead rows' sequences, ascending — the trick-numbering
        basis. The number of the trick a row belongs to is the count of lead
        sequences at or below the row's own, and the standing trick's number
        is the count itself (every lead opens a trick).

        None when the round's log cannot be trusted for absolute numbering:
        a round always OPENS with a lead, so a round whose first row is not
        one predates the log recording leads, and counting the lead rows that
        do exist would number the standing trick low by the unknowable count
        of unlogged tricks before them. () when the round has no rows yet.
        """
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT sequence, action FROM plays WHERE game_id = %s "
                "AND round_number = %s ORDER BY sequence",
                (game_id, round_number),
            ).fetchall()
        if not rows:
            return ()
        if str(rows[0][1]) != "lead":
            return None
        return tuple(int(r[0]) for r in rows if str(r[1]) == "lead")

    def plays_from(self, game_id: str, round_number: int,
                   from_sequence: int,
                   limit: int = 12) -> tuple[tuple["Play", ...], bool]:
        """The round's rows with `sequence > from_sequence`, oldest first,
        plus whether the cap dropped any — the recap's window.

        The recap's window is ANCHORED at its start: the anchor row is the
        seat's own last turn (the caller widens by one sequence), the oldest
        row of interest and the one the recap marks — so the window takes the
        OLDEST rows from the anchor and the cap drops the NEWEST, never the
        marked row. The second element says whether any were dropped, so the
        renderer can mark the elision instead of overclaiming the window.
        """
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT game_id, round_number, sequence, seat_index, action, "
                "rank, count, wilds, "
                "to_char(played_at AT TIME ZONE 'UTC', "
                "'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') "
                "FROM plays WHERE game_id = %s AND round_number = %s "
                "AND sequence > %s ORDER BY sequence LIMIT %s",
                (game_id, round_number, from_sequence, limit + 1),
            ).fetchall()
        truncated = len(rows) > limit
        return tuple(_play_from_row(r) for r in rows[:limit]), truncated

    def record_event_receipt(self, receipt: EventReceipt) -> None:
        """Record that a platform event was processed, with its outcome.

        Checks out a pooled connection and wraps its write in
        `with conn.transaction():`, committing standalone; `commit_turn` reuses
        `_record_event_receipt_sql` to fold this into its atomic unit.
        """
        with self.connection() as conn, conn.transaction():
            self._record_event_receipt_sql(conn, receipt)

    def _record_event_receipt_sql(self, conn: psycopg.Connection,
                                  receipt: EventReceipt,
                                  *, require_insert: bool = False) -> None:
        """Insert one event receipt, silently unless `require_insert` is set.

        The default is the refusal/replay path's idempotency: two racing
        refusal-shaped deliveries of one event both insert, the first wins,
        the second's conflict is absorbed. `require_insert` is the COMMIT
        path's idempotency backstop, and it is loud: the entry receipt check
        is check-then-act, and a concurrent duplicate delivery can pass it,
        load the already-committed table, and remain engine-valid (a
        duplicate `tax` pick by a seat that still owes, a same-value
        `config`). Its CAS would pass too — nothing else moved — so the
        commit's own receipt insert is the last line of defence: when the
        sibling's receipt already holds the row, the insert returns nothing
        and this raises `VersionConflict`, rolling the game write back inside
        the same transaction. route replays that as the acceptance exactly as
        it already replays the CAS loser, so one platform event commits
        exactly one turn.
        """
        row = conn.execute(
            "INSERT INTO event_receipts (platform, event_id, game_id, outcome) "
            "VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (platform, event_id) DO NOTHING "
            "RETURNING event_id",
            (receipt.platform, receipt.event_id, receipt.game_id, receipt.outcome),
        ).fetchone()
        if require_insert and row is None:
            raise VersionConflict(
                f"event receipt already present for "
                f"({receipt.platform}, {receipt.event_id}); "
                "the sibling delivery's commit stands")

    def find_event_receipt(self, platform: str,
                           event_id: str) -> EventReceipt | None:
        """Look up a prior receipt.

        Postcondition: a hit means the caller replays the recorded outcome and
        applies nothing — the idempotency guarantee redelivery depends on.
        """
        with self.connection() as conn:
            return self._find_event_receipt_sql(conn, platform, event_id)

    def _find_event_receipt_sql(self, conn: psycopg.Connection, platform: str,
                                event_id: str) -> EventReceipt | None:
        row = conn.execute(
            "SELECT platform, event_id, game_id, outcome, processed_at "
            "FROM event_receipts WHERE platform = %s AND event_id = %s",
            (platform, event_id),
        ).fetchone()
        if row is None:
            return None
        return EventReceipt(
            platform=row[0], event_id=row[1], game_id=row[2],
            outcome=row[3], processed_at=str(row[4]),
        )

    def write_audit(self, event: AuditEvent) -> None:
        """Persist a security or integrity event.

        Postcondition: the record carries no hand contents and no secrets
        (delegated to req~sec.errors-logging~1).
        Checks out a pooled connection and wraps its write in
        `with conn.transaction():`, committing standalone; `commit_turn` reuses
        `_write_audit_sql` to fold this into its atomic unit.
        """
        with self.connection() as conn, conn.transaction():
            self._write_audit_sql(conn, event)

    def _write_audit_sql(self, conn: psycopg.Connection,
                         event: AuditEvent) -> None:
        conn.execute(
            "INSERT INTO audit_log (event, game_id, actor_id, outcome, detail) "
            "VALUES (%s, %s, %s, %s, %s)",
            (event.event, event.game_id, event.actor_id, event.outcome,
             Jsonb(event.detail)),
        )

    def commit_turn(self, record: GameRecord, expected_version: int,
                    receipt: EventReceipt,
                    audit_events: tuple[AuditEvent, ...],
                    deadline: Deadline | None = None,
                    play: "Play | None" = None,
                    retire_board: bool = False) -> GameRecord:
        """Commit one accepted turn — game update, receipt, audits, and (when
        supplied) the next pacing deadline and the play that produced this
        turn — as ONE atomic unit on ONE pooled connection.

        This is route()'s transaction boundary (design R-1): the version-checked
        game UPDATE, the event-receipt INSERT (LOUD here — a pre-existing
        receipt for this event aborts the commit as `VersionConflict`, the
        duplicate-delivery backstop; see `_record_event_receipt_sql`), every
        audit INSERT, the deadline upsert, and the play INSERT run inside a
        single `with conn.transaction():`, reusing the same `_<op>_sql`
        helpers the standalone methods use (DRY).
        Precondition: `record` was derived from a read at `expected_version`.
        Postcondition: returns the committed GameRecord at `expected_version + 1`.
        Postcondition: when `deadline` is not None it is upserted in the SAME
        transaction as the game update, so a committed turn ALWAYS carries the
        deadline a later stall check reads — a best-effort post-commit write could
        be permanently lost, because a retry replays through the receipt
        short-circuit and would skip it (req~dom.dalmuti4.scheduler~1 depends on
        every awaited turn having a durable deadline). `deadline is None` leaves
        the deadlines table untouched, so every existing caller is unaffected.
        Postcondition: when `play` is not None it is appended in the SAME
        transaction as the game update, for the identical reason: a play recorded
        after the commit can be lost to a crash, and one recorded before it can
        survive a rollback, either of which would leave the append-only dispute
        record describing a game that never happened. `play is None` leaves the
        plays table untouched, so every existing caller is unaffected.
        Postcondition: raises VersionConflict without writing when the version
        moved OR when this event's receipt already exists (a concurrent
        duplicate's commit stands; the router replays its acceptance). Any
        exception rolls the whole transaction back, so a datastore fault
        leaves no half-commit and no orphaned receipt (D-010): a redelivery
        can safely retry.
        """
        with self.connection() as conn, conn.transaction():
            return self._commit_turn_sql(conn, record, expected_version,
                                         receipt, audit_events, deadline,
                                         play, retire_board)

    def _commit_turn_sql(self, conn: psycopg.Connection, record: GameRecord,
                         expected_version: int, receipt: EventReceipt,
                         audit_events: tuple[AuditEvent, ...],
                         deadline: Deadline | None,
                         play: "Play | None",
                         retire_board: bool = False) -> GameRecord:
        """The writes every committed turn makes, in the order it makes them.

        One body behind both commit methods. They differ only in what follows
        this — the badge fold — and while both are live a divergence here would
        be a turn that persists one thing when a player earned a badge and
        another when they did not.

        The version check runs FIRST, so a commit that lost its race writes
        nothing and takes no lock beyond the game row.
        """
        committed = self._commit_game_sql(conn, record, expected_version)
        # require_insert: see `_record_event_receipt_sql`. The CAS update has
        # already taken the game row's lock, so this insert's conflict check
        # is serialised against the sibling's whole commit — the re-read is
        # sound precisely because of the ordering.
        self._record_event_receipt_sql(conn, receipt, require_insert=True)
        for event in audit_events:
            self._write_audit_sql(conn, event)
        if deadline is not None:
            self._upsert_deadline_sql(conn, deadline)
        if play is not None:
            # In the SAME transaction as the game update, for the same
            # reason the deadline is: a play recorded after the commit can
            # be lost to a crash, and a play recorded before it can survive
            # a rollback. Either way the log would describe a game that
            # never happened, which is the one thing an append-only
            # dispute record must not do.
            self._append_play_sql(conn, play)
        if retire_board:
            # The round boundary's retirement fact rides the SAME transaction
            # as the version bump: no reader can observe the post-boundary
            # version while the retired row still names the old ref (kimi/qwen
            # v57 — a trailing best-effort delete left a gap every board reader
            # could trust a lying row through, and a lost delete entrenched
            # the retired post as the new round's live board).
            self._delete_board_message_sql(conn, record.game_id)
        return committed

    def commit_turn_with_stats(
            self, record: GameRecord, expected_version: int,
            receipt: EventReceipt, audit_events: tuple[AuditEvent, ...],
            deadline: Deadline | None = None, play: "Play | None" = None,
            deltas: tuple[PlayerStatsDelta, ...] = (),
            retire_board: bool = False,
            ) -> tuple[GameRecord, dict[str, tuple[str, ...]]]:
        """`commit_turn`, plus this turn's badge fold, as ONE atomic unit.

        Everything `commit_turn` writes, then each delta folded into its
        player's lifetime counters and every newly earned badge claimed — all on
        one connection inside one transaction, the fold behind its own SAVEPOINT
        (see the last Postcondition, which is what that savepoint is for).

        Precondition: at most one delta per player (`achievements.fold`'s own
        postcondition), or the fold would take one row's lock twice.
        Postcondition: returns the committed record and `{player_id: (key,
        ...)}` naming ONLY the claims this transaction inserted. A key already
        held comes back absent, so the caller announces an unlock exactly once
        however many later commits re-clear its bar.
        Postcondition: the award is atomic with the turn, for the reason the
        `deadline` and `play` parameters are — but here it is the STRONGER
        direction that matters. A claim written after the commit can be lost to
        a crash and never retried, because a redelivery replays through the
        receipt short-circuit; a claim written before it can survive a rollback
        and award a badge for a turn that never happened. Riding the same
        transaction as the receipt makes the award exactly-once by
        construction: replay cannot re-fold, and a VersionConflict takes the
        counters and the claims back with it.
        Postcondition: `deltas=()` writes nothing beyond what `commit_turn`
        would, so this is a superset of that method and not a variant of it.

        The NOTICE is not covered by any of that, deliberately: it is a
        best-effort post-commit view like every other message this system
        sends, and the browse command is the self-heal (D-030).

        Postcondition: the fold runs inside its own SAVEPOINT, so a fault in the
        achievements layer costs the badges of that fold and nothing else — the
        turn still commits and `{}` comes back. Badges are an adornment and the
        game is the product: a counter that met a state shape nobody anticipated
        would otherwise refuse that player's every retry with the same raise,
        bricking a live game. A DB fault or a lost version race still takes
        everything back, because those are not achievements faults.
        """
        with self.connection() as conn, conn.transaction():
            committed = self._commit_turn_sql(conn, record, expected_version,
                                              receipt, audit_events, deadline,
                                              play, retire_board)
            return committed, self._fold_stats_within_savepoint(
                conn, record.game_id, deltas)

    def _fold_stats_within_savepoint(
            self, conn: psycopg.Connection, game_id: str,
            deltas: tuple[PlayerStatsDelta, ...],
            ) -> dict[str, tuple[str, ...]]:
        """`_fold_stats_sql` behind a SAVEPOINT that absorbs its own faults.

        A nested `conn.transaction()` is a SAVEPOINT: an exception rolls back to
        it, leaving the outer transaction — the turn — intact and usable. What
        is discarded is the WHOLE fold, every player's counters and claims
        included, which is the only honest unit: a fold that stopped half way
        would leave one player credited for a turn the rest of the table was not.

        A `psycopg.Error` is re-raised: the datastore itself is failing, the turn
        cannot be trusted either, and D-010's no-half-commit rule owns that case.
        Anything else is an achievements bug and costs badges only.
        """
        try:
            with conn.transaction():
                return self._fold_stats_sql(conn, game_id, deltas)
        except psycopg.Error:
            raise
        except Exception as exc:  # noqa: BLE001 - logged, then degraded
            telemetry.log_event("achievements.fold_failed", {
                "game_id": game_id,
                "players": ",".join(sorted(d.player_id for d in deltas)),
                "error": f"{type(exc).__name__}: {exc}"})
            return {}

    def _fold_stats_sql(self, conn: psycopg.Connection, game_id: str,
                        deltas: tuple[PlayerStatsDelta, ...],
                        ) -> dict[str, tuple[str, ...]]:
        """Merge each delta under its own row lock and claim what it earned.

        Deltas are taken in `sorted(player_id)` order, which is the whole
        deadlock story: two games sharing two players commit concurrently, and
        without one agreed order each transaction can hold the row the other is
        waiting for. Player id is available to every caller and stable across
        games, so it is the order.
        """
        if not deltas:
            return {}
        row = conn.execute(
            "SELECT installation_id FROM games WHERE game_id = %s",
            (game_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"no game {game_id!r}")
        installation_id = str(row[0])
        claimed: dict[str, tuple[str, ...]] = {}
        for delta in sorted(deltas, key=lambda d: d.player_id):
            # DO UPDATE rather than DO NOTHING: it takes the row lock the fold
            # needs AND guarantees RETURNING yields the stored row on conflict,
            # which DO NOTHING would not.
            stored = conn.execute(
                "INSERT INTO player_stats (installation_id, player_id) "
                "VALUES (%s, %s) "
                "ON CONFLICT (installation_id, player_id) DO UPDATE "
                "SET updated_at = now() RETURNING stats",
                (installation_id, delta.player_id),
            ).fetchone()
            stats = achievements.apply_delta(
                dict(stored[0] or {}) if stored else {}, delta)
            conn.execute(
                "UPDATE player_stats SET stats = %s, updated_at = now() "
                "WHERE installation_id = %s AND player_id = %s",
                (Jsonb(stats), installation_id, delta.player_id),
            )
            # No `earned_keys` argument: this is deciding what to INSERT, and
            # OR-ing in the rows it is about to write would make every claim
            # look already made.
            qualified = sorted(badge.key
                               for badge in achievements.evaluate(stats)
                               if badge.earned)
            if not qualified:
                continue
            inserted = conn.execute(
                "INSERT INTO player_achievements (installation_id, player_id, key) "
                "SELECT %s, %s, key FROM unnest(%s::text[]) AS key "
                "ON CONFLICT (installation_id, player_id, key) DO NOTHING "
                "RETURNING key",
                (installation_id, delta.player_id, qualified),
            ).fetchall()
            if inserted:
                claimed[delta.player_id] = tuple(
                    sorted(str(claim[0]) for claim in inserted))
        return claimed

    def load_achievement_state(self, installation_id: str, player_id: str,
                               ) -> tuple[dict[str, int], dict[str, int]]:
        """One player's counters and their claimed badges, for the browse page.

        Postcondition: `({}, {})` for a player who has never committed a turn —
        a browse before a first game is a real answer, not an error.
        Postcondition: the claim map is `{key: claim_seq}`, so the caller reads
        the latest unlock off `max(claim_seq)` with no tie to break.
        """
        with self.connection() as conn:
            stored = conn.execute(
                "SELECT stats FROM player_stats "
                "WHERE installation_id = %s AND player_id = %s",
                (installation_id, player_id),
            ).fetchone()
            claims = conn.execute(
                "SELECT key, claim_seq FROM player_achievements "
                "WHERE installation_id = %s AND player_id = %s "
                "ORDER BY claim_seq",
                (installation_id, player_id),
            ).fetchall()
        stats = {str(name): int(value)
                 for name, value in dict(stored[0] or {}).items()} if stored else {}
        return stats, {str(key): int(seq) for key, seq in claims}

    def create_game(self, record: GameRecord, installation_id: str,
                    channel_id: str, receipt: EventReceipt,
                    audit_events: tuple[AuditEvent, ...],
                    deadline: Deadline | None = None) -> GameRecord:
        """Create a brand-new game — INSERT, receipt, audits, and (when
        supplied) the initial pacing deadline — as ONE atomic unit on ONE
        pooled connection, symmetric with `commit_turn`.

        Precondition: `record.version` is 1 (a new game has no prior commit to
        be `expected_version`-checked against); the INSERT itself is the
        concurrency gate, via the partial unique index
        `one_live_game_per_channel` (migration 0002).
        Postcondition: on success returns the inserted GameRecord at version 1.
        Reuses `_record_event_receipt_sql`/`_write_audit_sql` (DRY — same
        helpers `commit_turn` uses). Any exception rolls the whole transaction
        back, so a datastore fault during the receipt or audit write leaves no
        orphaned game row.
        Postcondition: when `deadline` is not None it is upserted in the SAME
        transaction as the INSERT, for the identical reason `commit_turn`
        folds one in: a freshly opened lobby is `lobby_state="open"` from the
        first instant it exists, so its expiry clock (D-003's
        `lobby_expiry_days`) starts now — a best-effort post-commit write
        could be lost (crash between the two), permanently leaving a
        never-joined lobby with no deadline and hence no auto-cancel, exactly
        the req~dom.dalmuti4.lobby~1 gap this parameter closes. `deadline is
        None` leaves the deadlines table untouched, so every existing caller
        is unaffected.
        Postcondition: raises `GameExists` (naming `channel_id`), writing
        nothing, when the channel already holds a live game — the INSERT's
        `psycopg.errors.UniqueViolation` is caught specifically so a
        transient datastore fault still surfaces as itself rather than being
        misreported as a duplicate game.
        """
        try:
            with self.connection() as conn, conn.transaction():
                created = self._insert_game_sql(
                    conn, record, installation_id, channel_id)
                self._record_event_receipt_sql(conn, receipt)
                for event in audit_events:
                    self._write_audit_sql(conn, event)
                if deadline is not None:
                    self._upsert_deadline_sql(conn, deadline)
                return created
        except psycopg.errors.UniqueViolation as exc:
            if exc.diag.constraint_name == "one_live_game_per_channel":
                raise GameExists(
                    f"channel {channel_id!r} already has a live game"
                ) from exc
            if exc.diag.constraint_name == "one_live_game_code":
                raise GameCodeTaken(
                    f"another live game holds the code {record.game_code!r}"
                ) from exc
            raise

    def _insert_game_sql(self, conn: psycopg.Connection, record: GameRecord,
                         installation_id: str, channel_id: str) -> GameRecord:
        conn.execute(
            "INSERT INTO games (game_id, installation_id, channel_id, variant, "
            "status, version, round_limit, state, game_code) "
            "VALUES (%s, %s, %s, %s, %s, 1, %s, %s, %s)",
            (record.game_id, installation_id, channel_id, record.variant.value,
             record.status, record.state.get("round_limit"), Jsonb(record.state),
             record.game_code),
        )
        return GameRecord(
            game_id=record.game_id, version=1, variant=record.variant,
            status=record.status, state=record.state,
            game_code=record.game_code,
        )

    def games_with_due_deadlines(self, now: str) -> tuple[GameRecord, ...]:
        """Games whose deadline is due or belongs to another game version.

        Postcondition: due-ness is computed from stored absolute deadlines, not
        elapsed ticks, so a tick missed during a restart loses no action
        (delegated to req~dom.dalmuti4.scheduler~1). Version mismatches are
        selected regardless of their clocks so the scheduler repairs them
        before trusting timing derived from superseded state.
        Postcondition: only LIVE games (status 'lobby' or 'active') are
        returned, matching `load_by_channel`'s predicate. `clear_deadline` runs
        AFTER the commit that ends a game and is best-effort, so a crash or a
        restart between the two strands a deadlines row on a dead game; and
        `cancel` of an active game preserves `trick_state`/`current_seat`, so
        that corpse still looks like an awaited turn to `classify_due_action`.
        Without this predicate every later tick would classify it as due and
        write one audit row per tick, unboundedly. Filtering here (rather than
        in the classifier) means a dead game costs nothing to skip.
        """
        with self.connection() as conn:
            return self._games_with_due_deadlines_sql(conn, now)

    def live_games_missing_deadlines(self) -> tuple[GameRecord, ...]:
        """Live games with NO deadlines row — invisible to the scheduler scan.

        `games_with_due_deadlines`' inner JOIN is correct at steady state,
        because every write path folds a deadline into its commit; a hit here
        is an upgraded database whose live rows predate a deadline-writing
        fix (this repo's own scheduler gate records the created-untouched-
        lobby instance of the class). The boot reconciler derives each one a
        fresh deadline so pacing resumes instead of waiting on a human commit
        that may never come.
        """
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT g.game_id, g.version, g.variant, g.status, g.state, "
                "g.game_code "
                "FROM games g LEFT JOIN deadlines d ON d.game_id = g.game_id "
                "WHERE g.status IN ('lobby', 'active') AND d.game_id IS NULL "
                "ORDER BY g.game_id",
            ).fetchall()
        return tuple(_record_from_row(r) for r in rows)

    def live_games_with_mismatched_deadlines(
            self) -> tuple[tuple[GameRecord, int], ...]:
        """Live games whose deadline row describes another game version."""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT g.game_id, g.version, g.variant, g.status, g.state, "
                "g.game_code, d.game_version "
                "FROM games g JOIN deadlines d ON d.game_id = g.game_id "
                "WHERE g.status IN ('lobby', 'active') "
                "AND d.game_version <> g.version ORDER BY g.game_id",
            ).fetchall()
        return tuple((_record_from_row(row[:6]), int(row[6])) for row in rows)

    def _games_with_due_deadlines_sql(self, conn: psycopg.Connection,
                                      now: str) -> tuple[GameRecord, ...]:
        rows = conn.execute(
            "SELECT g.game_id, g.version, g.variant, g.status, g.state, "
                "g.game_code "
            "FROM games g JOIN deadlines d ON d.game_id = g.game_id "
            "JOIN installations i ON i.installation_id = g.installation_id "
            "WHERE g.status IN ('lobby', 'active') AND i.is_active "
            "AND (d.game_version <> g.version "
            "OR d.reminder_due_at <= %s OR d.stall_due_at <= %s) "
            "ORDER BY g.game_id",
            (now, now),
        ).fetchall()
        return tuple(_record_from_row(r) for r in rows)

    def upsert_deadline(self, deadline: Deadline) -> None:
        """Write (or replace) the pending pacing deadline for one game.

        Postcondition: exactly one deadlines row per game (the PK is game_id),
        so a freshly awaited turn overwrites the prior turn's deadline rather
        than accumulating stale rows. Checks out a pooled connection and wraps
        the write in `with conn.transaction():`, committing standalone.

        Production deadline writes fold `_upsert_deadline_sql` into
        `commit_turn`'s and `create_game`'s atomic units rather than calling
        this; the scheduler's reminder path goes through `bump_reminder`,
        whose guarded UPDATE exists precisely because this unversioned
        replace is the wrong tool for a write built from a scan. This public
        wrapper serves callers that legitimately mean "this is the deadline
        now" unconditionally — test seeds. The boot reconciler deliberately
        does NOT (it writes through `insert_deadline_if_missing`, so a racing
        commit's own fused row wins), and the reminder path goes through
        `bump_reminder`'s claim.
        """
        with self.connection() as conn, conn.transaction():
            self._upsert_deadline_sql(conn, deadline)

    def _upsert_deadline_sql(self, conn: psycopg.Connection,
                             deadline: Deadline) -> None:
        conn.execute(
            "INSERT INTO deadlines (game_id, game_version, awaiting_seat, "
            "reminder_due_at, stall_due_at, reminders_sent) "
            "VALUES (%s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (game_id) DO UPDATE SET "
            "game_version = EXCLUDED.game_version, "
            "awaiting_seat = EXCLUDED.awaiting_seat, "
            "reminder_due_at = EXCLUDED.reminder_due_at, "
            "stall_due_at = EXCLUDED.stall_due_at, "
            "reminders_sent = EXCLUDED.reminders_sent",
            (deadline.game_id, deadline.game_version, deadline.awaiting_seat,
             deadline.reminder_due_at, deadline.stall_due_at,
             deadline.reminders_sent),
        )

    def clear_deadline_if_version(self, game_id: str,
                                  game_version: int) -> bool:
        """Remove a deadline row only while it is STILL the one the scan read.

        The scheduler's escalation clears are built from a scanned snapshot,
        and a commit landing between the scan and the clear folds a FRESH row
        inside its own transaction — which an unpredicated DELETE would take
        with it, leaving a live awaited game invisible to every later tick.
        The version predicate is the same discipline every other scan-built
        deadline write already carries (`bump_reminder`'s claim,
        `replace_stale_deadline`'s predicate, `insert_deadline_if_missing`'s
        absence check): the racing commit's row survives, and a miss here
        means the newer row now owns the game's pacing — exactly right.
        """
        with self.connection() as conn, conn.transaction():
            cur = conn.execute(
                "DELETE FROM deadlines WHERE game_id = %s AND game_version = %s",
                (game_id, game_version),
            )
            return cur.rowcount > 0

    def insert_deadline_if_missing(self, deadline: Deadline) -> bool:
        """Write a deadline only when the game has NO row at all.

        The boot reconciler's write: the game was scanned rowless, and a
        commit landing between that scan and this insert (a concurrently
        serving replica) writes its own fused row, which must win — the
        unversioned `upsert_deadline` here would clobber it straight back
        into the staleness the reconciler exists to repair. ON CONFLICT DO
        NOTHING is the whole guard: the racing commit's row survives and
        this returns False.
        """
        with self.connection() as conn, conn.transaction():
            row = conn.execute(
                "INSERT INTO deadlines (game_id, game_version, awaiting_seat, "
                "reminder_due_at, stall_due_at, reminders_sent) "
                "VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (game_id) DO NOTHING RETURNING game_id",
                (deadline.game_id, deadline.game_version,
                 deadline.awaiting_seat, deadline.reminder_due_at,
                 deadline.stall_due_at, deadline.reminders_sent),
            ).fetchone()
        return row is not None

    def replace_stale_deadline(self, stale_version: int,
                               deadline: Deadline) -> bool:
        """Swap a mismatched row for one that describes the live game.

        The scan pairs a deadline row with the freshly loaded game by id alone, so
        a row whose `game_version` trails the live record is a persisted
        legacy shape the version-fused write paths never produce. Acting on
        it would classify the CURRENT state from clocks measured against a
        turn that no longer exists; the tick repairs the row instead, and the
        version predicate keeps a racing commit's own fused row authoritative
        (the same discipline as `bump_reminder`'s claim).
        """
        with self.connection() as conn, conn.transaction():
            cur = conn.execute(
                "UPDATE deadlines SET game_version = %s, awaiting_seat = %s, "
                "reminder_due_at = %s, stall_due_at = %s, reminders_sent = %s "
                "WHERE game_id = %s AND game_version = %s",
                (deadline.game_version, deadline.awaiting_seat,
                 deadline.reminder_due_at, deadline.stall_due_at,
                 deadline.reminders_sent, deadline.game_id, stale_version),
            )
            return cur.rowcount > 0

    def bump_reminder(self, deadline: Deadline) -> bool:
        """Advance a deadline's reminder clock, ONLY if it still describes the
        turn it was read from. Returns whether a row was written.

        Precondition: `deadline` carries the `game_version` it was read at, with
        `reminders_sent`/`reminder_due_at` already advanced by the caller.
        Postcondition: writes nothing and returns False when the stored row has
        moved to a different `game_version` (a turn committed since the scan),
        when the stored `reminders_sent` is no longer one behind the bump
        (another claimer already took this slot — the write is an EXCLUSIVE
        claim, so overlapping ticks or replicas produce one winner), or when
        no row exists at all.

        Why this is not `upsert_deadline`: the scheduler builds its bump from
        the deadline the SCAN read, and `_upsert_deadline_sql` has no version
        predicate, so a stale tuple fully replaced a fresh one — `awaiting_seat`
        and `stall_due_at` included. The surviving row then described a turn
        that was already over, so the player actually awaited was never
        reminded AND never auto-passed: the game stuck until a human committed,
        which is exactly what stall protection exists to cover for.

        Deliberately a separate method rather than a version floor added to
        `_upsert_deadline_sql`. A floor there would silently vacuum
        `test_stall_auto_pass_advances_once_and_is_idempotent`, whose stale-row
        seed goes through `upsert_deadline` — the seed would be blocked, the
        assertions would still pass, and the test would prove nothing. Upsert
        keeps meaning "this is the deadline now"; only the reminder bump, which
        is the one caller writing from a possibly-stale read, is guarded.
        """
        with self.connection() as conn, conn.transaction():
            cur = conn.execute(
                "UPDATE deadlines SET reminders_sent = %s, reminder_due_at = %s "
                "WHERE game_id = %s AND game_version = %s "
                # An EXCLUSIVE slot claim, not merely a same-turn check: two
                # overlapping scans of one due row both build the same +1
                # bump, and a version-only guard let both claim it — two
                # private DMs for one reminder slot. Requiring the stored
                # count to still be the pre-bump value lets exactly one
                # claimer win; the loser's rowcount is 0 and it delivers
                # nothing.
                "AND reminders_sent = %s",
                (deadline.reminders_sent, deadline.reminder_due_at,
                 deadline.game_id, deadline.game_version,
                 deadline.reminders_sent - 1),
            )
            return cur.rowcount > 0

    def clear_deadline(self, game_id: str) -> None:
        """Remove a game's pending deadline.

        Postcondition: a completed/cancelled game, or a turn-advancing commit
        that left no current seat (round over), has no pending deadline, so a
        later scan never treats an already-resolved game as stalled. Idempotent:
        deleting an absent row is a no-op, so lobby verbs (which never had a
        deadline) may call it unconditionally. Checks out a pooled connection and
        wraps the write in `with conn.transaction():`, committing standalone.
        """
        with self.connection() as conn, conn.transaction():
            self._clear_deadline_sql(conn, game_id)

    def _clear_deadline_sql(self, conn: psycopg.Connection,
                            game_id: str) -> None:
        conn.execute("DELETE FROM deadlines WHERE game_id = %s", (game_id,))

    def load_deadline(self, game_id: str) -> Deadline | None:
        """Read one game's pending deadline, or None.

        Postcondition: returns the stored absolute reminder/stall instants the
        scheduler classifies against; None when the game has no pending turn
        (delegated to req~dom.dalmuti4.scheduler~1).
        """
        with self.connection() as conn:
            return self._load_deadline_sql(conn, game_id)

    def _load_deadline_sql(self, conn: psycopg.Connection,
                           game_id: str) -> Deadline | None:
        row = conn.execute(
            "SELECT game_id, game_version, awaiting_seat, "
            "to_char(reminder_due_at AT TIME ZONE 'UTC', "
            "'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'), "
            "to_char(stall_due_at AT TIME ZONE 'UTC', "
            "'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'), "
            "reminders_sent FROM deadlines WHERE game_id = %s",
            (game_id,),
        ).fetchone()
        if row is None:
            return None
        return Deadline(
            game_id=row[0], game_version=row[1], awaiting_seat=row[2],
            reminder_due_at=row[3], stall_due_at=row[4], reminders_sent=row[5],
        )

    def channel_of(self, game_id: str) -> str | None:
        """The channel a game lives in, or None if the game is unknown.

        The scheduler holds a GameRecord (which carries no channel_id) but must
        apply an auto-action through `commands.route`, whose non-create path
        loads the live game by channel. This read supplies the channel_id the
        synthetic auto-pass command needs so the same load->engine->commit path a
        human action takes is reused (req~dom.dalmuti4.stall-handling~1's
        same-command-path rule).
        """
        with self.connection() as conn:
            return self._channel_of_sql(conn, game_id)

    def _channel_of_sql(self, conn: psycopg.Connection,
                        game_id: str) -> str | None:
        row = conn.execute(
            "SELECT channel_id FROM games WHERE game_id = %s", (game_id,),
        ).fetchone()
        return row[0] if row is not None else None

    def platform_of(self, game_id: str) -> str | None:
        """The platform a game is hosted on, or None if it cannot be resolved.

        Resolved through `games.installation_id -> installations.platform`,
        which is where the answer already lives — no migration and no new
        column.

        Why it is needed: the outbound sinks loop EVERY configured adapter, and
        `board_messages` is keyed by game_id alone. In a `slack,mattermost`
        deployment a Mattermost-hosted game's board therefore also went to
        Slack, whose `channel_not_found` matches the gone-marker, which DELETES
        the shared row — after which Mattermost posts a fresh duplicate board.
        Every scheduler board view, forever.

        Postcondition: None means "unknown", which callers must treat as
        "deliver the old way" rather than "deliver nowhere". A missing
        installation row must not silence a game's output.
        """
        with self.connection() as conn:
            row = conn.execute(
                "SELECT i.platform FROM games g "
                "JOIN installations i ON i.installation_id = g.installation_id "
                "WHERE g.game_id = %s",
                (game_id,),
            ).fetchone()
        return str(row[0]) if row is not None and row[0] else None

    def load_board_message(self, game_id: str) -> "BoardMessage | None":
        """The stored public board for a game, or None if none was delivered.

        Delivery reads this to decide whether the next board updates in place
        or is the first post, and to discard a render older than the stored
        version (req~dom.dalmuti4.rendering~1's stale-render obstacle).
        """
        with self.connection() as conn:
            return self._load_board_message_sql(conn, game_id)

    def _load_board_message_sql(self, conn: psycopg.Connection,
                                game_id: str) -> "BoardMessage | None":
        row = conn.execute(
            "SELECT game_id, channel_id, message_ref, game_version "
            "FROM board_messages WHERE game_id = %s", (game_id,),
        ).fetchone()
        if row is None:
            return None
        return BoardMessage(str(row[0]), str(row[1]), str(row[2]), int(row[3]))


    BOARD_CLAIM_TAKEOVER_SECONDS = 30
    """How old a claim sentinel must be before another delivery may adopt it.

    A live claim resolves within one platform call (`_HTTP_TIMEOUT_SECONDS`,
    5s, plus render overhead), so well past that the claimer is dead, not
    slow. Below this age the sentinel suppresses the reader — the duplicate
    first board the claim exists to prevent is exactly a concurrent reader
    posting while the claimer's POST is in flight."""

    def claim_board_slot(self, game_id: str, channel_id: str,
                         game_version: int) -> bool:
        """Atomically claim the right to post a game's FIRST board.

        Postcondition: exactly one concurrent caller gets True; every other
        gets False and must not post. Returns False once a real board exists.

        The stale guard in the delivery path is check-then-act: read the row,
        render, call the platform, then write. When NO row exists yet, two
        overlapping deliveries both read None, both render with no
        `message_ref`, and both POST — leaving two boards in the channel for the
        rest of the game. A version floor cannot fix that: they are at the same
        version, and there is no row to compare against. Reachable in a lobby,
        where the first board comes from the first `join` and a second `join`
        can land a few hundred ms later.

        The sentinel stamps the claim's own version, so the save guard's
        admission arm can tell THIS claim's winner from a stale save of a
        deleted generation — identity-keyed, not row-shaped.

        `INSERT ... ON CONFLICT DO NOTHING RETURNING` is the gate, decided
        BEFORE the platform call rather than after it.
        """
        with self.connection() as conn, conn.transaction():
            row = conn.execute(
                "INSERT INTO board_messages (game_id, channel_id, message_ref, "
                "game_version, claimed_at) VALUES (%s, %s, '', %s, now()) "
                "ON CONFLICT (game_id) DO NOTHING RETURNING game_id",
                (game_id, channel_id, game_version),
            ).fetchone()
        return row is not None

    def take_over_board_claim(self, game_id: str) -> bool:
        """Atomically adopt an ABANDONED first-board claim.

        Postcondition: True means the claim was stale — its owner died between
        claiming and saving — and the caller now owns it (the row's clock is
        re-armed, so every concurrent caller gets False) and must post the
        board. False means the claim is FRESH (its owner is mid-POST, so
        posting now is the duplicate-board race) or the row has already
        resolved into a real board.

        A NULL `claimed_at` (a sentinel that predates the column) reads as
        abandoned: suppressing it forever would strand the game boardless,
        which is the one outcome worse than a duplicate.
        """
        with self.connection() as conn, conn.transaction():
            row = conn.execute(
                "UPDATE board_messages SET claimed_at = now() "
                "WHERE game_id = %s AND message_ref = '' "
                "AND (claimed_at IS NULL "
                "     OR claimed_at < now() - make_interval(secs => %s)) "
                "RETURNING game_id",
                (game_id,
                 float(self.BOARD_CLAIM_TAKEOVER_SECONDS)),
            ).fetchone()
        return row is not None

    def upsert_board_message(self, board: "BoardMessage") -> None:
        """Record the board message a delivery just posted or updated.

        Postcondition: exactly one row per game, and `games.version` is
        untouched — recording a delivery is not a turn and must never look
        like one to the optimistic-locking path.
        Postcondition: a board rendered from an OLDER version never replaces a
        newer stored one — and never resurrects one either: the insert arm is
        conditioned on the game not having moved past the save's version, so
        a save landing after a round boundary's row delete (whose commit
        bumped the game) writes nothing rather than re-inserting the old
        version into the empty slot (the conflict arm's floor has nothing to
        compare against there). The guard admits ONE exception: an unresolved
        first-board claim sentinel — the claim winner's save must still
        resolve its own sentinel even if a commit landed in its check-to-save
        window, or the takeover path would re-post a second board beside the
        first (qwen v52 #5). The delivery path's stale guard reads, renders, calls
        the platform and only then writes, so two overlapping deliveries can
        both pass the read and land out of order — saving v5's message_ref over
        v6's. That regression is transient and self-healing (the row still
        points at a real message, and the next higher-version board corrects
        it), which is why it is a floor here rather than a redesign; the half
        that does NOT self-heal is the duplicate first post, gated by
        `claim_board_slot`.
        """
        with self.connection() as conn, conn.transaction():
            self._upsert_board_message_sql(conn, board)

    def _upsert_board_message_sql(self, conn: psycopg.Connection,
                                  board: "BoardMessage") -> None:
        conn.execute(
            "INSERT INTO board_messages (game_id, channel_id, message_ref, "
            "game_version) SELECT %s, %s, %s, %s FROM games "
            "WHERE game_id = %s AND (version <= %s OR EXISTS ("
            "SELECT 1 FROM board_messages WHERE board_messages.game_id = %s "
            "AND message_ref = '' "
            "AND board_messages.game_version <= %s)) "
            "ON CONFLICT (game_id) DO UPDATE SET "
            "channel_id = EXCLUDED.channel_id, "
            "message_ref = EXCLUDED.message_ref, "
            "game_version = EXCLUDED.game_version "
            "WHERE board_messages.game_version < EXCLUDED.game_version "
            "OR board_messages.message_ref = ''",
            (board.game_id, board.channel_id, board.message_ref,
             board.game_version, board.game_id, board.game_version,
             board.game_id, board.game_version),
        )

    def delete_board_message(self, game_id: str) -> None:
        """Forget the board message recorded for a game.

        The recovery half of `upsert_board_message`. A stored message id can
        stop being updatable — a player deletes the bot's board post, or the
        platform expires it — and every later update against it then fails
        identically and forever, because the row keeps pointing at a message
        that no longer exists. Clearing it makes the very next board a fresh
        post that re-establishes the row, which is the only path back
        (req~ux.presentation~1's in-place board).
        Postcondition: idempotent — clearing a game with no stored board is a
        no-op, not an error — and `games.version` is untouched, exactly as for
        the upsert: forgetting a delivery is not a turn.
        Checks out a pooled connection and wraps its write in
        `with conn.transaction():`, committing standalone.
        """
        with self.connection() as conn, conn.transaction():
            self._delete_board_message_sql(conn, game_id)

    def _delete_board_message_sql(self, conn: psycopg.Connection,
                                  game_id: str) -> None:
        conn.execute("DELETE FROM board_messages WHERE game_id = %s", (game_id,))

    def load_prompt_message(self, game_id: str,
                             player_id: str) -> "PromptMessage | None":
        """The player's current DM turn-prompt, or None if none was recorded.

        A typed play/pass/tax reads this to rewrite the spent prompt in place:
        append the outcome to the stored text and clear the controls, the same
        retirement a button press gets via the interaction response. `text` is
        stored alongside the ref so the rewrite needs no second platform call
        to re-read the post.
        """
        with self.connection() as conn:
            return self._load_prompt_message_sql(conn, game_id, player_id)

    def _load_prompt_message_sql(self, conn: psycopg.Connection,
                                 game_id: str,
                                 player_id: str) -> "PromptMessage | None":
        row = conn.execute(
            "SELECT game_id, player_id, message_ref, game_version, text, "
            "delivered_at "
            "FROM prompt_messages WHERE game_id = %s AND player_id = %s",
            (game_id, player_id),
        ).fetchone()
        if row is None:
            return None
        return PromptMessage(str(row[0]), str(row[1]), str(row[2]),
                              int(row[3]), str(row[4]), float(row[5]))

    def upsert_prompt_message(self, prompt: "PromptMessage") -> None:
        """Record the DM prompt a delivery just posted.

        Postcondition: exactly one row per (game, player), and `games.version`
        is untouched — recording a delivery is not a turn. A save whose game
        has already moved PAST the prompt's version writes nothing (the
        version-conditioned SELECT in `_upsert_prompt_message_sql` yields no
        row), so a commit landing mid-delivery cannot leave a stale prompt
        row behind. A prompt rendered from an OLDER version never replaces a
        newer stored one: two
        overlapping deliveries can both pass the read and land out of order,
        and saving the older ref over the newer one would point the rewrite
        at a stale message. An EQUAL version also replaces — but only when
        the challenger's delivery stamp is STRICTLY later: unlike the board
        (one message updated in place, where same-version means the same
        message), a prompt is post-per-delivery, so same-version means a
        FRESH POST of identical content — a `status` re-issue or a reminder —
        and the row must follow the post the player can actually see, which
        under a race is the one delivered last, ordered by the platform
        server's own stamp (`delivered_at`). An EQUAL stamp does not replace:
        two posts in one platform millisecond are indistinguishable by any
        clock this system holds, their content is identical, and accepting
        the tie would let an older visible post's late save win by landing
        last — rejecting it keeps whichever saved first, which under a
        same-stamp inversion is the newer visible one. The floor is therefore
        a STRICT pair comparison, where `upsert_board_message` floors on the
        version alone.
        """
        with self.connection() as conn, conn.transaction():
            self._upsert_prompt_message_sql(conn, prompt)

    def _upsert_prompt_message_sql(self, conn: psycopg.Connection,
                                   prompt: "PromptMessage") -> None:
        # The write is VERSION-CONDITIONED against the live game row: the
        # SELECT yields no row when the game has moved past the prompt's
        # version, so nothing is inserted and the upsert never fires. This
        # closes the delivery-window race ATOMICALLY for every delivery path
        # at once (HTTP batch, scheduler view sink, reminder sink): a commit
        # landing between the delivery's staleness check and this save makes
        # the save a no-op, instead of persisting a prompt row for a version
        # the durable state has left.
        conn.execute(
            "INSERT INTO prompt_messages (game_id, player_id, message_ref, "
            "game_version, text, delivered_at) "
            "SELECT %s, %s, %s, %s, %s, %s FROM games "
            "WHERE game_id = %s AND version = %s "
            "ON CONFLICT (game_id, player_id) DO UPDATE SET "
            "message_ref = EXCLUDED.message_ref, "
            "game_version = EXCLUDED.game_version, "
            "text = EXCLUDED.text, "
            "delivered_at = EXCLUDED.delivered_at "
            "WHERE (prompt_messages.game_version, prompt_messages.delivered_at) "
            "< (EXCLUDED.game_version, EXCLUDED.delivered_at)",
            (prompt.game_id, prompt.player_id, prompt.message_ref,
             prompt.game_version, prompt.text, prompt.delivered_at,
             prompt.game_id, prompt.game_version),
        )

    def delete_prompt_message(self, game_id: str, player_id: str,
                               message_ref: str | None = None) -> None:
        """Forget a player's recorded DM prompt.

        The recovery half of `upsert_prompt_message`: a stored post id can
        stop being updatable (a player deletes the bot's DM post, or the
        platform expires it), and every later rewrite against it fails
        identically. Clearing it lets the next delivered prompt re-establish
        the row. Never raises; idempotent; `games.version` untouched.
        Postcondition: `message_ref`, when given, PREDICATES the delete on the
        loaded row still being that post — a concurrent delivery may have
        upserted a fresher prompt between this row's load and its failed
        rewrite, and an unpredicated delete would forget the LIVE row, leaving
        that prompt's next typed turn with nothing to retire.
        """
        with self.connection() as conn, conn.transaction():
            self._delete_prompt_message_sql(conn, game_id, player_id,
                                            message_ref)

    def _delete_prompt_message_sql(self, conn: psycopg.Connection,
                                   game_id: str, player_id: str,
                                   message_ref: str | None) -> None:
        if message_ref is None:
            conn.execute(
                "DELETE FROM prompt_messages "
                "WHERE game_id = %s AND player_id = %s", (game_id, player_id))
            return
        conn.execute(
            "DELETE FROM prompt_messages "
            "WHERE game_id = %s AND player_id = %s AND message_ref = %s",
            (game_id, player_id, message_ref))

    def delete_installation(self, installation_id: str) -> int:
        """Remove an installation and every game and seat referencing it.

        Postcondition: returns the row count deleted. The DELETE cascades
        through the tables that DECLARE a foreign key on it — `games`, and
        transitively `plays`, `deadlines`, `board_messages` and
        `prompt_messages` (all keyed on
        `games.game_id ON DELETE CASCADE`).

        NOT covered, stated because the postcondition here used to claim it
        was: `audit_log` and `event_receipts` declare NO foreign key at all
        (migration 0001 — `audit_log.actor_id` and `.game_id` are bare TEXT).
        So `audit_log` rows carrying the installation's users in `actor_id`
        SURVIVE a full install delete, as do their `event_receipts`. The old
        wording — "leaves no row referencing the installation's users" — was
        provably false, and req~data.privacy~1 is not discharged by this method
        alone. Erasing the audit trail is a separate decision (it is the record
        of who did what, which is the point of an audit log) and is not made
        here; this docstring's job is to stop the method being read as though
        it had been.

        Checks out a pooled connection and wraps its write in
        `with conn.transaction():`, committing standalone.
        """
        with self.connection() as conn, conn.transaction():
            return self._delete_installation_sql(conn, installation_id)

    def _delete_installation_sql(self, conn: psycopg.Connection,
                                 installation_id: str) -> int:
        cur = conn.execute(
            "DELETE FROM installations WHERE installation_id = %s",
            (installation_id,),
        )
        return cur.rowcount

    def anonymize_player(self, player_id: str, installation_id: str) -> int:
        """Replace a player's identity in `state.seats` and `state.standings`,
        preserving game history.

        Postcondition: the erasure is scoped to ONE installation — the one
        whose person is being erased. Durable identity is installation-scoped
        (migration 0009 keys the lifetime tables `(installation_id, player_id)`
        because a bare platform id collides across same-platform
        installations), so a same-id stranger in any other installation keeps
        their stats, badges, prompt rows and seats untouched.
        Postcondition: other players' records survive intact — erasure
        anonymizes seats rather than destroying shared games.
        One bounded exception: a game CREATED in the (rewrite, commit)
        window seats the player after the lock's snapshot, so its seats and
        standings keep the id live until the erasure is re-run — the re-run
        captures the new game, whose seats name the id.
        Postcondition: rewrites `state->'seats'` and the `player_id` of every
        `state->'standings'` entry the player owns (rounds, finishes and
        points stay), DELETES the player's `player_stats`,
        `player_achievements` and `prompt_messages` rows, and touches nothing
        else. The prompt rows are deleted BOTH by player key AND — for every
        game whose `seats` OR `standings` still names the player, a set that
        includes a game the player left before erasure — only among rows
        whose stored text names the player: every delivered TURN prompt
        stores its full rendered text, and that text embeds the roster, which
        renders every OTHER seat's player id verbatim — so another
        recipient's roster-bearing row for a shared game names the erased
        player as surely as their own row does, and deleting only the
        player-keyed rows would leave that identity sitting in a table a
        later typed-turn rewrite republishes into the recipient's DM.
        Picker rows are spared: a taxation picker is a TURN_PROMPT row
        whose text carries the picker words and the recipient's own hand, a
        revolution prompt one of fixed choice text, and neither carries the
        roster — so a picker names nobody, and erasing it would strand the
        recipient's in-place prompt retirement on their
        next typed answer.
        Postcondition: every game row the rewrite touches gets
        `version = version + 1` in the SAME statement as its state rewrite,
        so a turn already in flight against the pre-erasure version FAILS
        its optimistic-lock CAS and writes nothing back — no in-flight
        commit can restore the pre-erasure identity under the old version.
        Postcondition: the transaction takes its locks in TURN-COMMIT ORDER
        — the affected games rows FIRST (`SELECT ... FOR UPDATE`), the
        child-row deletes second, the rewrite last. A turn commit locks the
        games row before folding any stats or achievements, so once the
        erasure holds the games lock no in-flight fold can insert rows for
        the erased player, and the inverted lock order that deadlocked the
        delete-first shape cannot arise. Every future child table of a game
        follows the same order.
        Returns the number of game rows changed — the deleted per-player rows
        are not counted, because that number is the answer to "how much history
        was rewritten".

        The three per-player tables are DELETED rather than anonymized because
        they are the only rows in the schema that outlive a game: a lifetime
        counter carries no shared history for another player to lose, and an
        anonymized career row would keep an erased player's record readable
        forever under a name nobody could challenge. A prompt row dies with its
        game via cascade; deleting it here covers the games still live at
        erasure time, whose stored prompt text still names the player — the
        player-keyed delete alone cannot, because other recipients' rows name
        the player too. `delete_installation`
        needs no change for them — both tables cascade from `installations`.

        `audit_log` rows keep naming the player: the audit trail is the record
        of who did what, which is the point of an audit log, and erasing it
        is a separate decision this method does not make. That residual
        keeps req~data.privacy~1's gate skipped rather than satisfied by a
        docstring.

        Checks out a pooled connection and wraps its write in
        `with conn.transaction():`, committing standalone.
        """
        with self.connection() as conn, conn.transaction():
            return self._anonymize_player_sql(conn, player_id, installation_id)

    def _anonymize_player_sql(self, conn: psycopg.Connection,
                              player_id: str, installation_id: str) -> int:
        # The seats-OR-standings predicate is shared verbatim by the lock
        # below and the rewrite at the end — the lock's set is captured while
        # the predicate still names the player; the rewrite deliberately
        # re-derives from state (its fresh statement snapshot catches creates
        # committed between the lock and the rewrite, which the captured set
        # structurally cannot), so the sets agree in the ordinary case and
        # only the rewrite's is live at rewrite time.
        # Locked FIRST and in turn-commit order — a turn's CAS takes this row's
        # lock before folding any per-player rows, so holding it here blocks
        # every fold that could re-insert erased rows, and no delete-first
        # lock inversion can deadlock the two transactions. The locked ids
        # are CAPTURED here, while the predicate still names the player, and
        # drive BOTH roster-text deletes: re-deriving the set from `state`
        # after the rewrite would read this transaction's own anonymized
        # state and match zero games. The rewrite below deliberately
        # re-derives its own set from state instead — its fresh statement
        # snapshot catches creates the captured set structurally cannot.
        # A game CREATED for the erased player after this lock's snapshot is
        # not in the captured set; the rewrite below takes its own fresh
        # statement snapshot (READ COMMITTED) and rewrites any such game
        # committed before it runs. A create committing between the rewrite
        # and this transaction's commit is the family's accepted residual —
        # NOT at-rest like the delivery upsert's (never re-published): that
        # game's seats and standings keep the erased id, so its later boards
        # and prompts publish the id again until the operator re-runs the
        # erasure (the re-run captures the new game: its seats name the id).
        # The window is sub-second on an operator path, and closing it
        # outright would mean serializing creates against erasures.
        locked = conn.execute(
            "SELECT game_id FROM games WHERE installation_id = %s "
            "AND (state->'seats' ? %s "
            "OR EXISTS (SELECT 1 FROM jsonb_array_elements("
            "COALESCE(state->'standings', '[]'::jsonb)) s "
            "WHERE s->>'player_id' = %s)) FOR UPDATE",
            (installation_id, player_id, player_id)).fetchall()
        game_ids = [row[0] for row in locked]
        conn.execute(
            "DELETE FROM player_achievements "
            "WHERE installation_id = %s AND player_id = %s",
            (installation_id, player_id))
        conn.execute(
            "DELETE FROM prompt_messages WHERE player_id = %s "
            "AND game_id IN (SELECT game_id FROM games "
            "WHERE installation_id = %s)",
            (player_id, installation_id))
        # The roster-text delete drives off the CAPTURED game ids: every
        # delivered TURN prompt embeds the roster, so OTHER recipients' rows
        # in a shared game name the erased player as surely as their own row
        # does — and the rewrite path re-publishes that text into their DM
        # on the next typed turn. Matching standings-bearing games too (they
        # are in the captured set by construction) covers a game the player
        # left before erasure, whose `seats` no longer names them while
        # `standings` still does. Scoped to rows whose text actually names
        # the player: a taxation picker is a TURN_PROMPT row whose text
        # carries the picker words and the recipient's own hand, a
        # revolution prompt one of fixed choice text, and neither carries
        # the roster — erasing either would strand the recipient's
        # in-place prompt retirement on their next typed answer. LIKE is
        # safe here: platform user ids carry no LIKE wildcards (Mattermost
        # is 26 lowercase alphanumerics, Slack is uppercase-and-digits), so
        # the pattern cannot over-match. The player-keyed delete above
        # stays: it takes the player's OWN rows in every game regardless of
        # that game's state shape.
        conn.execute(
            "DELETE FROM prompt_messages WHERE game_id = ANY(%s) "
            "AND text LIKE '%%' || %s || '%%'",
            (game_ids, player_id))
        conn.execute(
            "DELETE FROM player_stats "
            "WHERE installation_id = %s AND player_id = %s",
            (installation_id, player_id))
        cur = conn.execute(
            # One statement per game: the seats rewrite, the standings
            # rewrite and the version bump land atomically, so no in-flight
            # commit can interleave between them.
            "UPDATE games SET version = version + 1, state = jsonb_set("
            "CASE WHEN state ? 'standings' THEN jsonb_set(state, '{standings}', "
            "(SELECT COALESCE(jsonb_agg(CASE WHEN s->>'player_id' = %s "
            "THEN jsonb_set(s, '{player_id}', '\"anonymized\"'::jsonb) "
            "ELSE s END), '[]'::jsonb) "
            "FROM jsonb_array_elements(state->'standings') s)) "
            "ELSE state END, "
            "'{seats}', "
            "(SELECT COALESCE(jsonb_agg(CASE WHEN s = to_jsonb(%s::text) "
            "THEN '\"anonymized\"'::jsonb ELSE s END), "
            "COALESCE(state->'seats', '[]'::jsonb)) "
            "FROM jsonb_array_elements(COALESCE(state->'seats', '[]'::jsonb)) s)) "
            "WHERE installation_id = %s "
            "AND (state->'seats' ? %s "
            "OR EXISTS (SELECT 1 FROM jsonb_array_elements("
            "COALESCE(state->'standings', '[]'::jsonb)) s "
            "WHERE s->>'player_id' = %s))",
            (player_id, player_id, installation_id, player_id, player_id),
        )
        # Post-boundary sweep of the per-player tables, keyed
        # `(installation, player)`: anything a writer shape that bypasses the
        # games lock inserted between the head deletes and the rewrite is
        # still swept before the commit. The games lock already covers every
        # fold the store runs today.
        conn.execute(
            "DELETE FROM player_achievements "
            "WHERE installation_id = %s AND player_id = %s",
            (installation_id, player_id))
        conn.execute(
            "DELETE FROM player_stats "
            "WHERE installation_id = %s AND player_id = %s",
            (installation_id, player_id))
        # The prompt rows join the sweep because their writer does not take
        # the games lock EXPLICITLY: `upsert_prompt_message`'s version-
        # conditioned SELECT is a plain MVCC read. Its INSERT still takes
        # the prompt→games foreign key's KEY SHARE lock, which conflicts
        # with this transaction's FOR UPDATE — so a delivery for a captured
        # game cannot commit inside the erasure window at all; one blocked
        # behind the FK commits after the erasure and is the family's
        # irreducible at-rest residual (permanently below the typed-turn
        # rewrite's exact-version guard, never re-published) — the sweep's
        # captured-set drive is the defense in depth that also takes any
        # row the head delete's earlier statement snapshot could not see.
        # The roster-text leg drives off the CAPTURED game ids: re-deriving
        # the set from `state` here would read this transaction's own
        # anonymized rewrite and match zero games.
        conn.execute(
            "DELETE FROM prompt_messages WHERE player_id = %s "
            "AND game_id IN (SELECT game_id FROM games "
            "WHERE installation_id = %s)",
            (player_id, installation_id))
        conn.execute(
            "DELETE FROM prompt_messages WHERE game_id = ANY(%s) "
            "AND text LIKE '%%' || %s || '%%'",
            (game_ids, player_id))
        return cur.rowcount


_MIGRATION_LOCK_KEY = 0x0DA1_4017
"""Fixed advisory-lock key serializing `apply_migrations` across processes.

Advisory locks live in one flat, database-wide namespace shared with every
other application on the same PostgreSQL instance, so the value only has to be
unlikely to collide. Nothing may reuse it for another purpose."""

_MIGRATION_LOCK_TIMEOUT_SECONDS = 60.0
"""The code-owned budget for every acquisition a migration run makes past
the connect: the advisory lock itself (via bounded `pg_try_advisory_lock`
retries) and any DDL statement's wait behind an external transaction (via
the session's `lock_timeout`). Generous for real migrations but finite: a
release that cannot acquire must FAIL (and abort the deploy) rather than
hang boot/pre-deploy until someone runs `pg_terminate_backend`."""


def _connect_redacted(config: AppConfig, *, autocommit: bool) -> psycopg.Connection:
    """A short-lived release/boot-time connection whose failure never echoes
    the DSN.

    `Repository.connect` owns this postcondition for the pool, but the two
    direct connects below run BEFORE any pool exists — `build_app` migrates
    first, and `migrate.main` never builds one — so a driver error here would
    otherwise carry the conninfo it was handed, credentials included, straight
    into the retained deploy log via `boot.construction_error` or
    `migrate.failed` (req~sec.errors-logging~1). Same message shape as
    `Repository.connect`, so both failure paths read identically to an
    operator.

    Every boot/release database acquisition is bounded by an
    application-owned deadline before the process can serve traffic or block
    a deploy: the pool path waits at most `_CONNECT_TIMEOUT_SECONDS`, and
    this direct path passes the same bound as libpq's `connect_timeout`
    (psycopg3 forwards it as a connection parameter, and an explicit
    parameter overrides a DSN-embedded one), so a blackholed or slow
    DATABASE_URL cannot hang boot or Railway's preDeploy outside the
    intended bound. The acquisitions that follow the connect — the
    migration advisory lock and the DDL waits inside it — are bounded at
    their call site in `apply_migrations` under `_MIGRATION_LOCK_TIMEOUT_SECONDS`.
    """
    try:
        return psycopg.connect(config.database_url, autocommit=autocommit,
                               connect_timeout=int(_CONNECT_TIMEOUT_SECONDS))
    except Exception as exc:
        raise RuntimeError(
            "DATABASE_URL is unusable: "
            f"{type(exc).__name__}: "
            f"{redact_dsn(str(exc), config.database_url)}"
        ) from exc


def _acquire_migration_lock(conn: psycopg.Connection) -> None:
    """Take the migration advisory lock, bounded by `_MIGRATION_LOCK_TIMEOUT_SECONDS`.

    Bounded `pg_try_advisory_lock` retries instead of the blocking
    `pg_advisory_lock`: the lock is the release serialization point every
    boot and pre-deploy queues on, and an unbounded wait there hangs the
    release silently — a bounded failure aborts it loudly instead.
    """
    deadline = time.monotonic() + _MIGRATION_LOCK_TIMEOUT_SECONDS
    while True:
        acquired = conn.execute(
            "SELECT pg_try_advisory_lock(%s)", (_MIGRATION_LOCK_KEY,),
        ).fetchone()[0]
        if acquired:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError(
                "migration advisory lock not acquired within "
                f"{_MIGRATION_LOCK_TIMEOUT_SECONDS:.0f}s — an orphaned "
                "migration session may still hold it (pg_terminate_backend)")
        time.sleep(0.2)


def apply_migrations(config: AppConfig, migrations_dir: Path) -> int:
    """Apply pending migrations as an explicit release step.

    Precondition: run before the new process serves traffic, never lazily on
    first request.
    Postcondition: returns the number applied; on failure the schema remains at
    a known version and the release aborts.
    Postcondition: concurrent callers serialize, so each file is applied exactly
    once and no caller aborts on the loser's duplicate. Railway's preDeploy runs
    once per DEPLOY, but every replica then runs `build_app -> apply_migrations`
    on boot, so `numReplicas > 1` — one config field, no code review — races
    them. Without the lock both read `applied` before either commits, both
    compute the same `pending`, and the loser's DDL raises and kills its boot.
    Even the `CREATE TABLE IF NOT EXISTS` below is not atomic in PostgreSQL, so
    the lock is taken before it, not merely before the `applied` read.

    The lock is SESSION-scoped, deliberately not `pg_advisory_xact_lock`:
    the loop commits between files, and a transaction-scoped lock would
    release at the first commit and re-expose every remaining file. It is
    taken with BOUNDED `pg_try_advisory_lock` retries — a blocking
    `pg_advisory_lock` waits forever, and an orphaned holder (a migration
    process platform-killed without a FIN: the server keeps its session
    until TCP keepalives reap it, hours under typical OS defaults) would
    hang every boot and pre-deploy release until manual
    `pg_terminate_backend`. Closing the connection releases it, including on
    the failure path — `with psycopg.connect(...)` guarantees that.

    Uses a short-lived direct connection, not the request pool: migration runs
    at release/boot time, single-threaded within a process, so it needs no pool.
    """
    with _connect_redacted(config, autocommit=False) as conn:
        _acquire_migration_lock(conn)
        # A migration's DDL queued behind an external long-running
        # transaction would otherwise hold the advisory lock — and every
        # replica booting behind it — for that transaction's duration. The
        # session lock_timeout makes that wait fail inside the same budget.
        conn.execute(
            "SELECT set_config('lock_timeout', %s, false)",
            (f"{_MIGRATION_LOCK_TIMEOUT_SECONDS:.0f}s",))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version INTEGER PRIMARY KEY, "
            "applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
        )
        conn.commit()
        rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
        applied = {row[0] for row in rows}
        pending = sorted(
            path for path in migrations_dir.glob("*.sql")
            if int(path.name.split("_", 1)[0]) not in applied
        )
        count = 0
        for path in pending:
            version = int(path.name.split("_", 1)[0])
            sql = path.read_text(encoding="utf-8")
            try:
                conn.execute(sql)
                conn.execute(
                    "INSERT INTO schema_migrations (version) VALUES (%s)",
                    (version,),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            count += 1
        return count


def schema_version(config: AppConfig) -> int:
    """The migration version currently applied to the database.

    Uses a short-lived direct connection, not the request pool: this runs at
    release/boot time, single-threaded, so it needs no pool.
    """
    with _connect_redacted(config, autocommit=True) as conn:
        exists = conn.execute(
            "SELECT to_regclass('schema_migrations')"
        ).fetchone()
        if exists is None or exists[0] is None:
            return 0
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
        ).fetchone()
        return int(row[0]) if row else 0
