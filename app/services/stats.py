# app/services/stats.py
#
# Anonymous usage counts for reporting (partners, community, investors).
#
# One row per day and metric in `daily_stats`: a name and a number, nothing
# else. No device, card hash, STI type or location is ever passed in here,
# so the table can be kept after the 180-day cleanup.
#
# Counting must never break the app: a failure is logged (error type only)
# and the request carries on.

import logging

import asyncpg

logger = logging.getLogger(__name__)

# A new metric of either kind must be added to the expected list in tests/test_published_stats.py.
# Events (a number added each time it happens)
FIRST_OPEN_TODAY = "first_open_today"              # v2: a phone says it opened the app for the first time today
FIRST_OPEN_THIS_MONTH = "first_open_this_month"  # v2: ... this month
NEW_INSTALLS = "new_installs"                    # v2: a phone says this is its first install
SLOTS_JOINED = "slots_joined"                    # v2: a slot is created on a card
DEVICES_NEW = "devices_new"                      # first time a device registers
CODES_JOINED = "codes_joined"                    # a device joins a code
PAIRINGS_COMPLETED = "pairings_completed"        # a code reaches its second device
NOTIFY_TAPS = "notify_taps"                      # Notify taps that reached someone
MESSAGES_SENT = "messages_sent"                  # messages put in mailboxes
DELIVERIES_NO_RECIPIENT = "deliveries_no_recipient"  # Notify for a code nobody else is on yet
MESSAGES_COLLECTED = "messages_collected"        # messages the app confirmed
MESSAGES_EXPIRED = "messages_expired"            # messages nobody collected in time
PUSHES_OK = "pushes_ok"
PUSHES_FAILED = "pushes_failed"
PUSHES_DEAD = "pushes_dead"                      # provider said the token is gone
BREAKER_TRIPS = "breaker_trips"                  # v2: a global hourly circuit breaker tripped (once per breaker per hour)
SLOTS_EXPIRED = "slots_expired"                 # v2: a slot reached the 180-day limit
WAKE_RETRIES_DROPPED = "wake_retries_dropped"    # v2: a failed wake was not queued for retry (queue full)
WAKE_RETRIES_GIVEN_UP = "wake_retries_given_up"  # v2: a wake failed on every retry for about a day
DELETE_REQUESTS = "delete_requests"              # "delete my data"
SUBSCRIPTIONS_EXPIRED = "subscriptions_expired"  # reached the 180-day limit
TOKENS_WIPED = "tokens_wiped"                    # dead push tokens erased (subscription kept)
# A delivery alert email of this kind went out today; the once-a-day marker (app/services/alerts.py).
ALERTS_SENT_PUSH_FAILURES = "alerts_sent_push_failures"
ALERTS_SENT_BREAKER = "alerts_sent_breaker"
ALERTS_SENT_JOB_FAILED = "alerts_sent_job_failed"

# Snapshots (the day's value is set, not added to)
# A new snapshot metric must also be added to the IN (...) list in
# migrations/010_published_stats.sql, or the published view will sum it.
ACTIVE_CODES = "active_codes"
ACTIVE_DEVICES = "active_devices"
WAITING_MESSAGES = "waiting_messages"


async def bump(conn: asyncpg.Connection, metric: str, n: int = 1) -> None:
    """Add n to today's count for this metric."""
    if n <= 0:
        return
    try:
        # A nested transaction is a savepoint: a failure here cannot abort
        # the transaction of the request that called us.
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO daily_stats (day, metric, value)
                VALUES (CURRENT_DATE, $1, $2)
                ON CONFLICT (day, metric) DO UPDATE SET value = daily_stats.value + EXCLUDED.value
                """,
                metric,
                n,
            )
    except Exception as exc:
        logger.error("Stats failed: %s", type(exc).__name__)


async def record_snapshot(conn: asyncpg.Connection) -> None:
    """Today's totals right now. Safe to run more than once a day."""
    try:
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO daily_stats (day, metric, value)
                SELECT CURRENT_DATE, m.metric, m.value FROM (
                    SELECT $1::text AS metric, COUNT(DISTINCT et_hash)::bigint AS value FROM token_subscriptions
                    UNION ALL SELECT $2, COUNT(*) FROM devices
                    UNION ALL SELECT $3, COUNT(*) FROM mailbox
                ) m
                ON CONFLICT (day, metric) DO UPDATE SET value = EXCLUDED.value
                """,
                ACTIVE_CODES,
                ACTIVE_DEVICES,
                WAITING_MESSAGES,
            )
    except Exception as exc:
        logger.error("Stats snapshot failed: %s", type(exc).__name__)
