-- 0001_initial: the Game aggregate and its append-only / idempotency children.
-- The engine's working state is games.state (JSONB); games.version is the sole
-- optimistic-lock unit. A commit writes only when the stored version matches.

CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE installations (
    installation_id TEXT PRIMARY KEY,
    platform        TEXT NOT NULL,
    workspace_id    TEXT NOT NULL,
    bot_token_ref   TEXT NOT NULL,
    installed_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE games (
    game_id         TEXT PRIMARY KEY,
    installation_id TEXT NOT NULL REFERENCES installations(installation_id) ON DELETE CASCADE,
    channel_id      TEXT NOT NULL,
    variant         TEXT NOT NULL,
    status          TEXT NOT NULL,
    version         INTEGER NOT NULL,
    round_limit     INTEGER,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    state           JSONB NOT NULL
);

-- At most one active game per channel (req~dom.dalmuti4.repository~1).
CREATE UNIQUE INDEX one_active_game_per_channel
    ON games (channel_id) WHERE status = 'active';

CREATE TABLE plays (
    game_id      TEXT NOT NULL REFERENCES games(game_id) ON DELETE CASCADE,
    round_number INTEGER NOT NULL,
    sequence     INTEGER NOT NULL,
    seat_index   INTEGER NOT NULL,
    action       TEXT NOT NULL,
    rank         INTEGER,
    count        INTEGER NOT NULL,
    played_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (game_id, round_number, sequence)
);

CREATE TABLE event_receipts (
    platform     TEXT NOT NULL,
    event_id     TEXT NOT NULL,
    game_id      TEXT NOT NULL,
    outcome      TEXT NOT NULL,
    processed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (platform, event_id)
);

CREATE TABLE deadlines (
    game_id         TEXT PRIMARY KEY REFERENCES games(game_id) ON DELETE CASCADE,
    game_version    INTEGER NOT NULL,
    awaiting_seat   INTEGER,
    reminder_due_at TIMESTAMPTZ NOT NULL,
    stall_due_at    TIMESTAMPTZ NOT NULL,
    reminders_sent  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE audit_log (
    id        BIGSERIAL PRIMARY KEY,
    event     TEXT NOT NULL,
    game_id   TEXT NOT NULL,
    actor_id  TEXT NOT NULL,
    outcome   TEXT NOT NULL,
    detail    JSONB NOT NULL DEFAULT '{}'::jsonb,
    at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
