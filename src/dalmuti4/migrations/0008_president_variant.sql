-- 0008: the 52-card variant's stored name becomes 'president'.
--
-- The name is not one the product says out loud, so it left the vocabulary
-- entirely — including `contracts.Variant`, whose values ARE the stored
-- strings. Two columns hold one of them:
--
--   games.variant             read by `store._record_from_row` as Variant(row[2])
--   games.state->>'variant'   read by every renderer and by the engine
--
-- `Variant(...)` raises ValueError on a value it does not know, so without
-- this a row written before the rename fails on load — not only for a game
-- still being played, but for every finished one the scheduler's scan, an
-- audit read or a resurrection touches. Renaming the enum without rewriting
-- the rows is what turns a display change into a read outage.
--
-- Both statements are idempotent: each matches only rows still carrying the
-- old string, so a re-run finds nothing left to do. That is what makes this
-- safe to re-apply against a database that has already had it.
--
-- The audit log is deliberately NOT rewritten. `audit_log.detail` records the
-- variant a `game.created` event named AT THE TIME, nothing reads it back, and
-- an append-only forensic record that gets edited to match today's vocabulary
-- is no longer a record of what happened.

UPDATE games
SET variant = 'president'
WHERE variant = 'asshole';

UPDATE games
SET state = jsonb_set(state, '{variant}', '"president"')
WHERE state->>'variant' = 'asshole';
