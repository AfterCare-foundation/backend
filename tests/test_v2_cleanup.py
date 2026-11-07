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


from app import cron  # noqa: E402
from tests.conftest import JOIN_KEYS, sql, v2_card  # noqa: E402
from tests.test_v2_inbox import forget  # noqa: E402
from tests.test_v2_notify import count, delivery, notify, pair, stat  # noqa: E402


def cleanup(client):
    client.portal.call(cron.cleanup_expired_subscriptions)


def age(table, column, days, where="TRUE"):
    sql(f"UPDATE {table} SET {column} = CURRENT_DATE - {days} WHERE {where}")


def test_slot_expires_after_180_days_not_before(client, sent):
    pair(client, "pink")
    age("slots", "created_date", 180, "n = 1")
    age("slots", "created_date", 181, "n = 2")
    cleanup(client)
    assert sql("SELECT n FROM slots") == "1"
    assert stat("slots_expired") == "1"


def test_an_expired_slot_takes_its_key_box_with_it(client, sent):
    a, b = v2_card("pink", "a"), v2_card("pink", "b")
    for c in (a, b):
        assert client.post("/v2/slots", json={k: c[k] for k in JOIN_KEYS}).status_code == 200
    age("slots", "created_date", 181, "n = 1")
    cleanup(client)
    assert sql("SELECT n FROM slots") == "2"
    assert sql("SELECT COUNT(*) FROM slots WHERE key_box IS NOT NULL") == "1"
    assert sql("SELECT key_box FROM slots") == b["key_box"]
    assert a["key_box"] not in sql("SELECT t::text FROM slots t")


def test_mailbox_row_expires_after_30_days_not_before(client, sent):
    pair(client, "pink")
    pair(client, "blue")
    notify(client, [delivery("pink", "a")])
    notify(client, [delivery("blue", "a")])
    pink = v2_card("pink", "a")["route_id"]
    age("slot_mailbox", "created_date", 31, f"route_id = '{pink}'")
    age("slot_mailbox", "created_date", 30, f"route_id <> '{pink}'")
    cleanup(client)
    assert count("slot_mailbox") == 1
    assert sql(f"SELECT COUNT(*) FROM slot_mailbox WHERE route_id = '{pink}'") == "0"
    assert stat("messages_expired") == "1"


def test_burned_route_expires_after_180_days_not_before(client, sent):
    for card in ("pink", "blue"):
        pair(client, card)
    forget(client, ("pink", "a"))
    forget(client, ("blue", "a"))
    blue = v2_card("blue", "a")["route_id"]
    age("burned_routes", "burned_date", 181, f"route_id <> '{blue}'")
    age("burned_routes", "burned_date", 180, f"route_id = '{blue}'")
    cleanup(client)
    assert sql("SELECT route_id FROM burned_routes") == blue


def test_used_campaign_expires_after_30_days_not_before(client, sent):
    pair(client, "pink")
    notify(client, [delivery("pink", "a")], "00000000-0000-4000-8000-000000000001")
    sql("UPDATE slots SET sends_day_count = 0")
    notify(client, [delivery("pink", "a")], "00000000-0000-4000-8000-000000000002")
    age("used_campaigns", "used_date", 31, "campaign_id = '00000000-0000-4000-8000-000000000001'")
    age("used_campaigns", "used_date", 30, "campaign_id = '00000000-0000-4000-8000-000000000002'")
    cleanup(client)
    assert sql("SELECT campaign_id FROM used_campaigns") == "00000000-0000-4000-8000-000000000002"


def test_expiring_slot_takes_its_mailbox_but_not_the_partners(client, sent):
    pair(client, "pink")
    notify(client, [delivery("pink", "a")])  # a's partner b gets a message
    notify(client, [{**delivery("pink", "b")}], "00000000-0000-4000-8000-000000000003")  # a gets one
    assert count("slot_mailbox") == 2
    age("slots", "created_date", 181, "n = 2")  # b's slot expires; its mailbox goes with it
    cleanup(client)
    assert sql("SELECT n FROM slots") == "1"
    assert sql("SELECT n FROM slot_mailbox") == "1"
    assert stat("messages_expired") == "1" and stat("slots_expired") == "1"
