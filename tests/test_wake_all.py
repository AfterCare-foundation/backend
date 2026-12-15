"""Wake-up pushes run in parallel, with a time limit, and results reach the right device."""

import asyncio
import logging
import time
from uuid import uuid4

import pytest

from app import cron
from app.services import push
from app.services.push import PUSH_DEAD_TOKEN, PUSH_FAILED, PUSH_OK, wake_all
from tests.conftest import push_token_for, sql

MARKER = "SECRET-MARKER-9137"


async def _ok(_token):
    return PUSH_OK


async def _fail(_token):
    return PUSH_FAILED










def test_pushes_waiting_for_a_slot_are_not_timed_out(monkeypatch):
    monkeypatch.setattr(push, "WAKE_TIMEOUT_SECONDS", 0.3)

    async def send(token, platform, lang="en"):
        await asyncio.sleep(0.2)
        return PUSH_OK

    targets = [(f"t{i}", "ios", "en") for i in range(15)]  # more than the 10 slots
    assert asyncio.run(wake_all(targets, send=send)) == [PUSH_OK] * 15


def _install(monkeypatch, behave):
    async def fake(push_token, platform, lang="en"):
        return await behave(push_token)

    monkeypatch.setattr("app.services.v3_flow.send_push", fake)


def _recipients(client, n):
    from tests.conftest import create_inbox, delivery, register

    for i in range(n):
        register(client, f"d{i}")
        create_inbox(client, f"i{i}")
    return [delivery(f"d{i}", f"i{i}", f"m{i}") for i in range(n)]


def test_six_recipients_are_woken_in_parallel(client, monkeypatch):
    from tests.conftest import notify_body

    async def slow(_token):
        await asyncio.sleep(0.4)
        return PUSH_OK

    _install(monkeypatch, slow)
    deliveries = _recipients(client, 6)
    start = time.monotonic()
    assert client.post("/v3/notify", json=notify_body(deliveries)).status_code == 200
    assert time.monotonic() - start < 6 * 0.4  # not one after the other
    assert sql("SELECT value FROM daily_stats WHERE metric = 'pushes_ok'") == "6"


def test_a_hanging_push_fails_and_the_others_are_woken(client, monkeypatch):
    from tests.conftest import notify_body, push_token_for

    monkeypatch.setattr(push, "WAKE_TIMEOUT_SECONDS", 0.3)
    hang = push_token_for("d0")

    async def behave(token):
        if token == hang:
            await asyncio.sleep(30)
        return PUSH_OK

    _install(monkeypatch, behave)
    assert client.post("/v3/notify", json=notify_body(_recipients(client, 3))).status_code == 200
    assert sql("SELECT value FROM daily_stats WHERE metric = 'pushes_ok'") == "2"
    assert sql("SELECT value FROM daily_stats WHERE metric = 'pushes_failed'") == "1"
    assert sql("SELECT count(*) FROM inbox_messages") == "3"  # the messages are safe either way


def test_a_push_that_raises_counts_as_failed_and_logs_no_message(client, monkeypatch, caplog):
    from tests.conftest import notify_body

    async def boom(_token):
        raise RuntimeError(MARKER)

    _install(monkeypatch, boom)
    with caplog.at_level(logging.DEBUG):
        assert client.post("/v3/notify", json=notify_body(_recipients(client, 2))).status_code == 200
    assert sql("SELECT value FROM daily_stats WHERE metric = 'pushes_failed'") == "2"
    assert MARKER not in caplog.text


def test_results_reach_the_right_device(client, monkeypatch):
    from tests.conftest import notify_body, push_token_for

    dead = push_token_for("d1")

    async def behave(token):
        return PUSH_DEAD_TOKEN if token == dead else PUSH_OK

    _install(monkeypatch, behave)
    client.post("/v3/notify", json=notify_body(_recipients(client, 3)))
    assert sql("SELECT value FROM daily_stats WHERE metric = 'pushes_ok'") == "2"
    assert sql("SELECT value FROM daily_stats WHERE metric = 'pushes_dead'") == "1"
