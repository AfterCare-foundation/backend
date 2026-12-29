# app/cron.py
#
# Background jobs. Each job runs inside one transaction that first takes a
# PostgreSQL transaction-level advisory lock, so at most one app process runs
# each job at a time. The lock ends with the transaction, even on an error, so
# it can never stay behind on a pooled connection.
#
# Logging rule: counts and job names only, never an id, hash, token or payload.

import asyncio
import logging

import app.database as database
from app.config import settings
from app.services import alerts, stats

logger = logging.getLogger(__name__)

CLEANUP_INTERVAL_SECONDS = 24 * 60 * 60

LOCK_CLEANUP = 87002


async def cleanup_expired_subscriptions():
    """Expire every v3 table at its TTL (invariant 5).

    Every delete picks its rows with FOR UPDATE SKIP LOCKED: a row a live
    request holds is skipped and goes on the next daily run, so the job never
    waits in a lock cycle.
    """
    async with database.pool.acquire() as conn:
        async with conn.transaction():
            locked = await conn.fetchval("SELECT pg_try_advisory_xact_lock($1)", LOCK_CLEANUP)
            if not locked:
                return
            long_ttl = settings.subscription_ttl_days
            short_ttl = settings.mailbox_ttl_days

            # Messages first, so the ones that expire with their inbox are counted here
            # rather than silently removed by the foreign key cascade.
            result = await conn.execute(
                """
                DELETE FROM inbox_messages
                WHERE id IN (
                    SELECT id FROM inbox_messages
                    WHERE created_date < CURRENT_DATE - $1::int
                       OR inbox_id_hash IN (SELECT inbox_id_hash FROM inboxes WHERE created_date < CURRENT_DATE - $2::int)
                    FOR UPDATE SKIP LOCKED
                )
                """,
                short_ttl,
                long_ttl,
            )
            expired = int(result.split()[-1])

            # The same for alerts left with a card nobody else scanned.
            result = await conn.execute(
                """
                DELETE FROM card_alerts
                WHERE id IN (
                    SELECT id FROM card_alerts
                    WHERE created_date < CURRENT_DATE - $1::int
                       OR route_id IN (SELECT route_id FROM cards_waiting WHERE created_date < CURRENT_DATE - $2::int)
                    FOR UPDATE SKIP LOCKED
                )
                """,
                short_ttl,
                long_ttl,
            )
            await stats.bump(conn, stats.MESSAGES_EXPIRED, expired + int(result.split()[-1]))

            await conn.execute(
                """
                DELETE FROM inboxes
                WHERE inbox_id_hash IN (
                    SELECT inbox_id_hash FROM inboxes
                    WHERE created_date < CURRENT_DATE - $1::int
                    FOR UPDATE SKIP LOCKED
                )
                """,
                long_ttl,
            )

            result = await conn.execute(
                """
                DELETE FROM cards_waiting
                WHERE route_id IN (
                    SELECT route_id FROM cards_waiting
                    WHERE created_date < CURRENT_DATE - $1::int
                    FOR UPDATE SKIP LOCKED
                )
                """,
                long_ttl,
            )
            await stats.bump(conn, stats.SLOTS_EXPIRED, int(result.split()[-1]))

            await conn.execute(
                """
                DELETE FROM cards_burned
                WHERE route_id_hash IN (
                    SELECT route_id_hash FROM cards_burned
                    WHERE burned_date < CURRENT_DATE - $1::int
                    FOR UPDATE SKIP LOCKED
                )
                """,
                long_ttl,
            )

            await conn.execute(
                """
                DELETE FROM devices
                WHERE device_id_hash IN (
                    SELECT device_id_hash FROM devices
                    WHERE last_seen < CURRENT_DATE - $1::int
                    FOR UPDATE SKIP LOCKED
                )
                """,
                long_ttl,
            )

            await conn.execute(
                """
                DELETE FROM campaigns_used
                WHERE campaign_id IN (
                    SELECT campaign_id FROM campaigns_used
                    WHERE used_date < CURRENT_DATE - $1::int
                    FOR UPDATE SKIP LOCKED
                )
                """,
                short_ttl,
            )

            # Today's totals, taken after the cleanup.
            await stats.record_snapshot(conn)

    # After the cleanup transaction has committed: a slow mail or an alert-side
    # error can't hold up or roll back the deletions (invariant 5). Never raises.
    await alerts.check_delivery()


async def run_job_once(name, job):
    """Run one job. A crash is logged (type name only) and mailed to the founders."""
    try:
        await job()
    except Exception as exc:
        logger.error("Job %s failed: %s", name, type(exc).__name__)
        await alerts.job_failed(name, type(exc).__name__)


async def run_cleanup():
    while True:
        await run_job_once("cleanup_expired_subscriptions", cleanup_expired_subscriptions)
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
