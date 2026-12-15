"""The recipient hold: in memory only, per phone, flushed on shutdown."""

import logging

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import wake_hold
from app.services.wake_hold import HOLD, WINDOW, WakeHold
from tests.conftest import (
    create_inbox, delivery, device, notify_body, raw_hash, register, sql, wipe_db,
)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def fresh_tracker(monkeypatch):
    """A new, inactive tracker per test, so no state leaks between tests."""
    monkeypatch.setattr(wake_hold, "tracker", WakeHold())


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def hold(monkeypatch, clock):
    tracker = WakeHold(clock=clock)
    tracker.active = True
    monkeypatch.setattr(wake_hold, "tracker", tracker)
    return tracker


def buzz(client, name="bob", label="m"):
    response = client.post("/v3/notify", json=notify_body([delivery(name, f"inbox-{name}", label)]))
    assert response.status_code == 200
    return response


def setup_bob(client):
    register(client, "bob")
    create_inbox(client, "inbox-bob")


def flush(client, keys):
    client.portal.call(wake_hold.send_held, keys)


def test_five_notifies_give_five_pushes(client, sent, hold):
    setup_bob(client)
    for i in range(5):
        buzz(client, label=f"m{i}")
    assert len(sent) == 5
    assert hold.due() == [] and hold.drain() == []


def test_the_sixth_to_eighth_in_the_hour_are_held_but_every_message_is_stored(client, sent, hold, clock):
    setup_bob(client)
    for i in range(8):
        clock.now += 60
        buzz(client, label=f"m{i}")
    assert len(sent) == 5
    assert sql("SELECT count(*) FROM inbox_messages") == "8"
    assert hold.drain() == [raw_hash(device("bob")["device_id"])]


def test_held_wakeups_become_one_push_after_the_hour(client, sent, hold, clock):
    setup_bob(client)
    for i in range(8):
        buzz(client, label=f"m{i}")
    assert hold.due() == []
    clock.now += HOLD - 1
    assert hold.due() == []
    clock.now += 2
    flush(client, hold.due())
    assert len(sent) == 6  # 5 normal + exactly 1 for the three held
    assert hold.drain() == []
    assert sql("SELECT value FROM daily_stats WHERE metric = 'pushes_ok'") == "6"


def test_a_wakeup_that_lands_while_the_held_push_is_sending_is_not_lost(client, monkeypatch, hold, clock):
    from app.services.push import PUSH_OK

    setup_bob(client)
    bob = raw_hash(device("bob")["device_id"])
    calls = []
    during = []

    async def fake(push_token, platform, lang="en"):
        calls.append(push_token)
        if len(calls) == 6:  # the held push is in flight: a new wake-up arrives
            during.append(hold.admit(bob))
        return PUSH_OK

    monkeypatch.setattr("app.services.v3_flow.send_push", fake)
    monkeypatch.setattr("app.services.wake_hold.send_push", fake)
    for i in range(6):
        buzz(client, label=f"m{i}")
    assert len(calls) == 5 and hold.drain() == [bob]
    clock.now += HOLD + 1
    flush(client, hold.due())
    assert len(calls) == 6 and during == [False]  # the mid-send wake-up was held, not swallowed
    assert hold.drain() == [bob]  # and it is still waiting for its own push
    clock.now += HOLD + 1
    flush(client, hold.due())
    assert len(calls) == 7  # the later push goes out
    assert hold.drain() == []


def test_a_failed_held_send_puts_the_phone_back_in_the_hold(client, sent, hold, clock, monkeypatch):
    setup_bob(client)
    for i in range(6):
        buzz(client, label=f"m{i}")

    async def boom(*args, **kwargs):
        raise RuntimeError("push backend down")

    monkeypatch.setattr("app.services.wake_hold.wake_all", boom)
    clock.now += HOLD + 1
    with pytest.raises(RuntimeError):
        flush(client, hold.due())
    assert hold.due() == hold.drain() and len(hold.drain()) == 1  # still held, retried next tick


def test_after_the_hold_is_sent_the_next_wakeup_is_held_again_until_24_hours_pass(client, sent, hold, clock):
    setup_bob(client)
    for i in range(6):
        buzz(client, label=f"m{i}")
    clock.now += HOLD + 1
    flush(client, hold.due())
    assert len(sent) == 6
    buzz(client, label="again")  # still inside 24 h of the first five
    assert len(sent) == 6 and len(hold.drain()) == 1
    clock.now += WINDOW
    flush(client, hold.drain())
    sent.clear()
    buzz(client, label="much-later")
    assert len(sent) == 1  # a full day later it sends normally again
    assert hold.drain() == []


def test_the_count_is_per_phone(client, sent, hold):
    setup_bob(client)
    register(client, "carol")
    create_inbox(client, "inbox-carol")
    for i in range(6):
        buzz(client, "bob", f"m{i}")
    buzz(client, "carol")
    assert len(sent) == 6  # 5 for bob, 1 for carol
    assert hold.drain() == [raw_hash(device("bob")["device_id"])]


def test_the_hold_is_off_while_the_tracker_is_inactive(client, sent):
    setup_bob(client)
    for i in range(8):
        buzz(client, label=f"m{i}")
    assert len(sent) == 8


def test_a_full_map_sends_at_once_and_never_fails_a_request():
    clock = Clock()
    tracker = WakeHold(clock=clock, max_devices=3)
    tracker.active = True
    assert all(tracker.admit(f"k{i}") for i in range(3))
    assert tracker.admit("new") is True  # untracked
    assert "new" not in tracker._recent
    for _ in range(5):
        tracker.admit("k0")
    assert tracker.admit("k0") is False  # k0 is held; the map being full did not evict it
    assert tracker.admit("another") is True
    clock.now += WINDOW + 1  # stale entries are pruned to make room
    assert tracker.admit("fresh") is True
    assert "fresh" in tracker._recent
    assert tracker.drain() == ["k0"]  # a held entry is never pruned


def test_a_full_map_over_http_still_succeeds(client, sent, monkeypatch, clock):
    tracker = WakeHold(clock=clock, max_devices=0)
    tracker.active = True
    monkeypatch.setattr(wake_hold, "tracker", tracker)
    setup_bob(client)
    for i in range(7):
        buzz(client, label=f"m{i}")
    assert len(sent) == 7


def test_nothing_about_the_hold_reaches_a_table_a_metric_or_a_log(client, sent, hold, clock, caplog):
    setup_bob(client)
    tables = sql("SELECT string_agg(table_name, ',' ORDER BY table_name) FROM information_schema.tables WHERE table_schema = 'public'")
    with caplog.at_level(logging.DEBUG):
        for i in range(8):
            buzz(client, label=f"m{i}")
        clock.now += HOLD + 1
        flush(client, hold.due())
    assert sql("SELECT string_agg(table_name, ',' ORDER BY table_name) FROM information_schema.tables WHERE table_schema = 'public'") == tables
    metrics = set(sql("SELECT metric FROM daily_stats").splitlines())
    assert metrics <= {"devices_new", "messages_sent", "notify_taps", "pushes_ok"}
    assert not [r for r in caplog.records if r.name == "app.services.wake_hold"]
    secret = raw_hash(device("bob")["device_id"])
    for record in caplog.records:
        assert secret not in record.getMessage()
    assert "held" not in caplog.text.lower() and "hold" not in caplog.text.lower()
    # no table has a column that could hold a count or a time of day for a device
    assert sql("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' "
               "AND (column_name ILIKE '%hold%' OR column_name ILIKE '%wake%' OR data_type LIKE 'timestamp%')") == "0"


def test_a_device_deleted_while_held_gets_nothing(client, sent, hold, clock):
    setup_bob(client)
    for i in range(6):
        buzz(client, label=f"m{i}")
    sent.clear()
    client.request("DELETE", "/v3/devices", json={
        "device_id": device("bob")["device_id"], "device_credential": device("bob")["device_credential"], "inboxes": [],
    })
    clock.now += HOLD + 1
    flush(client, hold.due())
    assert sent == []


def test_repr_shows_no_keys(hold):
    hold.admit("secretkey")
    assert "secretkey" not in repr(hold)


def test_shutdown_sends_every_held_push_and_leaves_none(monkeypatch, sent, clock):
    from app import cron
    from app.config import settings

    async def idle():
        import asyncio

        await asyncio.sleep(3600)

    monkeypatch.setattr(settings, "run_background_jobs", True)
    monkeypatch.setattr(cron, "run_cleanup", idle)
    tracker = WakeHold(clock=clock)
    monkeypatch.setattr(wake_hold, "tracker", tracker)
    wipe_db()
    try:
        with TestClient(app) as client:
            assert tracker.active is True  # lifespan switched the hold on
            setup_bob(client)
            register(client, "carol")
            create_inbox(client, "inbox-carol")
            for i in range(7):
                buzz(client, "bob", f"m{i}")
            for i in range(6):
                buzz(client, "carol", f"c{i}")
            assert len(sent) == 10
            assert len(tracker.drain()) == 2
            sent.clear()
        # leaving the with-block ran the lifespan shutdown
        assert len(sent) == 2  # one push per held phone, however many wake-ups it missed
        assert {c["push_token"] for c in sent} == {device("bob")["push_token"], device("carol")["push_token"]}
        assert tracker.drain() == [] and tracker.active is False
    finally:
        wipe_db()


def test_shutdown_with_nothing_held_sends_nothing(monkeypatch, sent):
    from app.config import settings

    monkeypatch.setattr(settings, "run_background_jobs", False)
    wipe_db()
    try:
        with TestClient(app):
            pass
        assert sent == []
    finally:
        wipe_db()


def _go_dead(monkeypatch, before=None, calls=None):
    from app.services.push import PUSH_DEAD_TOKEN

    async def dead(push_token, platform, lang="en"):
        if calls is not None:
            calls.append(push_token)
        if before is not None:
            await before()
        return PUSH_DEAD_TOKEN

    monkeypatch.setattr("app.services.wake_hold.send_push", dead)


def _held_bob(client, hold, clock):
    setup_bob(client)
    for i in range(8):
        buzz(client, label=f"m{i}")
    clock.now += HOLD + 1
    return hold.due()


def test_a_dead_result_on_the_held_flush_clears_the_token(client, sent, hold, clock, monkeypatch):
    from tests.conftest import token_of

    due = _held_bob(client, hold, clock)
    assert len(due) == 1
    _go_dead(monkeypatch)
    flush(client, due)
    assert token_of("bob") == ""
    assert sql("SELECT value FROM daily_stats WHERE metric = 'pushes_dead'") == "1"


def test_a_reregistration_during_the_held_flush_keeps_the_new_token(client, sent, hold, clock, monkeypatch):
    from tests.conftest import push_token_for, swap_token_async, token_of

    due = _held_bob(client, hold, clock)

    async def reregister():
        await swap_token_async("bob", push_token_for("bob-new"))

    _go_dead(monkeypatch, before=reregister)
    flush(client, due)
    assert token_of("bob") == push_token_for("bob-new")


def test_a_token_cleared_while_held_gets_no_call_at_the_flush(client, sent, hold, clock, monkeypatch):
    from tests.conftest import token_of

    due = _held_bob(client, hold, clock)
    sql(f"UPDATE devices3 SET push_token = '' WHERE device_id_hash = '{raw_hash(device('bob')['device_id'])}'")
    calls = []
    _go_dead(monkeypatch, calls=calls)
    flush(client, due)
    assert calls == [] and token_of("bob") == ""
    assert sql("SELECT count(*) FROM inbox_messages") == "8"
    assert sql("SELECT coalesce(max(value), 0) FROM daily_stats WHERE metric = 'pushes_dead'") == "0"
