-- Store inbox ids hashed (v3 follow-up to 012).
--
-- inboxes.inbox_id and inbox_messages.inbox_id held the raw id the phone sends.
-- With a database copy, anyone could drop messages into an inbox. Both columns
-- become inbox_id_hash = SHA-256 of the 32 raw bytes, the same as device_id_hash.
-- Existing rows are converted in place with built-in functions (no pgcrypto).
--
-- Privacy (invariants 1 and 7): after this file no column holds a working inbox
-- id. The server keeps only the hash, and the phone sends the raw id with each
-- request. Deletion path is unchanged: "delete my data" (the phone lists its
-- inboxes); 180 days for inboxes; confirm, cascade or 30 days for messages.
--
-- Safe to run twice: the conversion runs only while inboxes.inbox_id exists, and
-- the second block raises an error if the end state is not reached.
-- Run it directly before deploying the code that uses it (old code breaks on
-- the renamed column). Do not re-run 012 after this: its CREATE INDEX names
-- the old column.

BEGIN;

DO $$
DECLARE
    fk_name text;
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid = to_regclass('inboxes')
          AND attname = 'inbox_id' AND attnum > 0 AND NOT attisdropped
    ) THEN
        SELECT conname INTO fk_name FROM pg_constraint
        WHERE conrelid = 'inbox_messages'::regclass AND contype = 'f';
        -- No FK found: format() fails on the NULL name and the file rolls back.
        EXECUTE format('ALTER TABLE inbox_messages DROP CONSTRAINT %I', fk_name);

        ALTER TABLE inboxes RENAME COLUMN inbox_id TO inbox_id_hash;
        ALTER TABLE inbox_messages RENAME COLUMN inbox_id TO inbox_id_hash;

        UPDATE inboxes SET inbox_id_hash = encode(sha256(decode(inbox_id_hash, 'hex')), 'hex');
        UPDATE inbox_messages SET inbox_id_hash = encode(sha256(decode(inbox_id_hash, 'hex')), 'hex');

        ALTER TABLE inbox_messages
            ADD CONSTRAINT inbox_messages_inbox_id_hash_fkey
            FOREIGN KEY (inbox_id_hash) REFERENCES inboxes (inbox_id_hash) ON DELETE CASCADE;
        ALTER TABLE inboxes RENAME CONSTRAINT inboxes_inbox_id_hex TO inboxes_inbox_id_hash_hex;
    END IF;
END $$;

DO $$
BEGIN
    IF (
        SELECT count(*) FROM pg_attribute
        WHERE attrelid IN (to_regclass('inboxes'), to_regclass('inbox_messages'))
          AND attname = 'inbox_id_hash' AND attnum > 0 AND NOT attisdropped
    ) <> 2 THEN
        RAISE EXCEPTION 'migration 013: inbox_id_hash is missing from inboxes or inbox_messages';
    END IF;
END $$;

COMMIT;
