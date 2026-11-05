"""Expiry cleanup of the v2 tables (migration 009 and app/cron.py)."""

import asyncio
from pathlib import Path

import asyncpg
import pytest

from tests.conftest import TEST_DATABASE_URL

MIGRATION = Path(__file__).resolve().parent.parent / "migrations" / "009_v2_cleanup_indexes.sql"
INDEXES = (
    "idx_slots_created_date",
    "idx_slot_mailbox_created_date",
    "idx_burned_routes_burned_date",
    "idx_used_campaigns_used_date",
)


async def _apply_migration():
    conn = await asyncpg.connect(TEST_DATABASE_URL)
    try:
        await conn.execute(MIGRATION.read_text(encoding="utf-8"))
    finally:
        await conn.close()


@pytest.fixture(scope="module", autouse=True)
def migration_009():
    asyncio.run(_apply_migration())  # through the guarded TEST_DATABASE_URL only


def test_migration_creates_the_indexes_and_runs_twice(client):
    from tests.conftest import sql

    asyncio.run(_apply_migration())
    names = sql("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'").split("\n")
    assert set(INDEXES) <= set(names)
