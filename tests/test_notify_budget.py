"""Notify budget: junk can't use up real users' budget, and one inbox has a cap.

Every notify takes a notify unit (each writes a campaign id). Only a message
actually stored takes a message unit. A full inbox drops the delivery with the
same answer as an unknown inbox.
"""

from uuid import uuid4

from app.config import settings
from tests.conftest import (
    create_inbox, delivery, fetch, inbox_of, notify_body, post_concurrently, register, sql,
)

OK = (200, b'{"status":"ok"}')


def post(client, body):
    response = client.post("/v3/notify", json=body)
    return response.status_code, response.content


def stored():
    return int(sql("SELECT count(*) FROM inbox_messages"))


def unread(client, name):
    return len(fetch(client, name).json()["messages"])


def test_notifies_to_unknown_inboxes_leave_the_message_budget_alone(client, sent, monkeypatch):
    monkeypatch.setattr(settings, "breaker_messages_per_hour", 1)
    create_inbox(client, "real")
    for _ in range(20):
        assert post(client, notify_body([delivery("p", "no-such-inbox")])) == OK
    assert post(client, notify_body([delivery("p", "real")])) == OK
    assert stored() == 1


def test_notifies_to_a_full_inbox_leave_the_message_budget_alone(client, sent, monkeypatch):
    monkeypatch.setattr(settings, "inbox_max_messages", 1)
    monkeypatch.setattr(settings, "breaker_messages_per_hour", 2)
    create_inbox(client, "flooded")
    create_inbox(client, "other")
    for _ in range(20):
        assert post(client, notify_body([delivery("p", "flooded")])) == OK
    assert post(client, notify_body([delivery("p", "other")])) == OK
    assert (unread(client, "flooded"), unread(client, "other")) == (1, 1)


def test_junk_still_counts_against_the_notifies_breaker(client, sent, monkeypatch):
    """The notifies breaker is the database guard: every notify writes a campaign id."""
    monkeypatch.setattr(settings, "breaker_notifies_per_hour", 2)
    assert post(client, notify_body([delivery("p", "no-such-inbox")])) == OK
    assert post(client, notify_body([delivery("p", "no-such-inbox")])) == OK
    assert post(client, notify_body([delivery("p", "no-such-inbox")]))[0] == 503


def test_a_full_inbox_answers_like_an_unknown_one_and_wakes_nobody(client, sent, monkeypatch):
    monkeypatch.setattr(settings, "inbox_max_messages", 2)
    register(client, "bob")
    create_inbox(client, "bob-inbox")
    answers = {post(client, notify_body([delivery("bob", "bob-inbox", f"m{i}")])) for i in range(5)}
    answers.add(post(client, notify_body([delivery("bob", "no-such-inbox")])))
    assert answers == {OK}
    assert unread(client, "bob-inbox") == 2
    assert len(sent) == 2  # only the stored ones woke the phone


def test_the_oldest_messages_are_kept_when_the_inbox_is_full(client, sent, monkeypatch):
    monkeypatch.setattr(settings, "inbox_max_messages", 2)
    create_inbox(client, "a")
    for label in ("first", "second", "third"):
        post(client, notify_body([delivery("p", "a", label)]))
    from tests.conftest import payload_for

    assert {m["enc"] for m in fetch(client, "a").json()["messages"]} == {payload_for("first"), payload_for("second")}


def test_confirming_messages_makes_room_again(client, sent, monkeypatch):
    monkeypatch.setattr(settings, "inbox_max_messages", 1)
    create_inbox(client, "a")
    post(client, notify_body([delivery("p", "a", "one")]))
    post(client, notify_body([delivery("p", "a", "dropped")]))
    messages = fetch(client, "a").json()["messages"]
    assert len(messages) == 1
    client.post("/v3/inbox/confirm", json={"inboxes": [inbox_of("a")], "ids": [messages[0]["id"]]})
    post(client, notify_body([delivery("p", "a", "two")]))
    assert unread(client, "a") == 1


def test_concurrent_notifies_cannot_race_past_the_cap(client, sent, monkeypatch):
    monkeypatch.setattr(settings, "inbox_max_messages", 3)
    create_inbox(client, "a")
    bodies = [notify_body([delivery("p", "a", f"m{i}")]) for i in range(20)]
    responses = post_concurrently(client, "/v3/notify", bodies)
    assert {r.status_code for r in responses} == {200}
    assert stored() == 3


def test_the_cap_is_per_inbox(client, sent, monkeypatch):
    monkeypatch.setattr(settings, "inbox_max_messages", 1)
    for name in ("a", "b", "c"):
        create_inbox(client, name)
        post(client, notify_body([delivery("p", name)]))
        post(client, notify_body([delivery("p", name)]))
    assert stored() == 3


def test_a_503_from_the_messages_breaker_gives_back_the_campaign_and_the_notify_unit(client, sent, monkeypatch):
    monkeypatch.setattr(settings, "breaker_messages_per_hour", 0)
    monkeypatch.setattr(settings, "breaker_notifies_per_hour", 1)
    create_inbox(client, "a")
    campaign = str(uuid4())
    assert post(client, notify_body([delivery("p", "a")], campaign))[0] == 503
    assert sql("SELECT count(*) FROM campaigns_used") == "0"
    monkeypatch.setattr(settings, "breaker_messages_per_hour", 1)
    assert post(client, notify_body([delivery("p", "a")], campaign)) == OK
    assert stored() == 1
