-- 0006: games.game_code — a short, sayable name for a game, beside the hex id.
--
-- The turn prompt prints a token for a player to retype from their DM, and a
-- `uuid4().hex` is 32 characters nobody carries across to a keyboard. The code
-- is an IDENTIFIER only: naming a game grants nothing that holding a seat does
-- not already grant, so a short guessable token is safe here.
--
-- The three statements are ordered, and the order is load-bearing.

ALTER TABLE games ADD COLUMN game_code TEXT;

-- BACKFILL FIRST. A game mid-flight when this deploys must come out of it with
-- a code, or the one table actually being played gets the worst of both: hints
-- that promise a code and an id that is all it has.
--
-- Assigned POSITIONALLY, never randomly. A random backfill can mint the same
-- code twice and then fail the unique index below, aborting a release over a
-- vanity column; row_number gives every live game a distinct (word, number)
-- pair by construction, so this cannot collide with itself. The words are a
-- subset of `dalmuti4.gamecode.WORDS` — SQL cannot import it, so the copy is
-- inlined here and `tests/test_game_codes.py` holds the two against each other.
UPDATE games AS g
SET game_code = numbered.code
FROM (
    SELECT
        game_id,
        (ARRAY['ace', 'bay', 'cub', 'den', 'elm', 'fig', 'gem', 'hut',
               'ink', 'jay', 'keg', 'log', 'moa', 'nut', 'oak', 'pea',
               'ray', 'sun', 'tea', 'urn', 'van', 'wok', 'yak', 'zoo'])
            [1 + ((row_number() OVER (ORDER BY game_id) - 1) % 24)::int]
        || lpad((100 + ((row_number() OVER (ORDER BY game_id) - 1) / 24))::text,
                3, '0') AS code
    FROM games
    WHERE status IN ('lobby', 'active') AND game_code IS NULL
) AS numbered
WHERE g.game_id = numbered.game_id;

-- PARTIAL, on the same predicate `load_by_channel` and `load_live_game` read
-- through. A code is unique among LIVE games only, which is what lets an ended
-- game release its code back to the namespace and keeps codes short enough to
-- stay memorable. It is also the backstop for a mint RACE: the pre-insert
-- check in `commands.mint_game_code` cannot see a concurrent creation, so two
-- creations can choose one code, and this makes the loser fail loudly for its
-- retry loop to absorb rather than silently sharing a name.
CREATE UNIQUE INDEX one_live_game_code
    ON games (game_code)
    WHERE game_code IS NOT NULL AND status IN ('lobby', 'active');
