-- 0002: a channel holds at most one LIVE game (lobby or active), not just active.
DROP INDEX IF EXISTS one_active_game_per_channel;
CREATE UNIQUE INDEX one_live_game_per_channel
    ON games (channel_id) WHERE status IN ('lobby', 'active');
