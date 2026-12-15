"""The background jobs hold a transaction-level advisory lock that always ends with the job."""

import asyncio

import asyncpg
import pytest

from app import cron
from app.services.push import PUSH_DEAD_TOKEN, PUSH_FAILED, PUSH_OK
from tests.conftest import TEST_DATABASE_URL, sha256_hex, sql


async def _ok(_token):
    return PUSH_OK


async def _fail(_token):
    return PUSH_FAILED


async def _advisory_locks(key: int) -> int:
    conn = await asyncpg.connect(TEST_DATABASE_URL)
    try:
        return await conn.fetchval(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objid = $1", key
        )
    finally:
        await conn.close()


async def _scalar(query: str):
    conn = await asyncpg.connect(TEST_DATABASE_URL)
    try:
        return await conn.fetchval(query)
    finally:
        await conn.close()


async def _held_elsewhere(key: int, job, probe):
    """Run `job` while another connection holds the lock, probe, release it, run `job` again."""
    other = await asyncpg.connect(TEST_DATABASE_URL)
    try:
        tr = other.transaction()
        await tr.start()
        await other.execute("SELECT pg_advisory_xact_lock($1)", key)
        await job()
        seen = await probe()
        await tr.commit()
    finally:
        await other.close()
    await job()
    return seen


# --- v1 expiry skips rows a live request holds (invariant 5) -------------------


async def _cleanup_while_locked(lock_sql):
    """Hold `lock_sql` in an open transaction elsewhere and run the cleanup; it must finish at once."""
    holder = await asyncpg.connect(TEST_DATABASE_URL)
    try:
        tr = holder.transaction()
        await tr.start()
        await holder.execute(lock_sql)
        await asyncio.wait_for(cron.cleanup_expired_subscriptions(), 5)
        await tr.rollback()
    finally:
        await holder.close()


def _stat(metric):
    return sql(f"SELECT value FROM daily_stats WHERE metric = '{metric}'") or "0"


def _cleanup(client):
    client.portal.call(cron.cleanup_expired_subscriptions)


def _hash(device):
    return sha256_hex(f"push:{device}")


