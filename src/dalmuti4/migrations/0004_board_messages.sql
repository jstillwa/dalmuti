-- 0004: board_messages carries the public board's platform message id.
-- req~ux.presentation~1 requires "a public channel game board updated in
-- place", and req~dom.dalmuti4.rendering~1 requires a render produced from a
-- version older than the stored one be discarded "rather than overwrite a
-- newer board". Both need the message id and the version it last carried;
-- nothing persisted either before, so the board could only ever have been a
-- fresh post. One row per game (the PK), replaced on each delivered board.
CREATE TABLE board_messages (
    game_id      TEXT PRIMARY KEY REFERENCES games(game_id) ON DELETE CASCADE,
    channel_id   TEXT NOT NULL,
    message_ref  TEXT NOT NULL,
    game_version INTEGER NOT NULL
);
