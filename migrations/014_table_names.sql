-- Table names without numbers (v3 follow-up to 012 and 013).
--
--   devices3        -> devices
--   waiting_cards   -> cards_waiting
--   burned_cards    -> cards_burned
--   used_campaigns3 -> campaigns_used
--
-- inboxes, inbox_messages and daily_stats keep their names, and so does the
-- published_stats view. The primary keys, the CHECK constraints and the indexes
-- of the four tables are renamed to match (devices3_* -> devices_*,
-- idx_devices3_* -> idx_devices_*, and so on).
--
-- Nothing is copied or dropped: ALTER ... RENAME only changes names, so every
-- row stays. No column, type or constraint definition changes. The tables hold
-- the same data, so the retention and deletion paths in the README are as before.
--
-- Safe to run twice: each rename runs only while the old name exists. One
-- transaction: on any error nothing changes. The last block raises an error if
-- the end state is not reached.
--
-- ORDER (this file and the code do not work with each other's names):
-- run it directly before deploying the code that uses it. Between the two the
-- old code fails on every v3 route (it queries devices3 and the others), and
-- the new code fails without this file. There is no down-migration. Back up
-- first (README: Scalingo order).
-- Do not re-run 012 after this: 012 drops a table called "devices" (the v1 one),
-- which is now the v3 table. 012 refuses to run once cards_waiting exists.

BEGIN;

DO $$
DECLARE
    t   record;
    c   record;
BEGIN
    -- 1. Tables. A second run finds no old name and does nothing. If a table
    --    with the new name already exists next to the old one, stop: that is
    --    not a state this file knows how to merge.
    FOR t IN SELECT * FROM (VALUES
        ('devices3', 'devices'),
        ('waiting_cards', 'cards_waiting'),
        ('burned_cards', 'cards_burned'),
        ('used_campaigns3', 'campaigns_used')
    ) AS v(old_name, new_name)
    LOOP
        IF to_regclass(format('%I', t.old_name)) IS NOT NULL THEN
            IF to_regclass(format('%I', t.new_name)) IS NOT NULL THEN
                RAISE EXCEPTION 'migration 014: both % and % exist', t.old_name, t.new_name;
            END IF;
            EXECUTE format('ALTER TABLE %I RENAME TO %I', t.old_name, t.new_name);
        END IF;
    END LOOP;

    -- 2. Constraints (a primary key's index takes the new name with it).
    FOR c IN SELECT * FROM (VALUES
        ('devices',        'devices3_pkey',                    'devices_pkey'),
        ('devices',        'devices3_device_id_hash_hex',      'devices_device_id_hash_hex'),
        ('devices',        'devices3_credential_hash_hex',     'devices_credential_hash_hex'),
        ('devices',        'devices3_platform_check',          'devices_platform_check'),
        ('devices',        'devices3_lang_check',              'devices_lang_check'),
        ('cards_waiting',  'waiting_cards_pkey',               'cards_waiting_pkey'),
        ('cards_waiting',  'waiting_cards_route_id_hex',       'cards_waiting_route_id_hex'),
        ('cards_waiting',  'waiting_cards_box_1_len',          'cards_waiting_box_1_len'),
        ('cards_waiting',  'waiting_cards_box_2_len',          'cards_waiting_box_2_len'),
        ('cards_waiting',  'waiting_cards_pickup_1_hex',       'cards_waiting_pickup_1_hex'),
        ('cards_waiting',  'waiting_cards_pickup_2_hex',       'cards_waiting_pickup_2_hex'),
        ('cards_waiting',  'waiting_cards_slot_2_proof',       'cards_waiting_slot_2_proof'),
        ('cards_burned',   'burned_cards_pkey',                'cards_burned_pkey'),
        ('cards_burned',   'burned_cards_hash_hex',            'cards_burned_hash_hex'),
        ('campaigns_used', 'used_campaigns3_pkey',             'campaigns_used_pkey')
    ) AS v(tbl, old_name, new_name)
    LOOP
        IF EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = format('%I', c.tbl)::regclass AND conname = c.old_name
        ) THEN
            EXECUTE format('ALTER TABLE %I RENAME CONSTRAINT %I TO %I', c.tbl, c.old_name, c.new_name);
        END IF;
    END LOOP;
END $$;

-- 3. Indexes that are not constraints. IF EXISTS makes a second run a no-op.
ALTER INDEX IF EXISTS idx_devices3_last_seen    RENAME TO idx_devices_last_seen;
ALTER INDEX IF EXISTS idx_waiting_cards_created RENAME TO idx_cards_waiting_created;
ALTER INDEX IF EXISTS idx_burned_cards_burned   RENAME TO idx_cards_burned_burned;
ALTER INDEX IF EXISTS idx_used_campaigns3_used  RENAME TO idx_campaigns_used_used;

-- 4. End state. Fails (and rolls everything back) if a table or a named object is missing.
DO $$
DECLARE
    missing text;
BEGIN
    SELECT string_agg(n, ', ') INTO missing FROM unnest(ARRAY[
        'devices', 'cards_waiting', 'cards_burned', 'campaigns_used', 'inboxes', 'inbox_messages'
    ]) AS n WHERE to_regclass(format('%I', n)) IS NULL;
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'migration 014: missing table(s): %', missing;
    END IF;

    SELECT string_agg(n, ', ') INTO missing FROM unnest(ARRAY[
        'devices3', 'waiting_cards', 'burned_cards', 'used_campaigns3'
    ]) AS n WHERE to_regclass(format('%I', n)) IS NOT NULL;
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'migration 014: old table(s) still present: %', missing;
    END IF;

    SELECT string_agg(n, ', ') INTO missing FROM unnest(ARRAY[
        'devices_pkey', 'cards_waiting_pkey', 'cards_burned_pkey', 'campaigns_used_pkey',
        'idx_devices_last_seen', 'idx_cards_waiting_created', 'idx_cards_burned_burned', 'idx_campaigns_used_used'
    ]) AS n WHERE to_regclass(format('%I', n)) IS NULL;
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'migration 014: missing index(es): %', missing;
    END IF;
END $$;

COMMIT;
