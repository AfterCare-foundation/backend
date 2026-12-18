"""Migration 014 (table names) on a scratch schema with 012 and 013 applied and rows present."""

import asyncio
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from tests.conftest import TEST_DATABASE_URL, sha256_hex

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
H = sha256_hex("x")
BLOB = "A" * 380
CAMPAIGN = "6f9619ff-8b86-d011-b42d-00c04fc964ff"

OLD_NAMES = ("devices3", "waiting_cards", "burned_cards", "used_campaigns3")
NEW_TABLES = {"devices", "cards_waiting", "cards_burned", "inboxes", "inbox_messages", "campaigns_used", "daily_stats"}
NEW_OBJECTS = {
    "devices_pkey", "devices_device_id_hash_hex", "devices_credential_hash_hex", "devices_platform_check",
    "devices_lang_check", "idx_devices_last_seen",
    "cards_waiting_pkey", "cards_waiting_route_id_hex", "cards_waiting_box_1_len", "cards_waiting_box_2_len",
    "cards_waiting_pickup_1_hex", "cards_waiting_pickup_2_hex", "cards_waiting_slot_2_proof",
    "idx_cards_waiting_created",
    "cards_burned_pkey", "cards_burned_hash_hex", "idx_cards_burned_burned",
    "campaigns_used_pkey", "idx_campaigns_used_used",
}

def _read(name):
    return (MIGRATIONS / name).read_text(encoding="utf-8")


async def _in_schema(work):
    conn = await asyncpg.connect(TEST_DATABASE_URL)
    schema = f"m014_{uuid4().hex[:12]}"
    try:
        await conn.execute(f"CREATE SCHEMA {schema}")
        try:
            await conn.execute(f"SET search_path TO {schema}")
            for name in ("007_daily_stats.sql", "012_matching.sql", "013_inbox_id_hash.sql"):
                await conn.execute(_read(name))
            return await work(conn)
        finally:
            await conn.execute("SET search_path TO public")
            await conn.execute(f"DROP SCHEMA {schema} CASCADE")
    finally:
        await conn.close()


async def _seed(conn):
    await conn.execute(
        "INSERT INTO devices3 (device_id_hash, credential_hash, push_token, platform, lang) VALUES ($1, $2, 'tok', 'ios', 'de')",
        H, sha256_hex("c"),
    )
    await conn.execute(
        "INSERT INTO waiting_cards (route_id, box_1, box_2, pickup_hash_1, pickup_hash_2) VALUES ($1, $2, $2, $1, $1)", H, BLOB
    )
    await conn.execute("INSERT INTO burned_cards (route_id_hash) VALUES ($1)", H)
    await conn.execute("INSERT INTO inboxes (inbox_id_hash, secret_hash) VALUES ($1, $1)", H)
    await conn.execute("INSERT INTO inbox_messages (inbox_id_hash, payload) VALUES ($1, $2)", H, BLOB)
    await conn.execute("INSERT INTO used_campaigns3 (campaign_id) VALUES ($1)", CAMPAIGN)
    await conn.execute("INSERT INTO daily_stats (day, metric, value) VALUES (CURRENT_DATE, 'new_installs', 7)")


async def _state(conn):
    tables = {r["tablename"] for r in await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")}
    objects = {
        r["n"]
        for r in await conn.fetch(
            "SELECT conname AS n FROM pg_constraint WHERE connamespace = current_schema()::regnamespace "
            "AND contype <> 'n' "  # PostgreSQL 18 lists NOT NULL constraints here, named after the table at creation
            "UNION SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()"
        )
    }
    data = {
        "devices": [tuple(r) for r in await conn.fetch("SELECT device_id_hash, credential_hash, push_token, platform, lang FROM devices")],
        "cards_waiting": [tuple(r) for r in await conn.fetch("SELECT route_id, box_1, box_2, pickup_hash_1, pickup_hash_2 FROM cards_waiting")],
        "cards_burned": [r[0] for r in await conn.fetch("SELECT route_id_hash FROM cards_burned")],
        "campaigns_used": [str(r[0]) for r in await conn.fetch("SELECT campaign_id FROM campaigns_used")],
        "inbox_messages": [tuple(r) for r in await conn.fetch("SELECT inbox_id_hash, payload FROM inbox_messages")],
        "stats": await conn.fetchval("SELECT value FROM daily_stats WHERE metric = 'new_installs'"),
    }
    return tables, objects, data


def test_014_renames_everything_keeps_the_rows_and_is_harmless_twice():
    async def work(conn):
        await _seed(conn)
        script = _read("014_table_names.sql")
        await conn.execute(script)
        first = await _state(conn)
        await conn.execute(script)  # a second run changes nothing
        second = await _state(conn)
        # the renamed CHECK constraint still rejects bad data, under its new name
        with pytest.raises(asyncpg.CheckViolationError) as bad:
            await conn.execute(
                "INSERT INTO devices (device_id_hash, credential_hash, push_token, platform) VALUES ('nope', $1, 't', 'ios')", H
            )
        return first, second, bad.value.constraint_name

    first, second, constraint = asyncio.run(_in_schema(work))
    tables, objects, data = first
    assert first == second
    assert tables == NEW_TABLES
    assert NEW_OBJECTS <= objects
    assert not any(old in name for name in objects for old in OLD_NAMES), sorted(objects)
    assert constraint == "devices_device_id_hash_hex"
    assert data["devices"] == [(H, sha256_hex("c"), "tok", "ios", "de")]
    assert data["cards_waiting"] == [(H, BLOB, BLOB, H, H)]
    assert data["cards_burned"] == [H]
    assert data["campaigns_used"] == [CAMPAIGN]
    assert data["inbox_messages"] == [(H, BLOB)]
    assert data["stats"] == 7


def test_014_rolls_back_when_a_new_name_is_already_taken():
    async def work(conn):
        await _seed(conn)
        await conn.execute("CREATE TABLE devices (x int)")
        with pytest.raises(asyncpg.PostgresError):
            await conn.execute(_read("014_table_names.sql"))
        await conn.execute("ROLLBACK")  # the failed script leaves its transaction open
        old_still_there = await conn.fetchval("SELECT count(*) FROM devices3")
        others_untouched = await conn.fetchval("SELECT to_regclass('waiting_cards') IS NOT NULL")
        return old_still_there, others_untouched

    assert asyncio.run(_in_schema(work)) == (1, True)


def test_012_refuses_to_run_after_014_and_leaves_the_data():
    async def work(conn):
        await _seed(conn)
        await conn.execute(_read("014_table_names.sql"))
        with pytest.raises(asyncpg.PostgresError) as err:
            await conn.execute(_read("012_matching.sql"))
        await conn.execute("ROLLBACK")  # the failed script leaves its transaction open
        return str(err.value), await conn.fetchval("SELECT count(*) FROM devices")

    message, devices = asyncio.run(_in_schema(work))
    assert "must not run after 014" in message
    assert devices == 1
