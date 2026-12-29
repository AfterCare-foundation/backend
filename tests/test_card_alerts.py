"""Alerts left with a card the partner has not scanned yet (POST /v3/cards/alert)."""

import app.cron as cron
from app.config import settings
from tests.conftest import (
    card, card_call, make_box, device, inbox_of, pair, payload_for, pickup_secret, raw_hash, scan,
    sql,
)

NO_CARD = {"detail": "unknown_card"}


def leave(client, c, who="alice", label="left", **change):
    body = {"route_id": c["route_id"], "pickup_secret": pickup_secret(c, who), "payload": payload_for(label), **change}
    return client.post("/v3/cards/alert", json=body)


def count(table="card_alerts"):
    return int(sql(f"SELECT count(*) FROM {table}"))


def stat(metric):
    return int(sql(f"SELECT coalesce(sum(value), 0) FROM daily_stats WHERE metric = '{metric}'"))


def waiting(client, label):
    c = card(label)
    assert scan(client, c, "alice").json() == {"status": "waiting"}
    return c


def test_the_second_scan_gets_the_alert_and_confirming_deletes_it(client, sent):
    c = waiting(client, "basic")
    assert leave(client, c).json() == {"status": "left"}
    second = scan(client, c, "bob").json()
    assert second["status"] == "paired" and second["alerts"] == [payload_for("left")]
    # the first phone never sees it, and its own confirm does not delete it
    assert "alerts" not in scan(client, c, "alice").json()
    assert set(card_call(client, "pickup", c, "alice").json()) == {"box"}
    assert card_call(client, "confirm", c, "alice").status_code == 200
    # a lost answer: the second phone scans again and still gets it
    assert scan(client, c, "bob").json()["alerts"] == [payload_for("left")]
    assert card_call(client, "confirm", c, "bob").status_code == 200
    assert (count(), count("cards_waiting")) == (0, 0)
    assert (stat("messages_sent"), stat("messages_collected"), stat("notify_taps")) == (1, 1, 1)
    assert sent == []  # no push anywhere


def test_several_infections_and_a_repeated_request(client):
    c = waiting(client, "many")
    for label in ("one", "two", "one"):
        assert leave(client, c, label=label).json() == {"status": "left"}
    assert count() == 2 and stat("messages_sent") == 2
    assert sorted(scan(client, c, "bob").json()["alerts"]) == sorted([payload_for("one"), payload_for("two")])


def test_a_card_holds_only_so_many(client):
    c = waiting(client, "full")
    for n in range(settings.card_max_alerts + 2):
        assert leave(client, c, label=f"n{n}").json() == {"status": "left"}
    assert count() == settings.card_max_alerts


def test_after_the_second_scan_nothing_is_left_and_the_phone_is_told(client):
    p = pair(client, "late", confirm=False)
    for who in ("alice", "bob"):
        assert leave(client, p["card"], who).json() == {"status": "scanned"}
    assert count() == 0


def test_a_burned_card_with_one_holder_left_takes_no_alert(client):
    p = pair(client, "alone", confirm=False)
    assert card_call(client, "withdraw", p["card"], "alice").status_code == 200
    assert leave(client, p["card"], "bob").json() == {"status": "scanned"}
    assert count() == 0


def test_only_the_first_scanner_can_leave_one(client):
    c = waiting(client, "proof")
    wrong = leave(client, c, "mallory")
    unknown = leave(client, card("nobody"))
    assert (wrong.status_code, wrong.json()) == (unknown.status_code, unknown.json()) == (403, NO_CARD)
    assert leave(client, c, payload="short").status_code == 422
    assert leave(client, c, extra=1).status_code == 422
    assert count() == 0


def test_a_withdrawal_takes_the_alert_back(client):
    c = waiting(client, "back")
    leave(client, c)
    assert card_call(client, "withdraw", c, "alice").status_code == 200
    assert count() == 0
    assert scan(client, c, "bob").json() == {"status": "waiting"}

    d = waiting(client, "back-after-scan")
    leave(client, d)
    assert scan(client, d, "bob").json()["alerts"]
    assert card_call(client, "withdraw", d, "alice").status_code == 200
    assert count() == 0


def test_a_scan_and_an_alert_at_the_same_moment_never_lose_it(client):
    import asyncio
    import httpx
    from app.main import app

    async def both(c):
        scan_body = {"route_id": c["route_id"], "pickup_secret": pickup_secret(c, "bob"),
                     "box": make_box(c, device("bob")["device_id"], inbox_of("bob")["inbox_id"])}
        alert = {"route_id": c["route_id"], "pickup_secret": pickup_secret(c, "alice"), "payload": payload_for("race")}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
            return await asyncio.gather(ac.post("/v3/cards/alert", json=alert), ac.post("/v3/cards", json=scan_body))

    for n in range(12):
        c = waiting(client, f"race{n}")
        left, joined = client.portal.call(both, c)
        assert ("alerts" in joined.json()) == (left.json()["status"] == "left")


def test_alerts_expire_after_30_days_and_the_card_stays(client):
    c = waiting(client, "old")
    leave(client, c)
    sql("UPDATE card_alerts SET created_date = CURRENT_DATE - 30")
    client.portal.call(cron.cleanup_expired_subscriptions)
    assert count() == 1
    sql("UPDATE card_alerts SET created_date = CURRENT_DATE - 31")
    client.portal.call(cron.cleanup_expired_subscriptions)
    assert (count(), count("cards_waiting")) == (0, 1)
    leave(client, c)
    sql("UPDATE cards_waiting SET created_date = CURRENT_DATE - 181")
    client.portal.call(cron.cleanup_expired_subscriptions)
    assert (count(), count("cards_waiting")) == (0, 0)
    assert stat("messages_expired") == 2


def test_a_full_breaker_answers_503_and_stores_nothing(client, monkeypatch):
    c = waiting(client, "busy")
    monkeypatch.setattr(settings, "breaker_messages_per_hour", 0)
    response = leave(client, c)
    assert (response.status_code, response.json()) == (503, {"detail": "busy"})
    assert count() == 0


def test_the_row_names_only_the_card(client):
    c = waiting(client, "row")
    leave(client, c)
    row = sql("SELECT t::text FROM card_alerts t")
    assert c["route_id"] in row
    for value in (device("alice")["device_id"], raw_hash(device("alice")["device_id"]),
                  raw_hash(inbox_of("alice")["inbox_id"]), pickup_secret(c, "alice"), raw_hash(pickup_secret(c, "alice"))):
        assert value not in row


def test_the_migration_can_run_twice(client):
    import asyncio
    from pathlib import Path
    import asyncpg
    from tests.conftest import TEST_DATABASE_URL

    waiting(client, "again")
    leave(client, card("again"))

    async def run():
        conn = await asyncpg.connect(TEST_DATABASE_URL)
        try:
            await conn.execute((Path(__file__).resolve().parent.parent / "migrations/015_card_alerts.sql").read_text())
        finally:
            await conn.close()

    asyncio.run(run())
    assert count() == 1
