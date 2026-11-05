-- published_stats: the ONLY source for numbers shown outside the team
-- (partners, investors, the website). The raw daily_stats table is for the team.
-- A daily count of 1 on a known date can point at the one person who did it;
-- this view cannot (privacy invariant 6). Three rules:
--   1. Months that have ended only. An open month taken twice, days apart,
--      could be subtracted to recover a small daily count.
--   2. Monthly only. Do not add a weekly view without a separate decision:
--      month total minus the published weeks would recover a suppressed cell.
--   3. Values under 5 are left out (not shown as 0, which would say "nothing happened").
-- Event metrics are summed over the month; the three snapshot metrics take the
-- month's maximum. A new snapshot metric must be added to the IN (...) list below.
-- Safe to re-run. No table is changed.

CREATE OR REPLACE VIEW published_stats AS
SELECT month, metric, value
FROM (
    SELECT
        date_trunc('month', day::timestamp)::date AS month,
        metric,
        (CASE WHEN metric IN ('active_codes', 'active_devices', 'waiting_messages')
              THEN MAX(value)
              ELSE SUM(value)
         END)::bigint AS value
    FROM daily_stats
    -- ended months only: the current month is still open
    WHERE day < date_trunc('month', CURRENT_DATE::timestamp)::date
    GROUP BY 1, 2
) m
WHERE value >= 5 -- smallest count we publish; smaller ones are left out, not shown as 0
;
