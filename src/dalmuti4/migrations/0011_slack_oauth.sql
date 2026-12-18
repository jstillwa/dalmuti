-- 0011: per-workspace Slack OAuth.
--
-- A second `slack_installations` table (the slack_sdk shape) would create two
-- identity spaces that drift, so the real token lands on the row that already
-- is the game-side identity. `bot_token_ref` keeps its meaning: the opaque v1
-- reference (`config:slack`) for a row that self-installed under the configured
-- token, `oauth:slack` for one that installed itself through OAuth. The real
-- token lives in its own column, so no consumer has to sniff a prefix to tell
-- which kind of row it is looking at.
--
-- PLAINTEXT, deliberately. The game data already lives in this Postgres, so the
-- incremental exposure is a dump yielding live per-workspace credentials — a
-- genuinely new class. The mitigation is operational (the database is not
-- internet-reachable; backups are the existing restic set), and pgcrypto can be
-- layered on later without a schema change, which is why the column carries the
-- token rather than a reference to somewhere else.
ALTER TABLE installations ADD COLUMN bot_token TEXT;
ALTER TABLE installations ADD COLUMN bot_user_id TEXT;
ALTER TABLE installations ADD COLUMN is_active BOOLEAN NOT NULL DEFAULT TRUE;

-- Only rows holding a real token are worth an index: `deactivate_slack_token`
-- looks a dead token up here, and every v1 row (bot_token NULL) is excluded.
CREATE INDEX installations_bot_token
    ON installations (bot_token) WHERE bot_token IS NOT NULL;

-- The server-side half of the OAuth state double bind: one row per issued
-- state, single-use, judged against the DATABASE clock so the app and the
-- database can never disagree about whether it has expired. Rows are swept by
-- the insert that mints the next state (see Repository.create_slack_oauth_state),
-- so the table is capped at insert-rate x 600s.
CREATE TABLE slack_oauth_states (
    state      TEXT PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
