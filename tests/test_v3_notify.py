"""Notify: no credential, no sender state, one stored message per known inbox."""

from uuid import uuid4

import pytest

from app.config import settings
from tests.conftest import (
    create_inbox, delivery, device, fetch, inbox_of, notify_body, payload_for, post_concurrently, register, sql,
)


def post(client, body):
    return client.post("/v3/notify", json=body)


def stored():
    return sql("SELECT count(*) FROM inbox_messages")


def test_notify_needs_no_credential_and_wakes_the_recipient(client, sent):
    register(client, "bob")
    create_inbox(client, "bob-inbox")
    response = post(client, notify_body([delivery("bob", "bob-inbox")]))
    assert (response.status_code, response.json()) == (200, {"status": "ok"})
    assert stored() == "1"
    assert [c["push_token"] for c in sent] == [device("bob")["push_token"]]
    assert fetch(client, "bob-inbox").json()["messages"][0]["enc"] == payload_for("msg")


def test_the_response_is_the_same_for_real_unknown_inbox_and_unknown_device(client, sent):
    register(client, "bob")
    create_inbox(client, "real")
    answers = {
        (r.status_code, r.content)
        for r in (
            post(client, notify_body([delivery("bob", "real")])),
            post(client, notify_body([delivery("bob", "no-such-inbox")])),
            post(client, notify_body([delivery("no-such-device", "real")])),
            post(client, notify_body([delivery("no-such-device", "no-such-inbox")])),
        )
    }
    assert answers == {(200, b'{"status":"ok"}')}
    assert stored() == "2"  # only the two for the real inbox
    assert len(sent) == 1  # only the real device with a stored message was woken


@pytest.mark.parametrize("length", [379, 381, 0])
def test_a_payload_that_is_not_380_chars_is_refused_and_stores_nothing(client, sent, length):
    create_inbox(client, "a")
    d = delivery("p", "a")
    d["payload"] = ("A" * length)
    assert post(client, notify_body([d])).status_code == 422
    assert stored() == "0"


def test_bad_base64_is_refused(client, sent):
    create_inbox(client, "a")
    d = delivery("p", "a")
    for bad in ("!" * 380, d["payload"][:-1] + "\n", "=" + d["payload"][1:]):
        assert post(client, notify_body([{**d, "payload": bad}])).status_code == 422
    assert stored() == "0"


def test_one_bad_delivery_stores_nothing_for_the_others(client, sent):
    create_inbox(client, "a")
    assert post(client, notify_body([delivery("p", "a"), {**delivery("p", "a"), "payload": "x"}])).status_code == 422
    assert stored() == "0"


def test_a_notify_carries_exactly_one_delivery(client, sent):
    """Rows of one transaction share a transaction id and sit side by side on disk: no batches."""
    create_inbox(client, "a")
    create_inbox(client, "b")
    two = post(client, notify_body([delivery("p", "a"), delivery("p", "b")]))
    assert two.status_code == 422
    assert stored() == "0"
    assert post(client, notify_body([delivery("p", "a")] * 100)).status_code == 422
    assert post(client, notify_body([])).status_code == 422
    assert post(client, notify_body([delivery("p", "a")])).status_code == 200
    assert stored() == "1"


def test_a_sender_credential_or_any_unknown_field_is_refused(client, sent):
    create_inbox(client, "a")
    body = notify_body([delivery("p", "a")])
    for extra in ({"device_credential": device("x")["device_credential"]}, {"sender": "x"}):
        assert post(client, {**body, **extra}).status_code == 422
    body["deliveries"][0]["et_hash"] = "0" * 64
    assert post(client, body).status_code == 422
    assert stored() == "0"


def test_malformed_json_and_ids_are_refused(client):
    assert client.post("/v3/notify", content=b"{", headers={"content-type": "application/json"}).status_code == 422
    assert client.post("/v3/notify", content=b"[]", headers={"content-type": "application/json"}).status_code == 422
    assert post(client, {"campaign_id": "nope", "deliveries": [delivery("p", "a")]}).status_code == 422
    assert post(client, notify_body([{**delivery("p", "a"), "inbox_id": "AB" * 32}])).status_code == 422


def test_a_reused_campaign_id_gets_409_and_stores_nothing_more(client, sent):
    create_inbox(client, "a")
    campaign = str(uuid4())
    assert post(client, notify_body([delivery("p", "a")], campaign)).status_code == 200
    again = post(client, notify_body([delivery("p", "a", "other")], campaign))
    assert (again.status_code, again.json()) == (409, {"detail": "campaign_already_used"})
    assert stored() == "1"


def test_the_used_campaign_table_holds_no_device_id(client, sent):
    register(client, "bob")
    create_inbox(client, "a")
    post(client, notify_body([delivery("bob", "a")]))
    assert sql(
        "SELECT string_agg(column_name, ',' ORDER BY column_name) FROM information_schema.columns "
        "WHERE table_name = 'campaigns_used'"
    ) == "campaign_id,used_date"
    assert device("bob")["device_id"] not in sql("SELECT string_agg(t::text, ' ') FROM campaigns_used t")


def test_the_messages_breaker_gives_503_and_stores_nothing(client, sent, monkeypatch):
    create_inbox(client, "a")
    monkeypatch.setattr(settings, "breaker_messages_per_hour", 1)
    assert post(client, notify_body([delivery("p", "a")])).status_code == 200
    campaign = str(uuid4())
    response = post(client, notify_body([delivery("p", "a")], campaign))
    assert (response.status_code, response.json()) == (503, {"detail": "busy"})
    assert stored() == "1"
    # the campaign id and the notify unit were given back
    monkeypatch.setattr(settings, "breaker_messages_per_hour", 2)
    assert post(client, notify_body([delivery("p", "a")], campaign)).status_code == 200
    assert stored() == "2"


def test_the_notifies_breaker_gives_503(client, sent, monkeypatch):
    create_inbox(client, "a")
    monkeypatch.setattr(settings, "breaker_notifies_per_hour", 1)
    assert post(client, notify_body([delivery("p", "a")])).status_code == 200
    assert post(client, notify_body([delivery("p", "a")])).status_code == 503
    assert stored() == "1"


def test_a_409_gives_the_breaker_units_back(client, sent, monkeypatch):
    create_inbox(client, "a")
    monkeypatch.setattr(settings, "breaker_messages_per_hour", 1)
    campaign = str(uuid4())
    assert post(client, notify_body([delivery("p", "a")], campaign)).status_code == 200
    monkeypatch.setattr(settings, "breaker_messages_per_hour", 2)
    assert post(client, notify_body([delivery("p", "a")], campaign)).status_code == 409
    assert post(client, notify_body([delivery("p", "a")])).status_code == 200


def test_a_notify_wakes_the_recipient_device_once(client, sent):
    register(client, "bob")
    create_inbox(client, "i1")
    post(client, notify_body([delivery("bob", "i1")]))
    assert stored() == "1" and len(sent) == 1


def test_a_dead_or_unknown_device_makes_no_difference_to_the_answer(client, monkeypatch):
    from app.services.push import PUSH_DEAD_TOKEN

    async def dead(token, platform, lang="en"):
        return PUSH_DEAD_TOKEN

    monkeypatch.setattr("app.services.v3_flow.send_push", dead)
    register(client, "bob")
    create_inbox(client, "a")
    assert post(client, notify_body([delivery("bob", "a")])).json() == {"status": "ok"}
    assert sql("SELECT value FROM daily_stats WHERE metric = 'pushes_dead'") == "1"


def _dead_fake(monkeypatch, calls, before=None):
    from app.services.push import PUSH_DEAD_TOKEN

    async def dead(token, platform, lang="en"):
        calls.append(token)
        if before is not None:
            await before()
        return PUSH_DEAD_TOKEN

    monkeypatch.setattr("app.services.v3_flow.send_push", dead)


def test_a_dead_token_is_cleared_and_never_called_again(client, sent, monkeypatch):
    from tests.conftest import push_token_for, token_of

    calls = []
    register(client, "bob")
    create_inbox(client, "a")
    _dead_fake(monkeypatch, calls)
    assert post(client, notify_body([delivery("bob", "a", "one")])).json() == {"status": "ok"}
    assert token_of("bob") == ""
    assert sql("SELECT value FROM daily_stats WHERE metric = 'pushes_dead'") == "1"
    assert post(client, notify_body([delivery("bob", "a", "two")])).json() == {"status": "ok"}
    assert len(calls) == 1 and stored() == "2"
    assert sql("SELECT value FROM daily_stats WHERE metric = 'pushes_dead'") == "1"
    # registering again restores the device
    monkeypatch.setattr("app.services.v3_flow.send_push", sent_fake(calls))
    register(client, "bob")
    assert token_of("bob") == push_token_for("bob")
    post(client, notify_body([delivery("bob", "a", "three")]))
    assert calls[-1] == push_token_for("bob") and len(calls) == 2


def sent_fake(calls):
    from app.services.push import PUSH_OK

    async def ok(token, platform, lang="en"):
        calls.append(token)
        return PUSH_OK

    return ok


def test_a_reregistration_during_the_send_keeps_the_new_token(client, sent, monkeypatch):
    from tests.conftest import push_token_for, swap_token_async

    register(client, "bob")
    create_inbox(client, "a")

    async def reregister():
        await swap_token_async("bob", push_token_for("bob-new"))

    _dead_fake(monkeypatch, [], before=reregister)
    assert post(client, notify_body([delivery("bob", "a")])).status_code == 200
    from tests.conftest import token_of

    assert token_of("bob") == push_token_for("bob-new")
    assert sql("SELECT value FROM daily_stats WHERE metric = 'pushes_dead'") == "1"


def test_more_concurrent_notifies_than_pool_connections_all_finish(client, sent):
    """Each wake-up needs a pool connection: the request must not hold its own meanwhile."""
    import app.database as database

    n = database.pool.get_max_size() * 2
    for i in range(n):
        register(client, f"d{i}")
        create_inbox(client, f"i{i}")
    bodies = [notify_body([delivery(f"d{i}", f"i{i}")]) for i in range(n)]
    responses = post_concurrently(client, "/v3/notify", bodies)
    assert {r.status_code for r in responses} == {200}
    assert stored() == str(n)
    assert len(sent) == n
