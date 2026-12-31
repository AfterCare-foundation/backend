"""Device registration, updates and "delete my data"."""

from tests.conftest import (
    create_inbox, delivery, device, fetch, inbox_of, notify_body, push_token_for, raw_hash, register, sha256_hex, sql,
)

MISMATCH = {"detail": "device_mismatch"}


def lang():
    return sql("SELECT lang FROM devices")


def test_register_without_lang_stores_en(client):
    register(client, "alice")
    assert lang() == "en"
    assert sql("SELECT device_id_hash FROM devices") == raw_hash(device("alice")["device_id"])
    assert sql("SELECT credential_hash FROM devices") == raw_hash(device("alice")["device_credential"])


def test_an_update_without_lang_keeps_de_and_with_lang_changes_it(client):
    register(client, "alice", lang="de")
    assert lang() == "de"
    client.post("/v3/devices", json={**device("alice"), "push_token": sha256_hex("new-token")})
    assert lang() == "de"
    assert sql("SELECT push_token FROM devices") == sha256_hex("new-token")
    client.post("/v3/devices", json={**device("alice"), "lang": "en"})
    assert lang() == "en"


def test_other_lang_values_become_en_and_are_not_echoed(client):
    response = client.post("/v3/devices", json={**device("alice"), "lang": "<script>"})
    assert response.status_code == 200 and "script" not in response.text
    assert lang() == "en"


def test_a_wrong_credential_gets_403_and_nothing_changes(client):
    register(client, "alice", lang="de")
    before = sql("SELECT push_token || lang FROM devices")
    response = client.post("/v3/devices", json={
        **device("alice"), "device_credential": sha256_hex("evil"), "push_token": sha256_hex("evil-token"), "lang": "en",
    })
    assert (response.status_code, response.json()) == (403, MISMATCH)
    assert sql("SELECT push_token || lang FROM devices") == before
    assert sql("SELECT count(*) FROM devices") == "1"


def test_the_push_token_format_is_checked_and_not_echoed(client, caplog):
    for platform, token in (("ios", "x" * 5), ("android", "bad token!"), ("ios", "deadbeef" * 12_000)):
        response = client.post("/v3/devices", json={**device("alice"), "platform": platform, "push_token": token})
        assert response.status_code == 422
        assert token[:8] not in response.text
    assert client.post("/v3/devices", json={**device("alice"), "platform": "windows"}).status_code == 422
    assert "x" * 5 not in caplog.text
    assert sql("SELECT count(*) FROM devices") == "0"


def test_the_new_device_breaker_refuses_new_devices_but_not_updates(client, monkeypatch):
    from app.config import settings

    register(client, "alice")
    monkeypatch.setattr(settings, "breaker_new_slots_per_hour", 1)
    from app.services import breakers

    breakers.new_slots.count = 1
    again = client.post("/v3/devices", json={**device("alice"), "lang": "de"})
    assert again.status_code == 200 and lang() == "de"
    new = client.post("/v3/devices", json=device("carol"))
    assert (new.status_code, new.json()) == (503, {"detail": "busy"})
    wrong = client.post("/v3/devices", json={**device("alice"), "device_credential": sha256_hex("x")})
    assert (wrong.status_code, wrong.json()) == (503, {"detail": "busy"})


def test_delete_my_data_removes_the_device_its_inboxes_and_messages_and_nothing_else(client, sent):
    register(client, "alice")
    register(client, "bob")
    create_inbox(client, "a1")
    create_inbox(client, "a2")
    create_inbox(client, "b1")
    client.post("/v3/notify", json=notify_body([delivery("alice", "a1")]))
    client.post("/v3/notify", json=notify_body([delivery("bob", "b1")]))
    client.post("/v3/cards", json={"route_id": "ab" * 32, "pickup_secret": "cd" * 32, "box": delivery("x", "y")["payload"]})
    tables = ("devices", "cards_waiting", "card_alerts", "cards_burned", "inboxes", "inbox_messages", "campaigns_used")
    before = {t: int(sql(f"SELECT count(*) FROM {t}")) for t in tables}
    stats_before = sql("SELECT count(*) FROM daily_stats WHERE metric = 'delete_requests'")

    response = client.request("DELETE", "/v3/devices", json={
        "device_id": device("alice")["device_id"], "device_credential": device("alice")["device_credential"],
        "inboxes": [inbox_of("a1"), inbox_of("a2")],
    })
    assert (response.status_code, response.json()) == (200, {"status": "ok"})
    after = {t: int(sql(f"SELECT count(*) FROM {t}")) for t in tables}
    assert after == {**before, "devices": 1, "inboxes": 1, "inbox_messages": 1}
    assert sql("SELECT device_id_hash FROM devices") == raw_hash(device("bob")["device_id"])
    assert sql("SELECT inbox_id_hash FROM inboxes") == raw_hash(inbox_of("b1")["inbox_id"])
    assert stats_before == "0" and sql("SELECT value FROM daily_stats WHERE metric = 'delete_requests'") == "1"
    assert fetch(client, "b1").status_code == 200


def test_delete_with_a_wrong_credential_or_a_foreign_inbox_deletes_nothing(client):
    register(client, "alice")
    register(client, "bob")
    create_inbox(client, "a1")
    create_inbox(client, "b1")
    mine = {"device_id": device("alice")["device_id"], "device_credential": device("alice")["device_credential"]}
    wrong = client.request("DELETE", "/v3/devices", json={**mine, "device_credential": sha256_hex("x"), "inboxes": []})
    unknown = client.request("DELETE", "/v3/devices", json={**mine, "device_id": sha256_hex("nobody"), "inboxes": []})
    assert (wrong.status_code, wrong.content) == (unknown.status_code, unknown.content) == (403, wrong.content)
    assert wrong.json() == MISMATCH
    foreign = client.request("DELETE", "/v3/devices", json={**mine, "inboxes": [inbox_of("a1"), {**inbox_of("b1"), "inbox_secret": sha256_hex("guess")}]})
    assert (foreign.status_code, foreign.json()) == (403, {"detail": "unknown_inbox"})
    assert (sql("SELECT count(*) FROM devices"), sql("SELECT count(*) FROM inboxes")) == ("2", "2")


def test_delete_accepts_no_inboxes_and_a_new_device_id_can_register_after(client):
    register(client, "alice")
    body = {"device_id": device("alice")["device_id"], "device_credential": device("alice")["device_credential"], "inboxes": []}
    assert client.request("DELETE", "/v3/devices", json=body).status_code == 200
    assert sql("SELECT count(*) FROM devices") == "0"
    assert client.request("DELETE", "/v3/devices", json=body).status_code == 403
    register(client, "alice")
    assert sql("SELECT count(*) FROM devices") == "1"
