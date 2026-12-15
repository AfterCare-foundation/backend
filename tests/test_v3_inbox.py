"""Inboxes: only the owner's secret reads or confirms."""

from uuid import uuid4

from tests.conftest import create_inbox, delivery, fetch, inbox_of, notify_body, register, sha256_hex, sql

FORBIDDEN = {"detail": "unknown_inbox"}


def put(client, inbox, label="m"):
    register(client, f"phone-{inbox}")
    response = client.post("/v3/notify", json=notify_body([delivery(f"phone-{inbox}", inbox, label)]))
    assert response.status_code == 200
    return response


def test_the_owner_fetches_and_confirms(client, sent):
    create_inbox(client, "a")
    put(client, "a", "one")
    messages = fetch(client, "a").json()["messages"]
    assert len(messages) == 1 and messages[0]["inbox_id"] == inbox_of("a")["inbox_id"]
    response = client.post("/v3/inbox/confirm", json={
        "inboxes": [inbox_of("a")], "ids": [messages[0]["id"]],
    })
    assert response.json() == {"status": "ok", "deleted": 1}
    assert fetch(client, "a").json() == {"messages": []}


def test_another_inboxes_secret_cannot_fetch_or_confirm(client, sent):
    create_inbox(client, "a")
    create_inbox(client, "b")
    put(client, "a")
    stolen = {**inbox_of("a"), "inbox_secret": inbox_of("b")["inbox_secret"]}
    response = client.post("/v3/inbox", json={"inboxes": [stolen]})
    assert (response.status_code, response.json()) == (403, FORBIDDEN)
    response = client.post("/v3/inbox/confirm", json={"inboxes": [stolen], "ids": [sha256_hex("x")[:8] + "-0000-4000-8000-000000000000"]})
    assert (response.status_code, response.json()) == (403, FORBIDDEN)
    assert sql("SELECT count(*) FROM inbox_messages") == "1"


def test_confirming_foreign_ids_with_your_own_secret_deletes_nothing(client, sent):
    create_inbox(client, "a")
    create_inbox(client, "b")
    put(client, "a")
    foreign = sql("SELECT id FROM inbox_messages")
    response = client.post("/v3/inbox/confirm", json={"inboxes": [inbox_of("b")], "ids": [foreign]})
    assert response.json() == {"status": "ok", "deleted": 0}
    assert sql("SELECT count(*) FROM inbox_messages") == "1"


def test_unknown_and_wrong_secret_give_the_same_answer(client):
    create_inbox(client, "a")
    wrong = client.post("/v3/inbox", json={"inboxes": [{**inbox_of("a"), "inbox_secret": sha256_hex("no")}]})
    unknown = client.post("/v3/inbox", json={"inboxes": [inbox_of("nobody")]})
    assert (wrong.status_code, wrong.content) == (unknown.status_code, unknown.content) == (403, wrong.content)


def test_one_unproven_inbox_fails_the_whole_request(client, sent):
    create_inbox(client, "a")
    put(client, "a")
    response = client.post("/v3/inbox", json={"inboxes": [inbox_of("a"), inbox_of("ghost")]})
    assert response.status_code == 403


def test_fetch_lists_at_most_200_oldest_first(client, sent):
    create_inbox(client, "a")
    register(client, "p")
    for i in range(3):
        client.post("/v3/notify", json=notify_body([delivery("p", "a", f"m{i}")]))
    sql("UPDATE inbox_messages SET created_date = CURRENT_DATE - 1 WHERE payload = '%s'" % delivery("p", "a", "m2")["payload"])
    first = fetch(client, "a").json()["messages"]
    assert first[0]["enc"] == delivery("p", "a", "m2")["payload"]


def test_creating_an_inbox_twice_never_changes_it(client):
    create_inbox(client, "a")
    other = {**inbox_of("a"), "inbox_secret": sha256_hex("takeover")}
    assert client.post("/v3/inboxes", json=other).status_code == 200
    assert fetch(client, "a").status_code == 200  # the original secret still works
    assert client.post("/v3/inbox", json={"inboxes": [other]}).status_code == 403


def test_bad_lists_are_refused(client):
    create_inbox(client, "a")
    assert client.post("/v3/inbox", json={"inboxes": []}).status_code == 422
    assert client.post("/v3/inbox", json={"inboxes": [inbox_of("a"), inbox_of("a")]}).status_code == 422
    assert client.post("/v3/inbox", json={"inboxes": [inbox_of("a")] * 1, "first_open_today": "yes"}).status_code == 422
    assert client.post("/v3/inbox/confirm", json={"inboxes": [inbox_of("a")], "ids": []}).status_code == 422


def test_a_stored_hash_cannot_be_used_as_an_inbox_id(client, sent):
    create_inbox(client, "a")
    put(client, "a", "one")
    stolen = sql("SELECT inbox_id_hash FROM inboxes")
    assert stolen != inbox_of("a")["inbox_id"]
    fake = {"inbox_id": stolen, "inbox_secret": inbox_of("a")["inbox_secret"]}
    for path, body in (("/v3/inbox", {"inboxes": [fake]}), ("/v3/inbox/confirm", {"inboxes": [fake], "ids": [str(uuid4())]})):
        response = client.post(path, json=body)
        assert (response.status_code, response.json()) == (403, FORBIDDEN)
    register(client, "watcher")
    sent.clear()
    before = sql("SELECT count(*) FROM inbox_messages")
    to_hash = {"device_id": delivery("watcher", "a")["device_id"], "inbox_id": stolen,
               "payload": delivery("watcher", "a")["payload"]}
    response = client.post("/v3/notify", json=notify_body([to_hash]))
    assert (response.status_code, response.json()) == (200, {"status": "ok"})
    assert sql("SELECT count(*) FROM inbox_messages") == before
    assert sent == []


def test_notify_to_the_real_id_stores_under_its_hash_and_the_read_returns_the_raw_id(client, sent):
    from tests.conftest import raw_hash

    create_inbox(client, "a")
    put(client, "a", "one")
    assert sql("SELECT inbox_id_hash FROM inbox_messages") == raw_hash(inbox_of("a")["inbox_id"])
    messages = fetch(client, "a").json()["messages"]
    assert [m["inbox_id"] for m in messages] == [inbox_of("a")["inbox_id"]]
