"""POST /v2/notify."""

import hashlib
import logging
from uuid import uuid4

from app.services.push import PUSH_DEAD_TOKEN, PUSH_OK
from tests.conftest import payload_for, post_concurrently, push_token_for, sha256_hex, sql, v2_card

PAYLOAD = payload_for("v2")  # 380 Base64 chars


def join(client, c):
    r = client.post("/v2/slots", json={k: c[k] for k in ("route_id", "slot_secret", "sealed_push")})
    assert r.status_code == 200, r.text


def pair(client, card, a="a", b="b"):
    join(client, v2_card(card, a))
    join(client, v2_card(card, b))


def delivery(card, phone, payload=PAYLOAD):
    c = v2_card(card, phone)
    return {"route_id": c["route_id"], "slot_secret": c["slot_secret"], "seal_key": c["seal_key"], "payload": payload}


def notify(client, deliveries, campaign_id=None):
    return client.post("/v2/notify", json={"campaign_id": campaign_id or str(uuid4()), "deliveries": deliveries})


def count(table):
    return int(sql(f"SELECT COUNT(*) FROM {table}"))


def stat(metric):
    return sql(f"SELECT value FROM daily_stats WHERE metric = '{metric}'")


def hash_of(card, phone):
    return hashlib.sha256(bytes.fromhex(v2_card(card, phone)["slot_secret"])).hexdigest()


def test_notify_stores_for_the_partner_and_wakes_them(client, sent):
    pair(client, "pink")
    r = notify(client, [delivery("pink", "a")])
    assert (r.status_code, r.json()) == (200, {"status": "ok", "sent": 1, "waiting": 0})
    assert sql("SELECT n FROM slot_mailbox") == "2"
    assert sent == [{"push_token": push_token_for("b"), "platform": "ios", "lang": "en"}]
    assert (stat("pushes_ok"), stat("messages_sent"), stat("notify_taps")) == ("1", "1", "1")


def test_card_without_partner_is_waiting(client, sent):
    join(client, v2_card("pink", "a"))
    r = notify(client, [delivery("pink", "a")])
    assert r.json() == {"status": "ok", "sent": 0, "waiting": 1}
    assert count("slot_mailbox") == 0 and sent == []
    assert stat("deliveries_no_recipient") == "1"


def test_wrong_secret_changes_nothing_and_keeps_the_campaign_usable(client, sent):
    pair(client, "pink")
    campaign = str(uuid4())
    pair(client, "blue")
    bad = {**delivery("blue", "a"), "slot_secret": sha256_hex("wrong")}
    r = notify(client, [delivery("pink", "a"), bad], campaign)
    assert (r.status_code, r.json()) == (403, {"detail": "unknown_card"})
    assert count("slot_mailbox") == 0 and count("used_campaigns") == 0
    assert sql("SELECT SUM(sends_day_count) FROM slots") == "0"
    assert notify(client, [delivery("pink", "a")], campaign).status_code == 200


def test_someone_elses_route_is_refused(client, sent):
    pair(client, "pink")
    pair(client, "blue")
    mixed = {**delivery("pink", "a"), "route_id": v2_card("blue", "a")["route_id"]}
    r = notify(client, [mixed])
    assert (r.status_code, r.json()) == (403, {"detail": "unknown_card"})
    assert count("slot_mailbox") == 0


def test_replayed_campaign_is_409_and_stores_nothing_twice(client, sent):
    pair(client, "pink")
    campaign = str(uuid4())
    assert notify(client, [delivery("pink", "a")], campaign).status_code == 200
    r = notify(client, [delivery("pink", "a")], campaign)
    assert (r.status_code, r.json()) == (409, {"detail": "campaign_already_used"})
    assert count("slot_mailbox") == 1 and len(sent) == 1


def test_duplicate_route_in_one_request_is_422(client, sent):
    pair(client, "pink")
    r = notify(client, [delivery("pink", "a"), delivery("pink", "a")])
    assert r.status_code == 422 and count("slot_mailbox") == 0


def test_send_limits_per_day_and_window(client, sent):
    pair(client, "pink")
    assert notify(client, [delivery("pink", "a")]).status_code == 200
    assert notify(client, [delivery("pink", "a")]).status_code == 200
    campaign = str(uuid4())
    r = notify(client, [delivery("pink", "a")], campaign)
    assert (r.status_code, r.json()) == (429, {"detail": "send_limit"})
    assert count("slot_mailbox") == 2
    # A new day resets the day counter; the refused request used no campaign id.
    sql("UPDATE slots SET sends_day = CURRENT_DATE - 1")
    assert notify(client, [delivery("pink", "a")], campaign).status_code == 200
    assert notify(client, [delivery("pink", "a")]).status_code == 200
    # 4 in the window now: a new day does not help.
    sql("UPDATE slots SET sends_day = CURRENT_DATE - 1")
    assert notify(client, [delivery("pink", "a")]).status_code == 429
    sql("UPDATE slots SET sends_window_start = CURRENT_DATE - 29")
    assert notify(client, [delivery("pink", "a")]).status_code == 429
    sql("UPDATE slots SET sends_window_start = CURRENT_DATE - 30")
    assert notify(client, [delivery("pink", "a")]).status_code == 200
    assert sql(f"SELECT sends_window_count FROM slots WHERE slot_hash = '{hash_of('pink', 'a')}'") == "1"


def test_a_refused_request_uses_no_budget(client, sent):
    pair(client, "pink")
    pair(client, "blue")
    sql(
        "UPDATE slots SET sends_day = CURRENT_DATE, sends_day_count = 2, sends_window_start = CURRENT_DATE, "
        f"sends_window_count = 2 WHERE slot_hash = '{hash_of('blue', 'a')}'"
    )
    r = notify(client, [delivery("pink", "a"), delivery("blue", "a")])
    assert r.status_code == 429
    assert sql("SELECT SUM(sends_day_count) FROM slots") == "2"
    assert count("slot_mailbox") == 0 and count("used_campaigns") == 0


def test_parallel_notifies_respect_the_limit(client, sent):
    pair(client, "pink")
    bodies = [{"campaign_id": str(uuid4()), "deliveries": [delivery("pink", "a")]} for _ in range(5)]
    results = post_concurrently(client, "/v2/notify", bodies)
    assert sorted(r.status_code for r in results) == [200, 200, 429, 429, 429]
    assert count("slot_mailbox") == 2


def test_opposite_order_requests_do_not_deadlock(client, sent):
    pair(client, "pink")
    pair(client, "blue")
    bodies = [
        {"campaign_id": str(uuid4()), "deliveries": [delivery("pink", "a"), delivery("blue", "a")]},
        {"campaign_id": str(uuid4()), "deliveries": [delivery("blue", "b"), delivery("pink", "b")]},
    ]
    results = post_concurrently(client, "/v2/notify", bodies)
    assert [r.status_code for r in results] == [200, 200]


def test_dead_recipient_is_not_pushed(client, sent):
    pair(client, "pink")
    sql(f"UPDATE slots SET dead_since = CURRENT_DATE WHERE slot_hash = '{hash_of('pink', 'b')}'")
    r = notify(client, [delivery("pink", "a")])
    assert r.json()["sent"] == 1 and sent == []
    assert count("slot_mailbox") == 1


def test_unopenable_seal_does_not_stop_the_others(client, sent):
    pair(client, "pink")
    join(client, v2_card("blue", "a"))
    join(client, v2_card("blue", "b", seal_key=sha256_hex("other key")))
    r = notify(client, [delivery("pink", "a"), delivery("blue", "a")])
    assert r.json() == {"status": "ok", "sent": 2, "waiting": 0}
    assert count("slot_mailbox") == 2
    assert [c["push_token"] for c in sent] == [push_token_for("b")]
    assert stat("pushes_failed") == "1"


def test_only_the_dead_slot_is_marked(client, monkeypatch):
    async def fake(push_token, platform, lang="en"):
        return PUSH_DEAD_TOKEN if push_token == push_token_for("pink-b") else PUSH_OK

    monkeypatch.setattr("app.services.v2_flow.send_push", fake)
    for card in ("pink", "blue", "green"):
        join(client, v2_card(card, "a"))
        join(client, v2_card(card, f"{card}-b"))
    r = notify(client, [delivery(c, "a") for c in ("pink", "blue", "green")])
    assert r.json()["sent"] == 3
    assert sql("SELECT slot_hash FROM slots WHERE dead_since IS NOT NULL") == hash_of("pink", "pink-b")
    assert stat("pushes_dead") == "1" and stat("pushes_ok") == "2"


def test_partner_gone_means_waiting(client, sent):
    pair(client, "pink")
    sql(f"DELETE FROM slots WHERE slot_hash = '{hash_of('pink', 'b')}'")
    assert notify(client, [delivery("pink", "a")]).json() == {"status": "ok", "sent": 0, "waiting": 1}


def test_no_table_holds_the_seal_key_or_token_after_notify(client, sent):
    pair(client, "pink")
    assert notify(client, [delivery("pink", "a")]).status_code == 200
    tables = sql("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").split("\n")
    assert "slot_mailbox" in tables
    dump = "\n".join(sql(f'SELECT t::text FROM "{t}" t') for t in tables)
    for secret in (v2_card("pink", "a")["seal_key"], push_token_for("a"), push_token_for("b")):
        assert secret not in dump


def test_logs_hold_no_route_key_secret_payload_or_token(client, sent, caplog):
    caplog.set_level(logging.DEBUG)
    pair(client, "pink")
    join(client, v2_card("blue", "a"))
    join(client, v2_card("blue", "b", seal_key=sha256_hex("other key")))  # a seal failure logs too
    c = v2_card("pink", "a")
    notify(client, [delivery("pink", "a"), delivery("blue", "a")])
    notify(client, [{**delivery("pink", "a"), "slot_secret": sha256_hex("wrong")}])
    secrets = [
        c["route_id"], c["seal_key"], c["slot_secret"], PAYLOAD, push_token_for("a"), push_token_for("b"),
        v2_card("blue", "a")["route_id"], c["sealed_push"],
    ]
    text = "\n".join(r.getMessage() for r in caplog.records)
    for secret in secrets:
        assert secret not in text
