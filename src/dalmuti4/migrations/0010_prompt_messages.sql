-- 0010: prompt_messages carries each player's current DM turn-prompt post id,
-- text and version, so a TYPED play/pass/tax can rewrite the spent prompt in
-- place. A button press rewrites the prompt via the interaction response (the
-- pressed message is identified by the payload); a typed slash command has no
-- such binding, so without this row the spent prompt keeps its live buttons
-- and the player has no durable record of what they played. One row per
-- (game, player): a player holds one live prompt at a time, replaced on each
-- delivery. `text` is stored so the rewrite can append the outcome to the
-- prompt's own words without a second platform round-trip to re-read the post.
-- `delivered_at` is the delivery's ordering stamp in epoch seconds: the
-- platform server's own timestamp for the delivered post when the reply
-- carries one (Mattermost `create_at` divided down from ms, Slack `ts`), else
-- the capturing process's completion clock. Two same-version deliveries
-- racing for one player (a `status` re-send against a reminder) order by
-- which post reached the player LAST — the row follows the newest visible
-- post even within one version, where the version alone is a tie; the floor
-- is strict, so an equal stamp cannot replace (identical content, and the
-- challenger cannot prove it is the newer visible post).
CREATE TABLE prompt_messages (
    game_id      TEXT NOT NULL REFERENCES games(game_id) ON DELETE CASCADE,
    player_id    TEXT NOT NULL,
    message_ref  TEXT NOT NULL,
    game_version INTEGER NOT NULL,
    text         TEXT NOT NULL,
    delivered_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (game_id, player_id)
);
