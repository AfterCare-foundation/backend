"""Migration 013 on a scratch schema with 012 applied and rows present (never the public schema)."""

import asyncio
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from tests.conftest import TEST_DATABASE_URL, raw_hash, sha256_hex

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
BLOB = "A" * 380
RAW = [sha256_hex("inbox:one"), sha256_hex("inbox:two")]
SECRET = sha256_hex("secret")


def _read(name):
    return (MIGRATIONS / name).read_text(encoding="utf-8")


async def _in_schema(work, files=("007_daily_stats.sql", "012_matching.sql")):
    conn = await asyncpg.connect(TEST_DATABASE_URL)
    schema = f"m013_{uuid4().hex[:12]}"
    try:
        await conn.execute(f"CREATE SCHEMA {schema}")
        try:
            await conn.execute(f"SET search_path TO {schema}")
            for name in files:
                await conn.execute(_read(name))
            return await work(conn)
        finally:
            await conn.execute("SET search_path TO public")
            await conn.execute(f"DROP SCHEMA {schema} CASCADE")
    finally:
        await conn.close()


async def _state(conn):
    return {
        "inboxes": sorted(r[0] for r in await conn.fetch("SELECT inbox_id_hash FROM inboxes")),
        "messages": sorted(
            (r["inbox_id_hash"], r["payload"]) for r in await conn.fetch("SELECT inbox_id_hash, payload FROM inbox_messages")
        ),
    }


async def _with_rows(conn):
    for raw in RAW:
        await conn.execute("INSERT INTO inboxes (inbox_id, secret_hash) VALUES ($1, $2)", raw, SECRET)
    for raw, n in ((RAW[0], 2), (RAW[1], 1)):
        for i in range(n):
            await conn.execute(
                "INSERT INTO inbox_messages (inbox_id, payload) VALUES ($1, $2)", raw, BLOB[:-1] + str(i)
            )
    script = _read("013_inbox_id_hash.sql")
    await conn.execute(script)
    first = await _state(conn)
    await conn.execute(script)  # a second run changes nothing
    second = await _state(conn)
    counts = await conn.fetch(
        "SELECT i.inbox_id_hash, count(*) AS n FROM inboxes i JOIN inbox_messages m USING (inbox_id_hash) GROUP BY 1"
    )
    pk = await conn.fetchval(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'inboxes_pkey' AND conrelid = 'inboxes'::regclass"
    )
    index = await conn.fetchval("SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_inbox_messages_inbox' AND schemaname = current_schema()")
    fk = await conn.fetchval("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE contype = 'f' AND conrelid = 'inbox_messages'::regclass")
    await conn.execute("DELETE FROM inboxes WHERE inbox_id_hash = $1", raw_hash(RAW[0]))
    left = await conn.fetchval("SELECT count(*) FROM inbox_messages")
    columns = await conn.fetch(
        "SELECT attname FROM pg_attribute WHERE attrelid IN ('inboxes'::regclass, 'inbox_messages'::regclass) "
        "AND attnum > 0 AND NOT attisdropped"
    )
    return first, second, {r[0]: r[1] for r in counts}, pk, index, fk, left, {r[0] for r in columns}


def test_013_converts_rows_in_place_keeps_fk_and_indexes_and_runs_twice():
    first, second, counts, pk, index, fk, left, columns = asyncio.run(_in_schema(_with_rows))
    hashes = sorted(raw_hash(r) for r in RAW)
    assert first["inboxes"] == hashes
    assert first == second
    assert not (set(RAW) & {m[0] for m in first["messages"]})
    assert counts == {raw_hash(RAW[0]): 2, raw_hash(RAW[1]): 1}
    assert "inbox_id_hash" in pk
    assert "(inbox_id_hash)" in index
    assert "(inbox_id_hash)" in fk and "ON DELETE CASCADE" in fk
    assert left == 1  # deleting an inbox removed its two messages
    assert "inbox_id" not in columns and "inbox_id_hash" in columns


def test_013_on_an_empty_012_schema():
    async def work(conn):
        script = _read("013_inbox_id_hash.sql")
        await conn.execute(script)
        await conn.execute(script)
        return await _state(conn)

    assert asyncio.run(_in_schema(work)) == {"inboxes": [], "messages": []}


def test_013_without_the_v3_tables_raises_and_changes_nothing():
    async def work(conn):
        with pytest.raises(asyncpg.PostgresError):
            await conn.execute(_read("013_inbox_id_hash.sql"))
        await conn.execute("ROLLBACK")  # the file's own BEGIN is still open after the error
        return await conn.fetchval("SELECT count(*) FROM pg_tables WHERE schemaname = current_schema()")

    assert asyncio.run(_in_schema(work, files=("007_daily_stats.sql",))) == 1  # daily_stats only
