-- v2.1 key box (see docs/CRYPTO.md section 4, "Key box").
--
-- Purpose: each phone seals its push address with a key of its own and hands
-- that key to its partner once, locked with a key derived from the card. This
-- column holds that locked key ("key box", exactly 380 Base64 characters) on
-- the slot that owns it, until the partner has picked it up.
--
-- Expiry (privacy invariant 5): the box is set to NULL when the partner
-- confirms pickup (POST /v2/keys/confirm), and is deleted with its slot
-- (/v2/forget, or the 180-day slot cleanup). No new cleanup is needed.
--
-- Nullable on purpose: slots created before 011 and boxes already collected
-- are NULL.
--
-- Additive and safe to run twice: when the column already exists, PostgreSQL
-- skips the whole ADD COLUMN clause, inline CHECK included. Run it before the
-- code that uses it: without the column, v2 join and inbox answer 500.

ALTER TABLE slots ADD COLUMN IF NOT EXISTS key_box TEXT CHECK (key_box IS NULL OR length(key_box) = 380);
