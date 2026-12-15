"""Migration 012 on a scratch schema built from the old migrations (never the public schema)."""

import asyncio
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from tests.conftest import TEST_DATABASE_URL, sha256_hex

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
H = sha256_hex("x")
BLOB = "A" * 380

OLD_TABLES = (
    "devices", "token_subscriptions", "mailbox", "notification_campaigns", "burned_codes",
    "slots", "slot_mailbox", "burned_routes", "used_campaigns",
    "pending_notifications", "campaign_contacts",
)
NEW_TABLES = ("devices3", "waiting_cards", "burned_cards", "inboxes", "inbox_messages", "used_campaigns3")

V1_ROWS = (
    ("INSERT INTO devices (push_id_hash, credential_hash) VALUES ($1, $1)", (H,)),
    ("INSERT INTO token_subscriptions (et_hash, push_id_hash, push_token, platform) VALUES ($1, $1, 't', 'ios')", (H,)),
    ("INSERT INTO mailbox (push_id_hash, encrypted_payload) VALUES ($1, 'x')", (H,)),
    ("INSERT INTO notification_campaigns (campaign_id, push_id_hash) VALUES ($1, $2)", (uuid4(), H)),
    ("INSERT INTO burned_codes (et_hash) VALUES ($1)", (H,)),
)
V2_ROWS = (
    ("INSERT INTO slots (route_id, n, slot_hash, sealed_push, key_box) VALUES ($1, 1, $1, $2, $2)", (H, BLOB)),
    ("INSERT INTO slot_mailbox (route_id, n, payload) VALUES ($1, 1, $2)", (H, BLOB)),
    ("INSERT INTO burned_routes (route_id) VALUES ($1)", (H,)),
    ("INSERT INTO used_campaigns (campaign_id) VALUES ($1)", (uuid4(),)),
)
FILES_A = sorted(p.name for p in MIGRATIONS.glob("0*.sql") if p.name < "012")
FILES_B = [n for n in FILES_A if n < "008"]


async def _scenario(files, rows):
    conn = await asyncpg.connect(TEST_DATABASE_URL)
    schema = f"m012_{uuid4().hex[:12]}"
    try:
        await conn.execute(f"CREATE SCHEMA {schema}")
        try:
            await conn.execute(f"SET search_path TO {schema}")
            for name in files:
                await conn.execute((MIGRATIONS / name).read_text(encoding="utf-8"))
            for statement, args in rows:
                await conn.execute(statement, *args)
            await conn.execute("INSERT INTO daily_stats (day, metric, value) VALUES (CURRENT_DATE, 'new_installs', 7)")
            script = (MIGRATIONS / "012_matching.sql").read_text(encoding="utf-8")
            await conn.execute(script)
            await conn.execute(script)  # a second run is a no-op
            tables = {
                r["tablename"]
                for r in await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = $1", schema)
            }
            stats = await conn.fetchval("SELECT value FROM daily_stats WHERE metric = 'new_installs'")
            view = None
            if "010_published_stats.sql" in files:
                view = await conn.fetch("SELECT * FROM published_stats")
            return tables, stats, view
        finally:
            await conn.execute("SET search_path TO public")
            await conn.execute(f"DROP SCHEMA {schema} CASCADE")
    finally:
        await conn.close()


@pytest.mark.parametrize(
    "files,rows,has_view",
    [(FILES_A, V1_ROWS + V2_ROWS, True), (FILES_B, V1_ROWS, False)],
    ids=["001-011", "001-007"],
)
def test_012_runs_on_an_old_schema(files, rows, has_view):
    assert ("011_v2_key_box.sql" in files) == has_view
    tables, stats, view = asyncio.run(_scenario(files, rows))
    assert not (tables & set(OLD_TABLES))
    assert set(NEW_TABLES) <= tables
    assert "daily_stats" in tables
    assert stats == 7
    if has_view:
        assert view == []  # the current month is still open, so nothing is published


def test_012_on_an_empty_schema_with_only_daily_stats():
    tables, stats, _ = asyncio.run(_scenario([n for n in FILES_B if n.startswith("007")], ()))
    assert set(NEW_TABLES) <= tables and stats == 7
