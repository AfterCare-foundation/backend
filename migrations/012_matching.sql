-- v3 matching (see docs/CRYPTO.md section 5). One step, founders' decision.
--
-- This file drops every v1 and v2.1 routing table and creates the v3 tables.
-- It cannot be undone: take a backup first (README: Scalingo order). The drops
-- are IF EXISTS because a hosted database may never have had 008-011.
-- daily_stats and the published_stats view are kept. Safe to run twice.
--
-- Privacy (invariant 2): no column links a device to an inbox, a card or
-- another device. No table records a sender. The server stores no sender
-- credential and no sender counts.
--
-- Each table, why it exists, and what deletes it (invariant 5):
--   devices3         device_id_hash: address the phone. credential_hash: prove
--                    updates and "delete my data". push_token, platform, lang:
--                    send the push. last_seen: expiry.
--                    Deleted by: "delete my data"; 180 days unseen.
--   waiting_cards    route_id: find the card on the second scan. box_1, box_2:
--                    the swapped contacts, locked with a key the server lacks.
--                    pickup_hash_1/2: only the scanner can collect or confirm.
--                    Deleted by: each box when its receiver confirms; the row
--                    when both have; 180 days.
--   burned_cards     route_id_hash: refuse a third scan. Only a hash.
--                    Deleted by: 180 days.
--   inboxes          inbox_id: where messages are stored. secret_hash: only the
--                    owner reads or confirms.
--                    Deleted by: "delete my data" (the phone lists its inboxes);
--                    180 days.
--   inbox_messages   payload: a 380-char locked alert.
--                    Deleted by: confirm after fetch; with its inbox; 30 days.
--   used_campaigns3  campaign_id: refuse a repeated send. No device id.
--                    Deleted by: 30 days.
--
-- No CASCADE on the DROP: an unexpected dependent object should fail loudly and
-- roll the whole file back.
-- gen_random_uuid() is built in from PostgreSQL 13 (as in 001 and 004).

BEGIN;

-- Added with migration 014. 014 renames devices3 to devices, and the DROP below
-- names a table called devices (the v1 one). Once 014 has run, re-running this
-- file would drop the live device table. cards_waiting exists only after 014.
DO $$
BEGIN
    IF to_regclass('cards_waiting') IS NOT NULL THEN
        RAISE EXCEPTION 'migration 012 must not run after 014: it would drop the devices table';
    END IF;
END $$;

DROP TABLE IF EXISTS
    slot_mailbox, slots, burned_routes, used_campaigns,
    mailbox, token_subscriptions, notification_campaigns, burned_codes,
    pending_notifications, campaign_contacts, devices;

CREATE TABLE IF NOT EXISTS devices3 (
    device_id_hash  CHAR(64)    NOT NULL,
    credential_hash CHAR(64)    NOT NULL,
    push_token      TEXT        NOT NULL,
    platform        VARCHAR(7)  NOT NULL,
    lang            TEXT        NOT NULL DEFAULT 'en',
    created_date    DATE        NOT NULL DEFAULT CURRENT_DATE,
    last_seen       DATE        NOT NULL DEFAULT CURRENT_DATE,

    PRIMARY KEY (device_id_hash),
    CONSTRAINT devices3_device_id_hash_hex CHECK (device_id_hash ~ '^[0-9a-f]{64}$'),
    CONSTRAINT devices3_credential_hash_hex CHECK (credential_hash ~ '^[0-9a-f]{64}$'),
    CONSTRAINT devices3_platform_check CHECK (platform IN ('ios', 'android')),
    CONSTRAINT devices3_lang_check CHECK (lang IN ('en', 'de'))
);

CREATE INDEX IF NOT EXISTS idx_devices3_last_seen ON devices3 (last_seen);

CREATE TABLE IF NOT EXISTS waiting_cards (
    route_id       CHAR(64)  NOT NULL,
    box_1          TEXT,
    box_2          TEXT,
    pickup_hash_1  CHAR(64)  NOT NULL,
    pickup_hash_2  CHAR(64),
    created_date   DATE      NOT NULL DEFAULT CURRENT_DATE,

    PRIMARY KEY (route_id),
    CONSTRAINT waiting_cards_route_id_hex CHECK (route_id ~ '^[0-9a-f]{64}$'),
    CONSTRAINT waiting_cards_box_1_len CHECK (box_1 IS NULL OR length(box_1) = 380),
    CONSTRAINT waiting_cards_box_2_len CHECK (box_2 IS NULL OR length(box_2) = 380),
    CONSTRAINT waiting_cards_pickup_1_hex CHECK (pickup_hash_1 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT waiting_cards_pickup_2_hex CHECK (pickup_hash_2 IS NULL OR pickup_hash_2 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT waiting_cards_slot_2_proof CHECK (box_2 IS NULL OR pickup_hash_2 IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS idx_waiting_cards_created ON waiting_cards (created_date);

CREATE TABLE IF NOT EXISTS burned_cards (
    route_id_hash  CHAR(64)  NOT NULL,
    burned_date    DATE      NOT NULL DEFAULT CURRENT_DATE,

    PRIMARY KEY (route_id_hash),
    CONSTRAINT burned_cards_hash_hex CHECK (route_id_hash ~ '^[0-9a-f]{64}$')
);

CREATE INDEX IF NOT EXISTS idx_burned_cards_burned ON burned_cards (burned_date);

CREATE TABLE IF NOT EXISTS inboxes (
    inbox_id      CHAR(64)  NOT NULL,
    secret_hash   CHAR(64)  NOT NULL,
    created_date  DATE      NOT NULL DEFAULT CURRENT_DATE,

    PRIMARY KEY (inbox_id),
    CONSTRAINT inboxes_inbox_id_hex CHECK (inbox_id ~ '^[0-9a-f]{64}$'),
    CONSTRAINT inboxes_secret_hash_hex CHECK (secret_hash ~ '^[0-9a-f]{64}$')
);

CREATE INDEX IF NOT EXISTS idx_inboxes_created ON inboxes (created_date);

CREATE TABLE IF NOT EXISTS inbox_messages (
    id            UUID      NOT NULL DEFAULT gen_random_uuid(),
    inbox_id      CHAR(64)  NOT NULL REFERENCES inboxes (inbox_id) ON DELETE CASCADE,
    payload       TEXT      NOT NULL,
    created_date  DATE      NOT NULL DEFAULT CURRENT_DATE,

    PRIMARY KEY (id),
    CONSTRAINT inbox_messages_payload_len CHECK (length(payload) = 380)
);

CREATE INDEX IF NOT EXISTS idx_inbox_messages_inbox ON inbox_messages (inbox_id);
CREATE INDEX IF NOT EXISTS idx_inbox_messages_created ON inbox_messages (created_date);

CREATE TABLE IF NOT EXISTS used_campaigns3 (
    campaign_id  UUID  NOT NULL,
    used_date    DATE  NOT NULL DEFAULT CURRENT_DATE,

    PRIMARY KEY (campaign_id)
);

CREATE INDEX IF NOT EXISTS idx_used_campaigns3_used ON used_campaigns3 (used_date);

COMMIT;
