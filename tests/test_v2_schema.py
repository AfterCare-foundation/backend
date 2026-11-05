"""Schema limits of the v2.1 routing tables (migrations/008_v2_routing.sql)."""

import asyncio
from pathlib import Path

import asyncpg
import pytest

from tests.conftest import TEST_DATABASE_URL, sha256_hex, wipe_db

MIGRATION = Path(__file__).resolve().parent.parent / "migrations" / "008_v2_routing.sql"
BLOB = "A" * 380
TABLES = ("slots", "slot_mailbox", "burned_routes", "used_campaigns")


async def _run(statements):
    """Run statements on one connection. Returns the constraint name of the first failure, else None."""
    conn = await asyncpg.connect(TEST_DATABASE_URL)
    try:
        for statement, args in statements:
            try:
                await conn.execute(statement, *args)
            except asyncpg.PostgresError as exc:
                return type(exc).__name__, exc.constraint_name
        return None
    finally:
        await conn.close()


async def _fetch(query, *args):
    conn = await asyncpg.connect(TEST_DATABASE_URL)
    try:
        return await conn.fetch(query, *args)
    finally:
        await conn.close()


async def _apply_migration():
    conn = await asyncpg.connect(TEST_DATABASE_URL)
    try:
        await conn.execute(MIGRATION.read_text(encoding="utf-8"))
    finally:
        await conn.close()


INSERT_SLOT = "INSERT INTO slots (route_id, n, slot_hash, sealed_push) VALUES ($1, $2, $3, $4)"
INSERT_MAIL = "INSERT INTO slot_mailbox (route_id, n, payload) VALUES ($1, $2, $3)"


@pytest.fixture(autouse=True)
def schema():
    asyncio.run(_apply_migration())
    wipe_db()
    yield
    wipe_db()


def run(statements):
    return asyncio.run(_run(statements))


def slot(route, n, hash_label, blob=BLOB):
    return (INSERT_SLOT, (sha256_hex(route), n, sha256_hex(hash_label), blob))


def test_valid_rows_are_accepted():
    assert run([slot("r", 1, "h1"), slot("r", 2, "h2"), (INSERT_MAIL, (sha256_hex("r"), 1, BLOB))]) is None


def test_third_slot_is_impossible():
    assert run([slot("r", 3, "h3")]) == ("CheckViolationError", "slots_n_range")


def test_two_rows_cannot_share_route_and_n():
    assert run([slot("r", 1, "h1"), slot("r", 1, "h2")]) == ("UniqueViolationError", "slots_pkey")


def test_slot_hash_cannot_be_used_twice():
    assert run([slot("r1", 1, "same"), slot("r2", 1, "same")]) == ("UniqueViolationError", "slots_slot_hash_key")


def test_wrong_length_sealed_push_is_rejected():
    for blob in ("A" * 379, "A" * 381, ""):
        assert run([slot("r", 1, "h1", blob)]) == ("CheckViolationError", "slots_sealed_push_len")


def test_wrong_length_mailbox_payload_is_rejected():
    for blob in ("A" * 379, "A" * 381):
        wipe_db()
        result = run([slot("r", 1, "h1"), (INSERT_MAIL, (sha256_hex("r"), 1, blob))])
        assert result == ("CheckViolationError", "slot_mailbox_payload_len")


def test_route_id_and_slot_hash_must_be_lowercase_hex():
    good = sha256_hex("x")
    for bad in (good.upper(), good[:63], "g" * 64):
        assert run([(INSERT_SLOT, (bad, 1, good, BLOB))]) == ("CheckViolationError", "slots_route_id_hex")
        assert run([(INSERT_SLOT, (good, 1, bad, BLOB))]) == ("CheckViolationError", "slots_slot_hash_hex")
    too_long = run([(INSERT_SLOT, (good + "0", 1, good, BLOB))])
    assert too_long is not None and too_long[0] == "StringDataRightTruncationError"


def test_mailbox_row_needs_an_existing_slot():
    assert run([(INSERT_MAIL, (sha256_hex("nobody"), 1, BLOB))]) == ("ForeignKeyViolationError", "slot_mailbox_slot_fk")


def test_deleting_a_slot_deletes_its_mailbox_rows():
    route = sha256_hex("r")
    assert (
        run(
            [
                slot("r", 1, "h1"),
                slot("r", 2, "h2"),
                (INSERT_MAIL, (route, 1, BLOB)),
                (INSERT_MAIL, (route, 2, BLOB)),
                ("DELETE FROM slots WHERE route_id = $1 AND n = 1", (route,)),
            ]
        )
        is None
    )
    rows = asyncio.run(_fetch("SELECT n FROM slot_mailbox"))
    assert [r["n"] for r in rows] == [2]


def _snapshot():
    async def go():
        conn = await asyncpg.connect(TEST_DATABASE_URL)
        try:
            cons = await conn.fetch(
                "SELECT conrelid::regclass::text AS t, conname, pg_get_constraintdef(oid) AS d "
                "FROM pg_constraint WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2"
            )
            cols = await conn.fetch(
                "SELECT table_name, column_name, data_type, column_default FROM information_schema.columns "
                "WHERE table_schema = 'public' ORDER BY 1, ordinal_position"
            )
            idx = await conn.fetch("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' ORDER BY 1")
            counts = [(t, await conn.fetchval(f"SELECT count(*) FROM {t}")) for t in TABLES]
            return [list(map(tuple, x)) for x in (cons, cols, idx)] + [counts]
        finally:
            await conn.close()

    return asyncio.run(go())


def test_running_the_migration_twice_changes_nothing():
    route = sha256_hex("r")
    assert (
        run(
            [
                slot("r", 1, "h1"),
                (INSERT_MAIL, (route, 1, BLOB)),
                ("INSERT INTO burned_routes (route_id) VALUES ($1)", (route,)),
                ("INSERT INTO used_campaigns (campaign_id) VALUES (gen_random_uuid())", ()),
            ]
        )
        is None
    )
    before = _snapshot()
    assert [c for _, c in before[3]] == [1, 1, 1, 1]
    asyncio.run(_apply_migration())
    assert _snapshot() == before
