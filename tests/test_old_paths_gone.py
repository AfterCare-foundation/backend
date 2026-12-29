"""v1 and v2.1 are removed: an old app build gets a clean 404 and nothing is stored."""

import pytest

from tests.conftest import payload_for, sha256_hex, sql

H = sha256_hex("old")
BLOB = payload_for("old")
CARD = {"route_id": H, "slot_secret": H}
CAMPAIGN = "6f9619ff-8b86-d011-b42d-00c04fc964ff"

OLD_REQUESTS = [
    ("POST", "/subscribe", {
        "et_hash": H, "push_id_hash": H, "push_token": H, "platform": "ios", "device_credential": H,
    }),
    ("DELETE", "/subscribe", {"push_id_hash": H, "device_credential": H}),
    ("POST", "/notify", {
        "sender_push_id_hash": H, "device_credential": H, "campaign_id": CAMPAIGN,
        "deliveries": [{"et_hash": H, "encrypted_payload": BLOB}],
    }),
    ("POST", "/update-push-id", {
        "old_push_id_hash": H, "new_push_id_hash": H, "new_push_token": H, "new_platform": "ios",
        "device_credential": H,
    }),
    ("POST", "/inbox", {"push_id_hash": H, "device_credential": H}),
    ("POST", "/inbox/confirm", {
        "push_id_hash": H, "device_credential": H, "ids": [CAMPAIGN],
    }),
    ("POST", "/v2/slots", {**CARD, "sealed_push": BLOB, "key_box": BLOB}),
    ("POST", "/v2/slots/reseal", {"cards": [{**CARD, "sealed_push": BLOB}]}),
    ("POST", "/v2/notify", {
        "campaign_id": CAMPAIGN, "deliveries": [{**CARD, "seal_key": H, "payload": BLOB}],
    }),
    ("POST", "/v2/inbox", {"cards": [CARD]}),
    ("POST", "/v2/inbox/confirm", {"cards": [CARD], "ids": [CAMPAIGN]}),
    ("POST", "/v2/keys/confirm", {"cards": [CARD]}),
    ("POST", "/v2/forget", {"cards": [CARD]}),
]

# "devices" was a v1 table; since migration 014 it is the name of the v3 device table.
OLD_TABLES = (
    "token_subscriptions", "mailbox", "notification_campaigns", "burned_codes",
    "slots", "slot_mailbox", "burned_routes", "used_campaigns",
)
NEW_TABLES = ("devices", "cards_waiting", "card_alerts", "cards_burned", "inboxes", "inbox_messages", "campaigns_used")


@pytest.mark.parametrize("method,path,body", OLD_REQUESTS, ids=[f"{m} {p}" for m, p, _ in OLD_REQUESTS])
def test_old_path_answers_404_and_stores_nothing(client, method, path, body):
    response = client.request(method, path, json=body)
    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}
    for table in NEW_TABLES:
        assert sql(f"SELECT count(*) FROM {table}") == "0"


def test_the_old_tables_are_gone(client):
    present = sql("SELECT string_agg(tablename, ',') FROM pg_tables WHERE schemaname = 'public'").split(",")
    assert not set(present) & set(OLD_TABLES)
