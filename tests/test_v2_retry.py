"""In-memory retries of failed v2 wake-ups (app/services/v2_retry.py)."""

import asyncio
import logging

import pytest
from fastapi.testclient import TestClient

import app.database as database
from app.config import settings
from app.main import app
from app.services import v2_retry
from app.services.push import PUSH_DEAD_TOKEN, PUSH_FAILED, PUSH_OK
from app.services.v2_retry import RETRY_DELAYS, RetryQueue
from tests.conftest import push_token_for, sql, v2_card, wipe_db
from tests.test_v2_inbox import forget
from tests.test_v2_notify import count, delivery, notify, pair, stat

B_TOKEN = push_token_for("b")


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(v2_retry, "queue", RetryQueue(clock=lambda: now[0]))
    v2_retry.queue.active = True
    return now


@pytest.fixture
def script(monkeypatch):
    """Scripted push results: each send pops the next outcome (the last one repeats)."""
    state = {"outcomes": [PUSH_OK], "tokens": []}

    async def fake(push_token, platform, lang="en"):
        state["tokens"].append(push_token)
        outcomes = state["outcomes"]
        return outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]

    monkeypatch.setattr("app.services.v2_flow.send_push", fake)
    monkeypatch.setattr("app.services.v2_retry.send_push", fake)
    return state


def tick(client):
    client.portal.call(v2_retry.process_due)


def failed_notify(client, script, card="pink"):
    script["outcomes"] = [PUSH_FAILED]
    r = notify(client, [delivery(card, "a")])
    assert r.status_code == 200, r.text


def test_failed_wake_is_retried_when_due_and_then_succeeds(client, clock, script, caplog):
    caplog.set_level(logging.DEBUG)
    pair(client, "pink")
    script["outcomes"] = [PUSH_FAILED, PUSH_OK]
    assert notify(client, [delivery("pink", "a")]).status_code == 200
    assert len(v2_retry.queue) == 1 and len(script["tokens"]) == 1
    clock[0] += 59
    tick(client)
    assert len(script["tokens"]) == 1
    clock[0] += 1
    tick(client)
    assert script["tokens"] == [B_TOKEN, B_TOKEN]
    assert len(v2_retry.queue) == 0
    assert (stat("pushes_failed"), stat("pushes_ok")) == ("1", "1")
    sealed = v2_card("pink", "b")
    for secret in (B_TOKEN, v2_card("pink", "a")["route_id"], sealed["seal_key"]):
        assert all(secret not in r.getMessage() for r in caplog.records)


def test_reseal_before_the_retry_drops_it(client, clock, script):
    pair(client, "pink")
    failed_notify(client, script)
    new = v2_card("pink", "b")
    r = client.post("/v2/slots/reseal", json={"cards": [{k: new[k] for k in ("route_id", "slot_secret", "sealed_push")}]})
    assert r.status_code == 200
    clock[0] += 60
    tick(client)
    assert len(script["tokens"]) == 1
    assert len(v2_retry.queue) == 0


def test_forget_before_the_retry_drops_it(client, clock, script):
    pair(client, "pink")
    failed_notify(client, script)
    assert forget(client, ("pink", "b")).status_code == 200
    clock[0] += 60
    tick(client)
    assert len(script["tokens"]) == 1
    assert len(v2_retry.queue) == 0


def test_dead_on_retry_marks_the_slot_dead(client, clock, script, caplog):
    caplog.set_level(logging.DEBUG)
    pair(client, "pink")
    script["outcomes"] = [PUSH_FAILED, PUSH_DEAD_TOKEN]
    notify(client, [delivery("pink", "a")])
    clock[0] += 60
    tick(client)
    assert sql("SELECT COUNT(*) FROM slots WHERE n = 2 AND dead_since IS NOT NULL") == "1"
    assert stat("pushes_dead") == "1" and len(v2_retry.queue) == 0
    assert all(B_TOKEN not in r.getMessage() for r in caplog.records)


def test_gives_up_after_the_last_backoff_step(client, clock, script):
    pair(client, "pink")
    failed_notify(client, script)
    for delay in RETRY_DELAYS:
        clock[0] += delay
        tick(client)
    assert len(script["tokens"]) == 1 + len(RETRY_DELAYS) == 8
    assert stat("wake_retries_given_up") == "1" and len(v2_retry.queue) == 0
    clock[0] += 10**6
    tick(client)
    assert len(script["tokens"]) == 8


def test_full_queue_drops_and_counts(client, monkeypatch, script):
    monkeypatch.setattr(v2_retry, "queue", RetryQueue(max_entries=1))
    v2_retry.queue.active = True
    pair(client, "pink")
    pair(client, "blue")
    script["outcomes"] = [PUSH_FAILED]
    assert notify(client, [delivery("pink", "a")]).status_code == 200
    assert notify(client, [delivery("blue", "a")]).status_code == 200
    assert len(v2_retry.queue) == 1
    assert stat("wake_retries_dropped") == "1"


def test_two_failed_notifies_to_one_partner_give_one_retry(client, clock, script):
    pair(client, "pink")
    script["outcomes"] = [PUSH_FAILED]
    assert notify(client, [delivery("pink", "a")]).status_code == 200
    sql("UPDATE slots SET sends_day_count = 0")
    assert notify(client, [delivery("pink", "a")]).status_code == 200
    assert len(v2_retry.queue) == 1
    script["outcomes"] = [PUSH_OK]
    clock[0] += 60
    tick(client)
    assert len(script["tokens"]) == 3  # two first tries, one retry


def test_inactive_queue_holds_nothing(client, monkeypatch, script):
    monkeypatch.setattr(v2_retry, "queue", RetryQueue())
    pair(client, "pink")
    failed_notify(client, script)
    assert len(v2_retry.queue) == 0 and stat("wake_retries_dropped") == ""


def test_failed_check_query_keeps_the_entries(client, clock, script, monkeypatch):
    pair(client, "pink")
    failed_notify(client, script)
    clock[0] += 60
    real = database.pool

    class Broken:
        def acquire(self):
            raise RuntimeError("db down")

    monkeypatch.setattr(database, "pool", Broken())
    with pytest.raises(RuntimeError):
        tick(client)
    monkeypatch.setattr(database, "pool", real)
    assert len(v2_retry.queue) == 1
    script["outcomes"] = [PUSH_OK]
    tick(client)
    assert len(script["tokens"]) == 2 and len(v2_retry.queue) == 0


def test_shutdown_stops_the_worker_before_the_apns_client_closes(monkeypatch):
    from app import cron
    from app.services import push

    events = []

    async def sleeper():
        await asyncio.sleep(3600)

    async def worker():
        try:
            await asyncio.sleep(3600)
        finally:
            events.append("worker stopped")

    async def closed():
        events.append("apns closed")

    monkeypatch.setattr(settings, "run_background_jobs", True)
    monkeypatch.setattr(cron, "run_dispatcher", sleeper)
    monkeypatch.setattr(cron, "run_cleanup", sleeper)
    monkeypatch.setattr(v2_retry, "run_worker", worker)
    monkeypatch.setattr(push, "close_apns_client", closed)
    monkeypatch.setattr(v2_retry, "queue", RetryQueue())
    wipe_db()
    with TestClient(app):
        assert v2_retry.queue.active
        v2_retry.queue.add("r" * 64, 1, "sealed", "token", "ios", "en")
    assert events == ["worker stopped", "apns closed"]
    assert not v2_retry.queue.active and len(v2_retry.queue) == 0


def test_entry_repr_hides_the_token():
    q = RetryQueue()
    q.active = True
    q.add("r" * 64, 1, "sealed", "secret-token", "ios", "en")
    (entry,) = q._entries.values()
    assert "secret-token" not in repr(entry)
