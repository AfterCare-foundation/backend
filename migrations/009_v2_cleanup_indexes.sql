-- Date indexes for the v2 expiry cleanup (see docs/CRYPTO.md section 4, privacy invariant 5).
--
-- Additive and safe to run twice (IF NOT EXISTS). Run it after 008. The cleanup code
-- works without these indexes, so it may be applied before or after the deploy.
-- Plain CREATE INDEX on purpose: the v2 tables are small, and CONCURRENTLY cannot
-- run inside a transaction (as a migration runner may wrap this file).

CREATE INDEX IF NOT EXISTS idx_slots_created_date ON slots (created_date);
CREATE INDEX IF NOT EXISTS idx_slot_mailbox_created_date ON slot_mailbox (created_date);
CREATE INDEX IF NOT EXISTS idx_burned_routes_burned_date ON burned_routes (burned_date);
CREATE INDEX IF NOT EXISTS idx_used_campaigns_used_date ON used_campaigns (used_date);
