"""Global hourly circuit breakers (app/services/breakers.py)."""

import logging
from uuid import uuid4

import pytest

from app.config import settings
from app.services import breakers
from tests.conftest import post_concurrently, sql, v2_card
from tests.test_v2_notify import count, delivery, join, notify, pair, stat


@pytest.fixture
def now(monkeypatch):
    t = [10 * 3600.0]
    for b in (breakers.new_slots, breakers.notifies):
        monkeypatch.setattr(b, "clock", lambda: t[0])
    return t


def join_resp(client, c):
    return client.post("/v2/slots", json={k: c[k] for k in ("route_id", "slot_secret", "sealed_push")})


def test_new_slot_over_limit_gets_busy_and_stores_nothing(client, now, monkeypatch):
    monkeypatch.setattr(settings, "breaker_new_slots_per_hour", 2)
    join(client, v2_card("a", "a"))
    join(client, v2_card("b", "a"))
    r = join_resp(client, v2_card("c", "a"))
    assert (r.status_code, r.json()) == (503, {"detail": "busy"})
    assert count("slots") == 2


def test_rescan_is_never_refused(client, now, monkeypatch):
    monkeypatch.setattr(settings, "breaker_new_slots_per_hour", 1)
    c = v2_card("a", "a")
    join(client, c)
    assert join_resp(client, v2_card("b", "a")).status_code == 503
    assert join_resp(client, c).status_code == 200


def test_refused_join_gives_its_unit_back(client, now, monkeypatch):
    monkeypatch.setattr(settings, "breaker_new_slots_per_hour", 2)
    pair(client, "a", "a", "b")  # uses 2 units
    sql("DELETE FROM slots")  # room again, counter still 2
    breakers.new_slots.count = 0
    pair(client, "x", "a", "b")
    breakers.new_slots.count = 1
    assert join_resp(client, v2_card("x", "c")).status_code == 409  # full card
    assert breakers.new_slots.count == 1
    assert join_resp(client, v2_card("y", "a")).status_code == 200


def test_notify_over_limit_is_busy_and_retryable(client, now, sent, monkeypatch):
    monkeypatch.setattr(settings, "breaker_notifies_per_hour", 1)
    pair(client, "a")
    pair(client, "b")
    assert notify(client, [delivery("a", "a")]).status_code == 200
    campaign = str(uuid4())
    before = (count("used_campaigns"), count("slot_mailbox"), len(sent))
    r = notify(client, [delivery("b", "a")], campaign)
    assert (r.status_code, r.json()) == (503, {"detail": "busy"})
    assert (count("used_campaigns"), count("slot_mailbox"), len(sent)) == before
    now[0] += 3600
    assert notify(client, [delivery("b", "a")], campaign).status_code == 200


def test_failed_notifies_give_their_unit_back(client, now, sent, monkeypatch):
    monkeypatch.setattr(settings, "breaker_notifies_per_hour", 1)
    pair(client, "a")
    bad = {**delivery("a", "a"), "slot_secret": "0" * 64}
    assert notify(client, [bad]).status_code == 403
    assert notify(client, [delivery("a", "a")]).status_code == 200
    sql("UPDATE slots SET sends_day_count = 2")
    now[0] += 3600
    assert notify(client, [delivery("a", "a")]).status_code == 429
    assert notify(client, [delivery("a", "a")]).status_code == 429


def test_burst_cannot_pass_the_limit(client, now, sent, monkeypatch):
    monkeypatch.setattr(settings, "breaker_notifies_per_hour", 3)
    bodies = []
    for i in range(10):
        pair(client, f"card{i}")
        bodies.append({"campaign_id": str(uuid4()), "deliveries": [delivery(f"card{i}", "a")]})
    codes = [r.status_code for r in post_concurrently(client, "/v2/notify", bodies)]
    assert codes.count(200) <= 3 and codes.count(200) + codes.count(503) == 10


def test_next_hour_resets(client, now, monkeypatch):
    monkeypatch.setattr(settings, "breaker_new_slots_per_hour", 1)
    join(client, v2_card("a", "a"))
    assert join_resp(client, v2_card("b", "a")).status_code == 503
    now[0] += 3600
    assert join_resp(client, v2_card("b", "a")).status_code == 200


def test_trip_is_logged_and_counted_once_per_hour(client, now, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(settings, "breaker_new_slots_per_hour", 1)
    join(client, v2_card("a", "a"))
    for card in ("b", "c"):
        assert join_resp(client, v2_card(card, "a")).status_code == 503
    lines = [r.getMessage() for r in caplog.records if "Circuit breaker" in r.getMessage()]
    assert lines == ["Circuit breaker tripped: new_slots"]
    assert stat("breaker_trips") == "1"
    now[0] += 3600
    join(client, v2_card("d", "a"))
    assert join_resp(client, v2_card("e", "a")).status_code == 503
    assert stat("breaker_trips") == "2"
