"""The background jobs hold a transaction-level advisory lock that always ends with the job."""

import asyncio

import asyncpg
import pytest

from app import cron
from app.services.push import PUSH_DEAD_TOKEN, PUSH_FAILED, PUSH_OK
from tests.conftest import TEST_DATABASE_URL, notify, push_token_for, sha256_hex, sql, subscribe


def _install(monkeypatch, behave):
    calls = []

    async def fake(push_token, platform, lang="en"):
        calls.append(push_token)
        return await behave(push_token)

    monkeypatch.setattr("app.services.notify_flow.send_push", fake)
    monkeypatch.setattr("app.cron.send_push", fake)
    return calls


async def _ok(_token):
    return PUSH_OK


async def _fail(_token):
    return PUSH_FAILED


def _pending_pushes(client, monkeypatch, devices=("bob",)):
    """Alice notifies each device (one card each); every push fails, so all stay pending."""
    _install(monkeypatch, _fail)
    for d in devices:
        subscribe(client, device="alice", card=f"card-{d}")
        subscribe(client, device=d, card=f"card-{d}")
        response, _ = notify(client, device="alice", card=f"card-{d}")
        assert response.status_code == 200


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


def test_dispatcher_does_nothing_while_the_lock_is_held_elsewhere(client, monkeypatch):
    _pending_pushes(client, monkeypatch)
    calls = _install(monkeypatch, _ok)

    async def probe():
        return len(calls)

    seen = client.portal.call(_held_elsewhere, cron.LOCK_DISPATCH, cron.dispatch_wakeups, probe)
    assert seen == 0
    assert calls == [push_token_for("bob")]


def test_cleanup_waits_while_the_lock_is_held_elsewhere(client):
    subscribe(client, device="alice", card="pink")
    sql("UPDATE token_subscriptions SET created_date = CURRENT_DATE - 400")

    async def probe():
        return await _scalar("SELECT count(*) FROM token_subscriptions")

    seen = client.portal.call(_held_elsewhere, cron.LOCK_CLEANUP, cron.cleanup_expired_subscriptions, probe)
    assert seen == 1  # untouched while locked
    assert sql("SELECT count(*) FROM token_subscriptions") == "0"  # gone after release


def test_two_concurrent_dispatcher_runs_push_each_device_once(client, monkeypatch):
    devices = ("bob", "cara", "dan")
    _pending_pushes(client, monkeypatch, devices)

    async def slow(_token):
        await asyncio.sleep(0.2)
        return PUSH_OK

    calls = _install(monkeypatch, slow)

    async def both():
        await asyncio.gather(cron.dispatch_wakeups(), cron.dispatch_wakeups())

    client.portal.call(both)
    assert sorted(calls) == sorted(push_token_for(d) for d in devices)


def test_two_concurrent_cleanup_runs_do_the_work_once(client, monkeypatch):
    subscribe(client, device="alice", card="pink")
    sql("UPDATE token_subscriptions SET created_date = CURRENT_DATE - 400")
    snapshots = []
    real = cron.stats.record_snapshot

    async def counting(conn):
        snapshots.append(1)
        await asyncio.sleep(0.2)
        await real(conn)

    monkeypatch.setattr(cron.stats, "record_snapshot", counting)

    async def both():
        await asyncio.gather(cron.cleanup_expired_subscriptions(), cron.cleanup_expired_subscriptions())

    client.portal.call(both)
    assert snapshots == [1]


def test_a_dispatcher_that_fails_midway_leaves_no_lock_behind(client, monkeypatch):
    _pending_pushes(client, monkeypatch)

    async def dead(_token):
        return PUSH_DEAD_TOKEN

    calls = _install(monkeypatch, dead)

    async def broken(*_a, **_k):
        raise RuntimeError("boom")

    with monkeypatch.context() as m:
        m.setattr("app.cron.mark_dead", broken)
        with pytest.raises(RuntimeError):
            client.portal.call(cron.dispatch_wakeups)

    assert client.portal.call(_advisory_locks, cron.LOCK_DISPATCH) == 0
    client.portal.call(cron.dispatch_wakeups)  # the next run gets the lock and works
    assert len(calls) == 2
    bob = sha256_hex("push:bob")
    assert sql(f"SELECT dead_since IS NOT NULL FROM token_subscriptions WHERE push_id_hash = '{bob}'") == "t"


def test_a_cleanup_that_fails_midway_leaves_no_lock_behind(client, monkeypatch):
    subscribe(client, device="alice", card="pink")
    sql("UPDATE token_subscriptions SET created_date = CURRENT_DATE - 400")

    async def broken(_conn):
        raise RuntimeError("boom")

    with monkeypatch.context() as m:
        m.setattr(cron.stats, "record_snapshot", broken)
        with pytest.raises(RuntimeError):
            client.portal.call(cron.cleanup_expired_subscriptions)

    assert sql("SELECT count(*) FROM token_subscriptions") == "1"  # rolled back as a whole
    assert client.portal.call(_advisory_locks, cron.LOCK_CLEANUP) == 0
    client.portal.call(cron.cleanup_expired_subscriptions)
    assert sql("SELECT count(*) FROM token_subscriptions") == "0"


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


def test_a_subscription_held_by_a_request_is_skipped_then_expires_next_run(client):
    subscribe(client, device="alice", card="pink")
    subscribe(client, device="alice", card="blue")
    sql("UPDATE token_subscriptions SET created_date = CURRENT_DATE - 181")
    pink = sha256_hex("card:pink")
    client.portal.call(
        _cleanup_while_locked,
        f"SELECT 1 FROM token_subscriptions WHERE et_hash = '{pink}' FOR NO KEY UPDATE",
    )
    assert sql("SELECT et_hash FROM token_subscriptions") == pink
    assert _stat("subscriptions_expired") == "1"
    _cleanup(client)
    assert sql("SELECT count(*) FROM token_subscriptions") == "0"
    assert _stat("subscriptions_expired") == "2"


def test_a_message_held_by_a_request_is_skipped_then_expires_next_run(client, monkeypatch):
    _install(monkeypatch, _ok)
    for card in ("pink", "blue"):
        subscribe(client, device="alice", card=card)
        subscribe(client, device="bob", card=card)
        response, _ = notify(client, device="alice", card=card)
        assert response.status_code == 200
    assert sql("SELECT count(*) FROM mailbox") == "2"
    sql("UPDATE mailbox SET created_date = CURRENT_DATE - 31")
    client.portal.call(_cleanup_while_locked, "SELECT 1 FROM mailbox ORDER BY id LIMIT 1 FOR UPDATE")
    assert sql("SELECT count(*) FROM mailbox") == "1"
    assert _stat("messages_expired") == "1"
    _cleanup(client)
    assert sql("SELECT count(*) FROM mailbox") == "0"
    assert _stat("messages_expired") == "2"


def _orphan_bob(client, monkeypatch):
    """Bob has one fresh message and no subscription; his device is past the cutoff."""
    _install(monkeypatch, _ok)
    subscribe(client, device="alice", card="pink")
    subscribe(client, device="bob", card="pink")
    response, _ = notify(client, device="alice", card="pink")
    assert response.status_code == 200
    sql(f"DELETE FROM token_subscriptions WHERE push_id_hash = '{_hash('bob')}'")
    sql(f"UPDATE devices SET created_date = CURRENT_DATE - 181 WHERE push_id_hash = '{_hash('bob')}'")
    assert sql(f"SELECT count(*) FROM mailbox WHERE push_id_hash = '{_hash('bob')}'") == "1"


def test_an_orphan_device_with_a_held_message_is_skipped_then_goes_next_run(client, monkeypatch):
    _orphan_bob(client, monkeypatch)
    client.portal.call(
        _cleanup_while_locked,
        f"SELECT 1 FROM mailbox WHERE push_id_hash = '{_hash('bob')}' FOR UPDATE",
    )
    assert sql(f"SELECT count(*) FROM devices WHERE push_id_hash = '{_hash('bob')}'") == "1"
    assert sql("SELECT count(*) FROM mailbox") == "1"
    _cleanup(client)
    assert sql(f"SELECT count(*) FROM devices WHERE push_id_hash = '{_hash('bob')}'") == "0"
    assert sql("SELECT count(*) FROM mailbox") == "0"
    assert _stat("messages_expired") == "0"  # an orphan's messages were never counted


def test_an_orphan_device_with_a_held_device_row_is_skipped(client, monkeypatch):
    _orphan_bob(client, monkeypatch)
    client.portal.call(
        _cleanup_while_locked,
        f"SELECT 1 FROM devices WHERE push_id_hash = '{_hash('bob')}' FOR NO KEY UPDATE",
    )
    assert sql(f"SELECT count(*) FROM devices WHERE push_id_hash = '{_hash('bob')}'") == "1"
    _cleanup(client)
    assert sql(f"SELECT count(*) FROM devices WHERE push_id_hash = '{_hash('bob')}'") == "0"


def test_a_device_that_subscribed_again_keeps_its_device_and_message(client, monkeypatch):
    _orphan_bob(client, monkeypatch)
    subscribe(client, device="bob", card="blue")
    _cleanup(client)
    assert sql(f"SELECT count(*) FROM devices WHERE push_id_hash = '{_hash('bob')}'") == "1"
    assert sql("SELECT count(*) FROM mailbox") == "1"


def test_a_dead_token_held_by_a_request_is_kept_then_wiped_next_run(client):
    subscribe(client, device="alice", card="pink")
    sql("UPDATE token_subscriptions SET dead_since = CURRENT_DATE - 31")
    client.portal.call(
        _cleanup_while_locked, "SELECT 1 FROM token_subscriptions FOR NO KEY UPDATE"
    )
    assert sql("SELECT push_token <> '' FROM token_subscriptions") == "t"
    assert _stat("tokens_wiped") == "0"
    _cleanup(client)
    assert sql("SELECT push_token FROM token_subscriptions") == ""
    assert _stat("tokens_wiped") == "1"
