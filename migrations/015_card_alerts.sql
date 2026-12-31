-- Alerts left with a waiting card.
--
-- When a sender's partner has not scanned the card yet, there is no inbox to
-- address. The sender's phone leaves the locked alert with the card instead, and
-- the second scan hands it over. Without this the sender's phone would have to
-- come back later to send it.
--
-- Privacy:
--   card_alerts      route_id: the waiting card it was left with (the row in
--                    cards_waiting already holds it). payload: a 380-char locked
--                    alert, opened only with a key made from the card's token.
--                    created_date: expiry. No device, no inbox, no pickup secret.
--                    New knowledge for the server: "an alert waits on this card".
--                    Deleted by: the second phone's confirm; a withdrawal by
--                    either phone; with its card row; 30 days.
--
-- UNIQUE (route_id, payload): a request sent again after a lost answer stores
-- nothing twice.
-- Run it directly before deploying the code that uses it. The old code ignores
-- the table. Safe to run twice.

BEGIN;

CREATE TABLE IF NOT EXISTS card_alerts (
    id            UUID      NOT NULL DEFAULT gen_random_uuid(),
    route_id      CHAR(64)  NOT NULL,
    payload       TEXT      NOT NULL,
    created_date  DATE      NOT NULL DEFAULT CURRENT_DATE,

    PRIMARY KEY (id),
    CONSTRAINT card_alerts_route_id_fkey
        FOREIGN KEY (route_id) REFERENCES cards_waiting (route_id) ON DELETE CASCADE,
    CONSTRAINT card_alerts_route_payload_key UNIQUE (route_id, payload),
    CONSTRAINT card_alerts_payload_len CHECK (length(payload) = 380)
);

CREATE INDEX IF NOT EXISTS idx_card_alerts_created ON card_alerts (created_date);

COMMIT;
