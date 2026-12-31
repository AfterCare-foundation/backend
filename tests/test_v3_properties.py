"""Whole-database properties after a full cycle (privacy invariants 2, 3 and 5)."""

import hashlib
import logging

from tests.conftest import (
    card, card_call, create_inbox, delivery, device, fetch, inbox_of, notify_body, pair, pickup_secret, raw_hash, sha256_hex, sql,
    TEST_DATABASE_URL,
)

TABLES = ("devices", "cards_waiting", "card_alerts", "cards_burned", "inboxes", "inbox_messages", "campaigns_used", "daily_stats")


def entities(label):
    """Every raw value and stored hash that names one thing: a device, an inbox or the card."""
    c = card(label)
    return {
        "device alice": [device("alice")["device_id"], raw_hash(device("alice")["device_id"])],
        "device bob": [device("bob")["device_id"], raw_hash(device("bob")["device_id"])],
        "inbox alice": [inbox_of(f"alice:{label}")["inbox_id"], raw_hash(inbox_of(f"alice:{label}")["inbox_id"])],
        "inbox bob": [inbox_of(f"bob:{label}")["inbox_id"], raw_hash(inbox_of(f"bob:{label}")["inbox_id"])],
        "card": [c["route_id"], hashlib.sha256(c["route_bytes"]).hexdigest()],
    }


def dump():
    tables = sql("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1").splitlines()
    assert set(TABLES) <= set(tables)
    return {t: [r for r in sql(f'SELECT t::text FROM "{t}" t').splitlines() if r] for t in tables}


def run_cycle(client):
    p = pair(client, "cycle")
    # alice alerts bob and bob alerts alice, one delivery per request
    for sender, receiver in (("alice", "bob"), ("bob", "alice")):
        r = client.post("/v3/notify", json=notify_body([
            {"device_id": device(receiver)["device_id"], "inbox_id": inbox_of(f"{receiver}:cycle")["inbox_id"],
             "payload": delivery("x", "y", f"from-{sender}")["payload"]}
        ]))
        assert r.status_code == 200
    return p


def test_no_row_links_two_devices_a_device_to_a_card_or_inbox_or_two_inboxes(client, sent):
    run_cycle(client)
    ents = entities("cycle")
    for table, rows in dump().items():
        for row in rows:
            named = [name for name, values in ents.items() if any(v in row for v in values)]
            assert len(named) <= 1, f"{table} row names {named}"


def test_after_both_confirm_no_card_row_is_left_and_the_burn_is_a_hash(client, sent):
    run_cycle(client)
    d = dump()
    assert d["cards_waiting"] == []
    assert len(d["cards_burned"]) == 1
    assert card("cycle")["route_id"] not in d["cards_burned"][0]
    assert len(d["devices"]) == 2 and len(d["inboxes"]) == 2 and len(d["inbox_messages"]) == 2


def test_nothing_in_the_database_holds_a_secret_in_the_clear(client, sent):
    run_cycle(client)
    secrets = [device(n)["device_credential"] for n in ("alice", "bob")]
    secrets += [inbox_of(f"{n}:cycle")["inbox_secret"] for n in ("alice", "bob")]
    everything = " ".join(" ".join(rows) for rows in dump().values())
    for s in secrets:
        assert s not in everything


def test_no_column_holds_a_raw_inbox_id_device_id_or_secret(client, sent):
    run_cycle(client)
    raw = []
    for n in ("alice", "bob"):
        raw += [device(n)["device_id"], device(n)["device_credential"]]
        raw += [inbox_of(f"{n}:cycle")["inbox_id"], inbox_of(f"{n}:cycle")["inbox_secret"]]
        raw.append(pickup_secret(card("cycle"), n))
    everything = " ".join(" ".join(rows) for rows in dump().values())
    for value in raw:
        assert value not in everything


def test_the_schema_has_no_column_that_could_link(client):
    columns = sql(
        "SELECT string_agg(table_name || '.' || column_name, ',' ORDER BY table_name, column_name) "
        "FROM information_schema.columns WHERE table_schema = 'public' AND table_name <> 'daily_stats'"
    ).split(",")
    for name in columns:
        table, col = name.split(".")
        if table == "inbox_messages":
            assert col in ("id", "inbox_id_hash", "payload", "created_date")
        if table == "card_alerts":
            assert col in ("id", "route_id", "payload", "created_date")
        if table == "devices":
            assert col in ("device_id_hash", "credential_hash", "push_token", "platform", "lang", "created_date", "last_seen")
    # the only foreign keys point from a message to its inbox and from a left alert to its card
    fks = sql(
        "SELECT string_agg(conrelid::regclass || '->' || confrelid::regclass, ',' ORDER BY conrelid::regclass::text) FROM pg_constraint "
        "WHERE contype = 'f' AND connamespace = 'public'::regnamespace"
    )
    assert fks == "card_alerts->cards_waiting,inbox_messages->inboxes"


def test_logs_hold_no_id_hash_secret_token_box_or_payload(client, sent, caplog):
    with caplog.at_level(logging.DEBUG):
        run_cycle(client)
        client.post("/v3/inbox", json={"inboxes": [inbox_of("alice:cycle"), inbox_of("ghost")]})
        client.post("/v3/cards/pickup", json={"route_id": card("none")["route_id"], "pickup_secret": sha256_hex("s")})
        client.post("/v3/notify", content=b"{", headers={"content-type": "application/json"})
        client.post("/v3/cards/withdraw", json={"route_id": card("cycle")["route_id"], "pickup_secret": pickup_secret(card("cycle"), "alice")})
        client.post("/v3/cards/withdraw", json={"route_id": card("none")["route_id"], "pickup_secret": sha256_hex("s")})
        client.request("DELETE", "/v3/inboxes", json={"inboxes": [inbox_of("alice:cycle"), inbox_of("ghost")]})
        client.request("DELETE", "/v3/devices", json={
            "device_id": device("alice")["device_id"], "device_credential": device("alice")["device_credential"],
            "inboxes": [inbox_of("alice:cycle")],
        })
    assert_no_needle_in_logs(caplog)
    assert TEST_DATABASE_URL  # keep the import used


def log_needles():
    c = card("cycle")
    needles = [c["route_id"], hashlib.sha256(c["route_bytes"]).hexdigest()]
    for n in ("alice", "bob"):
        needles += [
            device(n)["device_id"], raw_hash(device(n)["device_id"]), device(n)["device_credential"],
            device(n)["push_token"], inbox_of(f"{n}:cycle")["inbox_id"], inbox_of(f"{n}:cycle")["inbox_secret"],
            raw_hash(inbox_of(f"{n}:cycle")["inbox_id"]),
        ]
    return needles + [delivery("x", "y", "from-alice")["payload"][:40], sha256_hex("s")]


def assert_no_needle_in_logs(caplog):
    needles = log_needles()
    for record in caplog.records:
        text = record.getMessage() + str(record.args) + str(record.exc_text)
        for needle in needles:
            assert needle not in text


def test_logs_stay_clean_when_a_push_token_is_dead_on_both_paths(client, sent, caplog, monkeypatch):
    from app.services import wake_hold
    from app.services.push import PUSH_DEAD_TOKEN
    from tests.conftest import push_token_for, swap_token_async

    async def dead(token, platform, lang="en"):
        await swap_token_async("bob", push_token_for("bob-new"))
        return PUSH_DEAD_TOKEN

    monkeypatch.setattr("app.services.v3_flow.send_push", dead)
    monkeypatch.setattr("app.services.wake_hold.send_push", dead)
    with caplog.at_level(logging.DEBUG):
        run_cycle(client)
        for name in ("alice", "bob"):
            client.post("/v3/devices", json=device(name))
        notify = {"device_id": device("bob")["device_id"], "inbox_id": inbox_of("bob:cycle")["inbox_id"],
                  "payload": delivery("x", "y", "again")["payload"]}
        assert client.post("/v3/notify", json=notify_body([notify])).status_code == 200
        wake_hold.tracker._held[raw_hash(device("alice")["device_id"])] = 0.0
        client.portal.call(wake_hold.send_held, [raw_hash(device("alice")["device_id"])])
    assert_no_needle_in_logs(caplog)
    extra = [push_token_for("bob-new"), push_token_for("alice")]
    for record in caplog.records:
        text = record.getMessage() + str(record.args) + str(record.exc_text)
        assert not any(t in text for t in extra)
