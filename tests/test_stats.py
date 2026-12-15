# Anonymous daily counts: right numbers, no identifiers, never breaks the app.

import json

from tests.conftest import (
    card, create_inbox, delivery, device, fetch, inbox_of, notify_body, pair, register, scan, sql,
)


def _stats() -> dict:
    rows = sql("SELECT metric || '=' || value FROM daily_stats ORDER BY metric")
    return dict(line.split("=") for line in rows.splitlines() if line)


def test_a_normal_day_is_counted(client, sent):
    p = pair(client, "pink")
    create_inbox(client, "bob-extra")
    client.post("/v3/notify", json=notify_body([delivery("bob", "bob:pink")]))
    messages = fetch(client, "bob:pink", first_open_today=True, first_open_this_month=True).json()["messages"]
    client.post("/v3/inbox/confirm", json={"inboxes": [inbox_of("bob:pink")], "ids": [messages[0]["id"]]})
    assert _stats() == {
        "devices_new": "2", "slots_joined": "2", "pairings_completed": "1", "notify_taps": "1",
        "messages_sent": "1", "messages_collected": "1", "pushes_ok": "1",
        "first_open_today": "1", "first_open_this_month": "1",
    }
    assert p


def test_rescans_do_not_count_twice(client, sent):
    c = card("again")
    scan(client, c, "alice")
    scan(client, c, "alice")
    scan(client, c, "bob")
    scan(client, c, "bob")
    scan(client, c, "carol")
    assert _stats() == {"slots_joined": "2", "pairings_completed": "1"}


def test_a_notify_to_nobody_is_counted_but_is_not_a_tap(client, sent):
    client.post("/v3/notify", json=notify_body([delivery("ghost", "nowhere")]))
    assert _stats() == {"deliveries_no_recipient": "1"}


def test_delete_requests_are_counted(client, sent):
    register(client, "alice")
    client.request("DELETE", "/v3/devices", json={
        "device_id": device("alice")["device_id"], "device_credential": device("alice")["device_credential"], "inboxes": [],
    })
    assert _stats()["delete_requests"] == "1"


def test_the_stats_table_holds_only_names_and_numbers(client, sent):
    pair(client, "pink")
    columns = sql("SELECT string_agg(column_name, ',' ORDER BY column_name) FROM information_schema.columns "
                  "WHERE table_name = 'daily_stats'")
    assert columns == "day,metric,value"
    dump = json.dumps(sql("SELECT * FROM daily_stats"))
    assert device("alice")["device_id"] not in dump and card("pink")["route_id"] not in dump


def test_a_stats_failure_never_breaks_the_request(client, sent):
    sql("ALTER TABLE daily_stats RENAME TO daily_stats_off")
    try:
        register(client, "bob")
        create_inbox(client, "b")
        response = client.post("/v3/notify", json=notify_body([delivery("bob", "b")]))
        assert response.status_code == 200
        assert len(fetch(client, "b").json()["messages"]) == 1
    finally:
        sql("ALTER TABLE daily_stats_off RENAME TO daily_stats")
