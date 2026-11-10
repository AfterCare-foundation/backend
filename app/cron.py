# app/cron.py
#
# Background jobs. Each job runs inside one transaction that first takes a
# PostgreSQL transaction-level advisory lock, so at most one app process runs
# each job at a time. The lock ends with the transaction, even on an error, so
# it can never stay behind on a pooled connection.

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import app.database as database
from app.config import settings
from app.services import alerts, stats
from app.services.push import PUSH_DEAD_TOKEN, PUSH_OK, send_push, wake_all
from app.services.tokens import mark_dead
from app.services.v2_flow import SEND_WINDOW_DAYS

logger = logging.getLogger(__name__)

DISPATCH_INTERVAL_SECONDS = 15 * 60
CLEANUP_INTERVAL_SECONDS = 24 * 60 * 60

LOCK_DISPATCH = 87001
LOCK_CLEANUP = 87002


async def dispatch_wakeups():
    """
    Retry lock-screen pushes that failed. The messages themselves are already
    safe in the mailbox; this only buzzes the phone. Tries for about a day
    (today and yesterday), and never calls a token the provider called dead.
    """
    async with database.pool.acquire() as conn:
        # The transaction stays open while the pushes run. That is accepted:
        # each push is limited to WAKE_TIMEOUT_SECONDS, so the wait is at most
        # about ceil(devices / WAKE_CONCURRENCY) * 10 s.
        async with conn.transaction():
            locked = await conn.fetchval("SELECT pg_try_advisory_xact_lock($1)", LOCK_DISPATCH)
            if not locked:
                return
            devices = await conn.fetch(
                """
                SELECT DISTINCT ON (m.push_id_hash)
                       m.push_id_hash, s.push_token, s.platform, d.lang
                FROM mailbox m
                JOIN token_subscriptions s ON s.push_id_hash = m.push_id_hash
                JOIN devices d ON d.push_id_hash = m.push_id_hash
                WHERE m.wake_pending
                  AND m.created_date >= CURRENT_DATE - 1
                  AND s.dead_since IS NULL
                ORDER BY m.push_id_hash
                """
            )
            if not devices:
                return

            logger.info("Retrying %s wake-up push(es)", len(devices))
            results = await wake_all(
                [(d["push_token"], d["platform"], d["lang"]) for d in devices],
                send=send_push,
            )
            for d, result in zip(devices, results, strict=True):
                await stats.bump(
                    conn,
                    stats.PUSHES_OK if result == PUSH_OK
                    else stats.PUSHES_DEAD if result == PUSH_DEAD_TOKEN
                    else stats.PUSHES_FAILED,
                )
                if result == PUSH_DEAD_TOKEN:
                    await mark_dead(conn, d["push_id_hash"], d["push_token"])
                elif result == PUSH_OK:
                    await conn.execute(
                        "UPDATE mailbox SET wake_pending = FALSE WHERE push_id_hash = $1",
                        d["push_id_hash"],
                    )


async def cleanup_expired_subscriptions():
    async with database.pool.acquire() as conn:
        async with conn.transaction():
            locked = await conn.fetchval("SELECT pg_try_advisory_xact_lock($1)", LOCK_CLEANUP)
            if not locked:
                return
            cutoff = datetime.now(timezone.utc).date() - timedelta(days=settings.subscription_ttl_days)
            result = await conn.execute(
                """
                DELETE FROM token_subscriptions
                WHERE (et_hash, push_id_hash) IN (
                    SELECT et_hash, push_id_hash FROM token_subscriptions
                    WHERE created_date < $1
                    FOR UPDATE SKIP LOCKED
                )
                """,
                cutoff,
            )
            deleted = result.split()[-1]
            if int(deleted) > 0:
                logger.info("TTL cleanup: deleted %s expired subscription(s)", deleted)
            await stats.bump(conn, stats.SUBSCRIPTIONS_EXPIRED, int(deleted))

            # Burned codes: by now the other holder's subscription has expired too.
            await conn.execute("DELETE FROM burned_codes WHERE burned_date < $1", cutoff)

            # Tokens the provider reported dead and the app never fixed: wipe the
            # token but keep the subscription until its normal 180-day end, so the
            # device moves back with /update-push-id and the code stays occupied.
            dead_cutoff = datetime.now(timezone.utc).date() - timedelta(days=settings.dead_token_grace_days)
            result = await conn.execute(
                """
                UPDATE token_subscriptions SET push_token = ''
                WHERE (et_hash, push_id_hash) IN (
                    SELECT et_hash, push_id_hash FROM token_subscriptions
                    WHERE dead_since IS NOT NULL AND dead_since < $1 AND push_token <> ''
                    FOR NO KEY UPDATE SKIP LOCKED
                )
                """,
                dead_cutoff,
            )
            wiped = result.split()[-1]
            if int(wiped) > 0:
                logger.info("Dead-token cleanup: wiped %s token(s)", wiped)
            await stats.bump(conn, stats.TOKENS_WIPED, int(wiped))

            # Messages nobody fetched in time.
            result = await conn.execute(
                """
                DELETE FROM mailbox
                WHERE id IN (
                    SELECT id FROM mailbox
                    WHERE created_date < CURRENT_DATE - $1::int
                    FOR UPDATE SKIP LOCKED
                )
                """,
                settings.mailbox_ttl_days,
            )
            await stats.bump(conn, stats.MESSAGES_EXPIRED, int(result.split()[-1]))

            # v2 tables (invariant 5). Messages first, so an expiring slot's messages are
            # counted here rather than silently removed by the foreign key cascade.
            # Every expiry write here skips rows a live request holds (SKIP LOCKED); a
            # skipped row goes on the next daily run, so the job never waits in a lock cycle.
            result = await conn.execute(
                """
                DELETE FROM slot_mailbox
                WHERE id IN (
                    SELECT id FROM slot_mailbox
                    WHERE created_date < CURRENT_DATE - $1::int
                       OR (route_id, n) IN (SELECT route_id, n FROM slots WHERE created_date < CURRENT_DATE - $2::int)
                    FOR UPDATE SKIP LOCKED
                )
                """,
                settings.mailbox_ttl_days,
                settings.subscription_ttl_days,
            )
            await stats.bump(conn, stats.MESSAGES_EXPIRED, int(result.split()[-1]))

            result = await conn.execute(
                """
                DELETE FROM slots
                WHERE (route_id, n) IN (
                    SELECT route_id, n FROM slots
                    WHERE created_date < CURRENT_DATE - $1::int
                    FOR UPDATE SKIP LOCKED
                )
                """,
                settings.subscription_ttl_days,
            )
            if int(result.split()[-1]) > 0:
                logger.info("TTL cleanup: deleted %s expired slot(s)", result.split()[-1])
            await stats.bump(conn, stats.SLOTS_EXPIRED, int(result.split()[-1]))

            # By now the partner's slot, created before the burn, has expired too.
            await conn.execute(
                "DELETE FROM burned_routes WHERE burned_date < CURRENT_DATE - $1::int",
                settings.subscription_ttl_days,
            )

            # A campaign older than the send window can't pass the window counter anyway.
            await conn.execute(
                "DELETE FROM used_campaigns WHERE used_date < CURRENT_DATE - $1::int",
                SEND_WINDOW_DAYS,
            )

            campaign_cutoff = datetime.now(timezone.utc) - timedelta(days=settings.notify_rate_limit_days)  # campaigns only matter inside the rate-limit window
            await conn.execute(
                "DELETE FROM notification_campaigns WHERE created_at < $1",
                campaign_cutoff,
            )

            # Orphan devices: lock the candidates first (a subscription or message insert
            # needs a key-share lock on the device, so it then waits on us, never the
            # reverse), then re-check on fresh snapshots so a subscription that committed
            # a moment ago keeps its device. Their messages used to go by cascade.
            orphan_ids = [
                r["push_id_hash"]
                for r in await conn.fetch(
                    """
                    SELECT push_id_hash FROM devices
                    WHERE created_date < $1
                      AND push_id_hash NOT IN (SELECT DISTINCT push_id_hash FROM token_subscriptions)
                    FOR UPDATE SKIP LOCKED
                    """,
                    cutoff,
                )
            ]
            if orphan_ids:
                await conn.execute(
                    """
                    DELETE FROM mailbox
                    WHERE id IN (
                        SELECT m.id FROM mailbox m
                        WHERE m.push_id_hash = ANY($1::char(64)[])
                          AND NOT EXISTS (SELECT 1 FROM token_subscriptions s WHERE s.push_id_hash = m.push_id_hash)
                        FOR UPDATE SKIP LOCKED
                    )
                    """,
                    orphan_ids,
                )
                await conn.execute(
                    """
                    DELETE FROM devices d
                    WHERE d.push_id_hash = ANY($1::char(64)[])
                      AND NOT EXISTS (SELECT 1 FROM token_subscriptions s WHERE s.push_id_hash = d.push_id_hash)
                      AND NOT EXISTS (SELECT 1 FROM mailbox m WHERE m.push_id_hash = d.push_id_hash)
                    """,
                    orphan_ids,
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


async def run_dispatcher():
    while True:
        await run_job_once("dispatch_wakeups", dispatch_wakeups)
        await asyncio.sleep(DISPATCH_INTERVAL_SECONDS)


async def run_cleanup():
    while True:
        await run_job_once("cleanup_expired_subscriptions", cleanup_expired_subscriptions)
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
