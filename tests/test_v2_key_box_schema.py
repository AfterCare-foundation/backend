"""Schema of the key box column (migrations/011_v2_key_box.sql)."""

import asyncio
from pathlib import Path

import asyncpg

from tests.conftest import TEST_DATABASE_URL, sha256_hex, wipe_db

MIGRATION = Path(__file__).resolve().parent.parent / "migrations" / "011_v2_key_box.sql"
INSERT = "INSERT INTO slots (route_id, n, slot_hash, sealed_push, key_box) VALUES ($1, 1, $2, $3, $4)"
COLUMNS = (
    "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
    "WHERE table_name = 'slots' ORDER BY column_name"
)
CHECKS = (
    "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = 'slots'::regclass AND contype = 'c' "
    "ORDER BY 1"
)


async def _with_conn(work):
    conn = await asyncpg.connect(TEST_DATABASE_URL)
    try:
        return await work(conn)
    finally:
        await conn.close()


def _insert(box):
    async def work(conn):
        try:
            await conn.execute(INSERT, sha256_hex("r"), sha256_hex("h"), "A" * 380, box)
        except asyncpg.PostgresError as exc:
            return type(exc).__name__
        return None

    wipe_db()
    try:
        return asyncio.run(_with_conn(work))
    finally:
        wipe_db()


def test_wrong_lengths_are_refused_and_380_or_null_pass():
    assert _insert("A" * 379) == "CheckViolationError"
    assert _insert("A" * 381) == "CheckViolationError"
    assert _insert("A" * 380) is None
    assert _insert(None) is None


def test_running_the_migration_twice_changes_nothing():
    async def snapshot(conn):
        return [list(map(tuple, await conn.fetch(COLUMNS))), [tuple(r) for r in await conn.fetch(CHECKS)]]

    async def run(conn):
        await conn.execute(MIGRATION.read_text(encoding="utf-8"))

    before = asyncio.run(_with_conn(snapshot))
    asyncio.run(_with_conn(run))
    asyncio.run(_with_conn(run))
    assert asyncio.run(_with_conn(snapshot)) == before
    assert any(row[0] == "key_box" for row in before[0])


def test_a_row_inserted_without_the_column_has_a_null_box():
    async def work(conn):
        await conn.execute(
            "INSERT INTO slots (route_id, n, slot_hash, sealed_push) VALUES ($1, 1, $2, $3)",
            sha256_hex("r"),
            sha256_hex("h"),
            "A" * 380,
        )
        return await conn.fetchval("SELECT key_box FROM slots")

    wipe_db()
    try:
        assert asyncio.run(_with_conn(work)) is None
    finally:
        wipe_db()
