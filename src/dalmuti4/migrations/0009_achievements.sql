-- 0009: per-player lifetime statistics and badge claims
-- (req~dom.dalmuti4.achievements~1).
--
-- The first two tables in this schema that outlive a game. Everything before
-- them hangs off `games` and dies with it; a lifetime tally is by definition
-- cross-game, so it takes its own identity key and its own erasure path.
--
-- Keyed (installation_id, player_id), not on the bare player id: D-025
-- ratifies channel-scoped identity for a LIVE game only and warns that a bare
-- player id assumes one credential set per platform. A second Mattermost
-- server would collide two strangers' careers into one row, so the
-- installation qualifier is here from the first migration rather than added
-- after the collision. Both tables cascade from `installations`, which is what
-- makes uninstalling an erasure and leaves `delete_installation` unchanged.

-- `stats` is a JSONB dict, not a column per counter. The catalog names 34
-- counters today and a future badge names more; a wide row would cost a
-- migration per badge and would put the meaning of a counter in the schema,
-- where `achievements.py` — which is the only thing that can say what
-- "last_streak_best" means — cannot reach it. The three merge rules (sum,
-- greater-of, streak event) run in `achievements.apply_delta` under the row
-- lock instead, and this matches how the project already stores the game
-- itself (`games.state`).
CREATE TABLE player_stats (
    installation_id TEXT NOT NULL REFERENCES installations(installation_id) ON DELETE CASCADE,
    player_id       TEXT NOT NULL,
    stats           JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (installation_id, player_id)
);

-- `claim_seq` orders unlocks; `earned_at` cannot. One commit can claim several
-- badges at once, and every row in one transaction carries the same now(), so
-- the timestamps tie and "the badge you just unlocked" is unrecoverable from
-- them. A sequence advances per ROW, so max(claim_seq) is always the latest
-- claim. OWNED BY the column so it drops with the table and restarts with
-- `TRUNCATE ... RESTART IDENTITY`.
CREATE SEQUENCE player_achievement_claim_seq;

-- The primary key is the concurrency arbiter, not just an index: two
-- transactions that both qualify one badge race an
-- `INSERT ... ON CONFLICT DO NOTHING RETURNING key`, and only the one that
-- actually inserted gets a row back. That is the licence to announce, so the
-- player is told once however many commits cross the bar together.
CREATE TABLE player_achievements (
    installation_id TEXT NOT NULL REFERENCES installations(installation_id) ON DELETE CASCADE,
    player_id       TEXT NOT NULL,
    key             TEXT NOT NULL,
    claim_seq       BIGINT NOT NULL DEFAULT nextval('player_achievement_claim_seq'),
    earned_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (installation_id, player_id, key)
);

ALTER SEQUENCE player_achievement_claim_seq OWNED BY player_achievements.claim_seq;
