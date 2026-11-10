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


# --- the cleanup never waits on a row a live request holds (invariant 5) ------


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


def cleanup_while_locked(client, lock_sql):
    client.portal.call(_cleanup_while_locked, lock_sql)


def test_a_slot_held_by_a_request_is_skipped_then_expires_next_run(client, sent):
    pair(client, "pink")
    pair(client, "blue")
    age("slots", "created_date", 181)
    pink = v2_card("pink", "a")["route_id"]
    cleanup_while_locked(client, f"SELECT 1 FROM slots WHERE route_id = '{pink}' AND n = 1 FOR NO KEY UPDATE")
    assert sql("SELECT route_id || n FROM slots") == f"{pink}1"
    assert stat("slots_expired") == "3"
    cleanup(client)
    assert count("slots") == 0
    assert stat("slots_expired") == "4"


def test_a_message_held_by_a_request_is_skipped_then_expires_next_run(client, sent):
    pair(client, "pink")
    pair(client, "blue")
    notify(client, [delivery("pink", "a")])
    notify(client, [delivery("blue", "a")])
    age("slot_mailbox", "created_date", 31)
    cleanup_while_locked(client, "SELECT 1 FROM slot_mailbox ORDER BY id LIMIT 1 FOR UPDATE")
    assert count("slot_mailbox") == 1
    assert stat("messages_expired") == "1"
    cleanup(client)
    assert count("slot_mailbox") == 0
    assert stat("messages_expired") == "2"


def test_forget_racing_the_cleanup_never_fails_either_side(client, sent):
    from app.main import app
    import httpx

    from tests.test_v2_inbox import proof

    async def race(body_a, body_b):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
            return await asyncio.gather(
                ac.post("/v2/forget", json=body_a),
                ac.post("/v2/forget", json=body_b),
                cron.cleanup_expired_subscriptions(),
                return_exceptions=True,
            )

    for i in range(5):
        name = f"race{i}"
        pair(client, name)
        route_ids = [v2_card(name, p)["route_id"] for p in "ab"]
        age("slots", "created_date", 181, f"route_id IN ('{route_ids[0]}', '{route_ids[1]}')")
        fa, fb, cleaned = client.portal.call(
            race, {"cards": [proof(name, "a")]}, {"cards": [proof(name, "b")]}
        )
        assert cleaned is None, "the cleanup must not fail"
        statuses = [r.status_code for r in (fa, fb)]
        assert all(s in (200, 403) for s in statuses), statuses
        in_list = ", ".join(f"'{r}'" for r in route_ids)
        assert sql(f"SELECT COUNT(*) FROM slots WHERE route_id IN ({in_list})") == "0"
        # If the cleanup wins, 403 unknown_card is correct and nothing is burned.
        burned = int(sql(f"SELECT COUNT(*) FROM burned_routes WHERE route_id IN ({in_list})"))
        assert (burned > 0) == (200 in statuses)
