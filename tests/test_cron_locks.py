"""Cleanup expires every v3 table at its TTL and never waits on a row a live request holds.

The job holds a transaction-level advisory lock that always ends with the job, and each
delete picks its rows FOR UPDATE SKIP LOCKED (invariant 5).
"""

import asyncio

import asyncpg
import pytest

from app import cron
from tests.conftest import TEST_DATABASE_URL, sha256_hex, sql

H = sha256_hex("row")
BLOB = "A" * 380
OLD = "CURRENT_DATE - 181"
RECENT = "CURRENT_DATE - 179"

# table -> (insert statement with {age} for the date, lock statement, TTL in days, row count query)
INBOX = f"INSERT INTO inboxes (inbox_id_hash, secret_hash, created_date) VALUES ('{H}', '{H}', {{age}})"
TABLES = {
    "devices3": (
        f"INSERT INTO devices3 (device_id_hash, credential_hash, push_token, platform, last_seen) "
        f"VALUES ('{H}', '{H}', 't', 'ios', {{age}})",
        "SELECT 1 FROM devices3 FOR UPDATE", 180,
    ),
    "waiting_cards": (
        f"INSERT INTO waiting_cards (route_id, box_1, pickup_hash_1, created_date) VALUES ('{H}', '{BLOB}', '{H}', {{age}})",
        "SELECT 1 FROM waiting_cards FOR UPDATE", 180,
    ),
    "burned_cards": (
        f"INSERT INTO burned_cards (route_id_hash, burned_date) VALUES ('{H}', {{age}})",
        "SELECT 1 FROM burned_cards FOR UPDATE", 180,
    ),
    "inboxes": (INBOX, "SELECT 1 FROM inboxes FOR UPDATE", 180),
    "used_campaigns3": (
        "INSERT INTO used_campaigns3 (campaign_id, used_date) VALUES ('6f9619ff-8b86-d011-b42d-00c04fc964ff', {age})",
        "SELECT 1 FROM used_campaigns3 FOR UPDATE", 30,
    ),
}


def count(table):
    return sql(f"SELECT count(*) FROM {table}")


def seed_message(age):
    sql(INBOX.format(age=RECENT))
    sql(f"INSERT INTO inbox_messages (inbox_id_hash, payload, created_date) VALUES ('{H}', '{BLOB}', {age})")


def seed(table, expired):
    insert, _, ttl = TABLES[table]
    sql(insert.format(age=f"CURRENT_DATE - {ttl + 1 if expired else ttl - 1}"))


def cleanup(client):
    client.portal.call(cron.cleanup_expired_subscriptions)


@pytest.mark.parametrize("table", TABLES)
def test_a_row_is_deleted_just_past_its_ttl_and_kept_just_before(client, table):
    seed(table, expired=False)
    cleanup(client)
    assert count(table) == "1"
    sql(f"DELETE FROM {table}")
    seed(table, expired=True)
    cleanup(client)
    assert count(table) == "0"


def test_messages_expire_at_30_days_and_with_their_inbox_at_180(client):
    seed_message("CURRENT_DATE - 29")
    cleanup(client)
    assert count("inbox_messages") == "1"
    sql("DELETE FROM inboxes")
    seed_message("CURRENT_DATE - 31")
    cleanup(client)
    assert (count("inbox_messages"), count("inboxes")) == ("0", "1")
    sql("DELETE FROM inboxes")
    sql(INBOX.format(age=OLD))
    sql(f"INSERT INTO inbox_messages (inbox_id_hash, payload) VALUES ('{H}', '{BLOB}')")
    cleanup(client)
    assert (count("inbox_messages"), count("inboxes")) == ("0", "0")
    # both the 31-day message and the one that went with its inbox were counted as expired
    assert sql("SELECT value FROM daily_stats WHERE metric = 'messages_expired'") == "2"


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


@pytest.mark.parametrize("table", TABLES)
def test_a_row_held_by_a_request_is_skipped_then_expires_next_run(client, table):
    seed(table, expired=True)
    client.portal.call(_cleanup_while_locked, TABLES[table][1])
    assert count(table) == "1"  # skipped, and the job did not wait
    cleanup(client)
    assert count(table) == "0"


def test_a_message_held_by_a_request_is_skipped_then_expires_next_run(client):
    seed_message("CURRENT_DATE - 31")
    client.portal.call(_cleanup_while_locked, "SELECT 1 FROM inbox_messages FOR UPDATE")
    assert count("inbox_messages") == "1"
    cleanup(client)
    assert count("inbox_messages") == "0"


def test_cleanup_waits_for_nobody_while_the_job_lock_is_held_elsewhere(client):
    seed("burned_cards", expired=True)

    async def run():
        other = await asyncpg.connect(TEST_DATABASE_URL)
        try:
            tr = other.transaction()
            await tr.start()
            await other.execute("SELECT pg_advisory_xact_lock($1)", cron.LOCK_CLEANUP)
            await asyncio.wait_for(cron.cleanup_expired_subscriptions(), 5)
            await tr.commit()
        finally:
            await other.close()

    client.portal.call(run)
    assert count("burned_cards") == "1"  # another process owns the job: this run did nothing
    cleanup(client)
    assert count("burned_cards") == "0"


def test_the_lock_is_gone_after_a_failed_cleanup(client, monkeypatch):
    async def boom(conn):
        raise RuntimeError("x")

    monkeypatch.setattr("app.services.stats.record_snapshot", boom)
    with pytest.raises(RuntimeError):
        client.portal.call(cron.cleanup_expired_subscriptions)
    monkeypatch.undo()
    seed("burned_cards", expired=True)
    cleanup(client)
    assert count("burned_cards") == "0"


def test_the_snapshot_counts_the_v3_tables(client):
    sql(f"INSERT INTO waiting_cards (route_id, box_1, pickup_hash_1) VALUES ('{H}', '{BLOB}', '{H}')")
    sql(f"INSERT INTO burned_cards (route_id_hash) VALUES ('{sha256_hex('b')}')")
    sql(f"INSERT INTO devices3 (device_id_hash, credential_hash, push_token, platform) VALUES ('{H}', '{H}', 't', 'ios')")
    cleanup(client)
    got = dict(r.split("=") for r in sql("SELECT metric || '=' || value FROM daily_stats").splitlines())
    assert (got["active_codes"], got["active_devices"], got["waiting_messages"]) == ("2", "1", "0")
