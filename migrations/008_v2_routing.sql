-- v2.1 routing tables (see docs/CRYPTO.md section 4).
--
-- Additive: these tables sit next to the v1 tables (devices, token_subscriptions,
-- mailbox, ...). Nothing in v1 is dropped or altered. Safe to run on a database
-- that already has data, and safe to run twice (IF NOT EXISTS; every constraint
-- is inline, so a second run never tries to add one again).
--
-- Privacy: no table records a sender, a device or a time of day. A slot knows
-- only its card route, its number (1 or 2), a hash of its secret and a sealed
-- (encrypted) push address the server cannot open without the notify request.
--
-- Expiry (privacy invariant 5). A later cleanup run removes:
--   slots           after 180 days (created_date)
--   slot_mailbox    after 30 days  (created_date)
--   burned_routes   after 180 days (burned_date)
--   used_campaigns  after the 30-day send window (used_date)
-- Date indexes for that cleanup are added by the cleanup run, not here.
--
-- gen_random_uuid() is built in from PostgreSQL 13 (as in 001 and 004).

CREATE TABLE IF NOT EXISTS slots (
    route_id            CHAR(64)    NOT NULL,
    n                   SMALLINT    NOT NULL,
    slot_hash           CHAR(64)    NOT NULL,
    sealed_push         TEXT        NOT NULL,
    created_date        DATE        NOT NULL DEFAULT CURRENT_DATE,
    dead_since          DATE,
    sends_day           DATE,
    sends_day_count     INT         NOT NULL DEFAULT 0,
    sends_window_start  DATE,
    sends_window_count  INT         NOT NULL DEFAULT 0,

    PRIMARY KEY (route_id, n),
    CONSTRAINT slots_n_range CHECK (n IN (1, 2)),
    CONSTRAINT slots_route_id_hex CHECK (route_id ~ '^[0-9a-f]{64}$'),
    CONSTRAINT slots_slot_hash_hex CHECK (slot_hash ~ '^[0-9a-f]{64}$'),
    CONSTRAINT slots_slot_hash_key UNIQUE (slot_hash),
    CONSTRAINT slots_sealed_push_len CHECK (length(sealed_push) = 380)
);

CREATE TABLE IF NOT EXISTS slot_mailbox (
    id            UUID        NOT NULL DEFAULT gen_random_uuid(),
    route_id      CHAR(64)    NOT NULL,
    n             SMALLINT    NOT NULL,
    payload       TEXT        NOT NULL,
    created_date  DATE        NOT NULL DEFAULT CURRENT_DATE,

    PRIMARY KEY (id),
    CONSTRAINT slot_mailbox_payload_len CHECK (length(payload) = 380),
    CONSTRAINT slot_mailbox_slot_fk FOREIGN KEY (route_id, n)
        REFERENCES slots (route_id, n) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_slot_mailbox_route_n ON slot_mailbox (route_id, n);

CREATE TABLE IF NOT EXISTS burned_routes (
    route_id     CHAR(64)  NOT NULL,
    burned_date  DATE      NOT NULL DEFAULT CURRENT_DATE,

    PRIMARY KEY (route_id)
);

CREATE TABLE IF NOT EXISTS used_campaigns (
    campaign_id  UUID  NOT NULL,
    used_date    DATE  NOT NULL DEFAULT CURRENT_DATE,

    PRIMARY KEY (campaign_id)
);
