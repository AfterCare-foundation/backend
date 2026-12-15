# Push token format is checked at the HTTP boundary and again before any send.
# A bad token must give a fixed 422 message, never be echoed or logged, never
# be stored, and a bad token already stored must never reach APNs/FCM.

import asyncio
import logging

import pytest

from app.config import settings
from app.services import push
from tests.conftest import sql

HEX_MARKER = "deadbeef" * 8  # 64 hex chars, valid iOS token on its own

# (platform, token, marker that must appear nowhere in the response or the logs)
BAD_SUBSCRIBE_TOKENS = [
    pytest.param("ios", "deadbeef" * 12_000, "deadbeef", id="ios-huge"),
    pytest.param("ios", "../3/device/x?y=1", "device/x", id="ios-path-injection"),
    pytest.param("ios", HEX_MARKER + "\n", "deadbeef", id="ios-trailing-newline"),
    pytest.param("ios", "MARKERxyz:APA91b" + "a" * 40, "MARKERxyz", id="ios-fcm-shaped"),
    pytest.param("android", "MARKERxyz" + "a" * 30 + "/" + "b" * 10, "MARKERxyz", id="android-slash"),
]




@pytest.mark.parametrize("stub_mode", [False, True])
def test_send_push_refuses_a_stored_malformed_token_before_any_send(client, monkeypatch, caplog, stub_mode):
    bad = "MARKERxyz/../3/device/x?y=1"
    attempts = []

    async def record(push_token, lang):
        attempts.append(push_token)
        return push.PUSH_OK

    monkeypatch.setattr(push, "_send_apns", record)
    monkeypatch.setattr(push, "_send_fcm", record)
    monkeypatch.setattr(settings, "push_stub_mode", stub_mode)

    caplog.set_level(logging.DEBUG)
    for platform in ("ios", "android"):
        assert asyncio.run(push.send_push(bad, platform)) == push.PUSH_DEAD_TOKEN

    assert attempts == []
    assert "MARKERxyz" not in caplog.text
    assert "device/x" not in caplog.text
    assert "[PUSH STUB]" not in caplog.text


def test_a_stored_malformed_token_is_counted_dead_by_notify_and_never_sent(client, monkeypatch):
    from tests.conftest import create_inbox, delivery, notify_body, register

    attempts = []

    async def record(push_token, lang):
        attempts.append(push_token)
        return push.PUSH_OK

    monkeypatch.setattr(push, "_send_apns", record)
    monkeypatch.setattr(settings, "push_stub_mode", False)
    register(client, "bob")
    create_inbox(client, "a")
    sql("UPDATE devices3 SET push_token = 'MARKERxyz/../x'")  # a row from before the format was checked
    assert client.post("/v3/notify", json=notify_body([delivery("bob", "a")])).status_code == 200
    assert attempts == []
    assert sql("SELECT value FROM daily_stats WHERE metric = 'pushes_dead'") == "1"


def test_register_refuses_a_malformed_token_and_keeps_the_stored_one(client, caplog):
    from tests.conftest import device, register

    body = register(client, "bob")
    stored = sql("SELECT push_token FROM devices3")
    for platform, token, marker in BAD_SUBSCRIBE_TOKENS:
        caplog.clear()
        response = client.post("/v3/devices", json={**body, "platform": platform, "push_token": token})
        assert response.status_code == 422
        assert marker not in response.text and marker not in caplog.text
    assert sql("SELECT push_token FROM devices3") == stored
    assert device("bob")["push_token"] == stored


def test_an_upper_case_ios_token_is_accepted_and_stored_unchanged(client):
    from tests.conftest import device

    token = ("DEADBEEF" * 8)
    response = client.post("/v3/devices", json={**device("bob"), "push_token": token})
    assert response.status_code == 200
    assert sql("SELECT push_token FROM devices3") == token
