"""Full erasure: withdrawing a waiting card's box, and deleting inboxes in batches."""

from tests.conftest import (
    card, card_call, create_inbox, device, fetch, inbox_of, make_box, notify_body, delivery, pair, pickup_secret,
    raw_hash, register, scan, sha256_hex, sql,
)

NO_CARD = {"detail": "unknown_card"}
REFUSED = {"detail": "code_in_use"}


def withdraw(client, c, who, secret=None):
    return card_call(client, "withdraw", c, who, secret=secret)


def card_rows() -> str:
    return sql("SELECT string_agg(t::text, ' ') FROM cards_waiting t")


def count(table: str) -> str:
    return sql(f"SELECT count(*) FROM {table}")


# --- POST /v3/cards/withdraw ------------------------------------------------------


def test_withdrawing_before_the_partner_scans_deletes_the_row_and_does_not_burn_the_card(client):
    c = card("lonely")
    register(client, "alice")
    create_inbox(client, "alice:lonely")
    assert scan(client, c, "alice").json() == {"status": "waiting"}
    assert count("cards_waiting") == "1"

    response = withdraw(client, c, "alice")
    assert (response.status_code, response.json()) == (200, {"status": "ok"})
    assert (count("cards_waiting"), count("cards_burned")) == ("0", "0")
    assert raw_hash(pickup_secret(c, "alice")) not in (card_rows() or "")

    # the card can be used again, by the same phone or by two new ones
    assert scan(client, c, "alice").json() == {"status": "waiting"}
    register(client, "bob")
    create_inbox(client, "bob:lonely")
    assert scan(client, c, "bob").json()["status"] == "paired"


def test_withdrawing_the_first_box_after_the_partner_joined_leaves_only_the_partners_box(client):
    p = pair(client, "joined", confirm=False)
    c = p["card"]
    alice_hash = raw_hash(pickup_secret(c, "alice"))
    bob_hash = raw_hash(pickup_secret(c, "bob"))

    assert withdraw(client, c, "alice").json() == {"status": "ok"}

    # nothing of alice remains: not her box, not her pickup hash
    assert alice_hash not in card_rows() and p["boxes"]["alice"] not in card_rows()
    assert sql("SELECT pickup_hash_1 FROM cards_waiting") == bob_hash
    assert sql("SELECT box_1 FROM cards_waiting") == p["boxes"]["bob"]
    assert sql("SELECT (box_2 IS NULL AND pickup_hash_2 IS NULL) FROM cards_waiting") == "t"
    # the card stays burned: the second scan burned it, and a withdrawal never reopens it
    assert count("cards_burned") == "1"
    refused = scan(client, c, "carol")
    assert (refused.status_code, refused.json()) == (409, REFUSED)
    # alice is a stranger to the card now; bob still holds his side and finds no box to pick up
    gone = card_call(client, "pickup", c, "alice")
    assert (gone.status_code, gone.json()) == (403, NO_CARD)
    assert card_call(client, "pickup", c, "bob").json() == {"box": None}


def test_withdrawing_the_second_box_leaves_only_the_first(client):
    p = pair(client, "second", confirm=False)
    c = p["card"]
    assert withdraw(client, c, "bob").json() == {"status": "ok"}
    assert raw_hash(pickup_secret(c, "bob")) not in card_rows() and p["boxes"]["bob"] not in card_rows()
    assert sql("SELECT pickup_hash_1 FROM cards_waiting") == raw_hash(pickup_secret(c, "alice"))
    assert sql("SELECT box_1 FROM cards_waiting") == p["boxes"]["alice"]
    assert sql("SELECT (box_2 IS NULL AND pickup_hash_2 IS NULL) FROM cards_waiting") == "t"
    assert count("cards_burned") == "1"


def test_a_row_left_with_no_box_is_deleted(client):
    p = pair(client, "empty", confirm=False)
    c = p["card"]
    # bob picked up alice's box and confirmed, so box_1 is gone; only bob's own box is left
    assert card_call(client, "confirm", c, "bob").status_code == 200
    assert count("cards_waiting") == "1"
    # alice withdraws: bob's box is moved to slot 1; bob withdraws too: nothing left
    assert withdraw(client, c, "alice").status_code == 200
    assert count("cards_waiting") == "1"
    assert withdraw(client, c, "bob").status_code == 200
    assert (count("cards_waiting"), count("cards_burned")) == ("0", "1")


def test_a_phone_whose_partner_already_confirmed_can_still_withdraw(client):
    p = pair(client, "partner-done", confirm=False)
    c = p["card"]
    assert card_call(client, "confirm", c, "alice").status_code == 200  # alice has bob's box; box_2 gone
    assert withdraw(client, c, "bob").status_code == 200  # alice already collected bob's box
    assert sql("SELECT box_1 FROM cards_waiting") == p["boxes"]["alice"]  # alice's own box is not bob's to withdraw
    assert raw_hash(pickup_secret(c, "bob")) not in (card_rows() or "")


def test_an_unknown_card_and_a_wrong_secret_get_the_same_403_and_change_nothing(client):
    p = pair(client, "oracle", confirm=False)
    c = p["card"]
    before = card_rows()
    wrong = withdraw(client, c, "alice", secret=sha256_hex("not-the-secret"))
    unknown = withdraw(client, card("nobody"), "alice")
    assert (wrong.status_code, wrong.json()) == (403, NO_CARD)
    assert (unknown.status_code, unknown.content) == (wrong.status_code, wrong.content)
    assert card_rows() == before and count("cards_burned") == "1"


def test_a_second_withdrawal_gets_403_and_changes_nothing(client):
    c = card("twice")
    register(client, "alice")
    create_inbox(client, "alice:twice")
    scan(client, c, "alice")
    assert withdraw(client, c, "alice").status_code == 200
    again = withdraw(client, c, "alice")
    assert (again.status_code, again.json()) == (403, NO_CARD)


def test_a_withdrawal_needs_the_exact_body(client):
    c = card("shape")
    extra = client.post("/v3/cards/withdraw", json={"route_id": c["route_id"], "pickup_secret": pickup_secret(c, "a"), "x": 1})
    short = client.post("/v3/cards/withdraw", json={"route_id": "abc", "pickup_secret": pickup_secret(c, "a")})
    assert extra.status_code == 422 and short.status_code == 422
    assert "abc" not in short.text


# --- DELETE /v3/inboxes -----------------------------------------------------------


def delete_inboxes(client, inboxes):
    return client.request("DELETE", "/v3/inboxes", json={"inboxes": inboxes})


def test_inboxes_are_deleted_in_batches_before_the_device_goes(client, sent):
    register(client, "alice")
    register(client, "bob")
    names = [f"a{n}" for n in range(130)]
    for name in names:
        create_inbox(client, name)
    create_inbox(client, "b1")
    client.post("/v3/notify", json=notify_body([delivery("alice", "a0")]))
    client.post("/v3/notify", json=notify_body([delivery("bob", "b1")]))
    assert (count("inboxes"), count("inbox_messages")) == ("131", "2")

    # 130 inboxes cannot go with DELETE /v3/devices (at most 100): two batches
    first = delete_inboxes(client, [inbox_of(n) for n in names[:100]])
    assert (first.status_code, first.json()) == (200, {"status": "ok", "deleted": 100})
    second = delete_inboxes(client, [inbox_of(n) for n in names[100:]])
    assert second.json() == {"status": "ok", "deleted": 30}
    assert (count("inboxes"), count("inbox_messages")) == ("1", "1")  # messages went with their inbox

    mine = {"device_id": device("alice")["device_id"], "device_credential": device("alice")["device_credential"]}
    assert client.request("DELETE", "/v3/devices", json={**mine, "inboxes": []}).status_code == 200
    assert count("devices") == "1"
    assert sql("SELECT inbox_id_hash FROM inboxes") == raw_hash(inbox_of("b1")["inbox_id"])
    assert fetch(client, "b1").status_code == 200


def test_a_repeated_batch_is_harmless_and_deletes_nothing_more(client):
    create_inbox(client, "r1")
    create_inbox(client, "r2")
    assert delete_inboxes(client, [inbox_of("r1")]).json()["deleted"] == 1
    again = delete_inboxes(client, [inbox_of("r1")])
    assert (again.status_code, again.json()) == (200, {"status": "ok", "deleted": 0})
    assert count("inboxes") == "1"


def test_a_wrong_secret_or_unknown_id_deletes_nothing_and_looks_the_same(client):
    create_inbox(client, "mine")
    wrong = delete_inboxes(client, [{**inbox_of("mine"), "inbox_secret": sha256_hex("guess")}])
    unknown = delete_inboxes(client, [inbox_of("nobody")])
    assert (wrong.status_code, wrong.json()) == (200, {"status": "ok", "deleted": 0})
    assert unknown.content == wrong.content
    assert count("inboxes") == "1"


def test_a_mixed_batch_deletes_only_the_proven_inboxes(client):
    create_inbox(client, "m1")
    create_inbox(client, "m2")
    response = delete_inboxes(client, [inbox_of("m1"), {**inbox_of("m2"), "inbox_secret": sha256_hex("guess")}])
    assert response.json()["deleted"] == 1
    assert sql("SELECT inbox_id_hash FROM inboxes") == raw_hash(inbox_of("m2")["inbox_id"])


def test_inbox_deletion_needs_no_device_and_touches_no_device(client):
    register(client, "alice")
    create_inbox(client, "solo")
    assert delete_inboxes(client, [inbox_of("solo")]).status_code == 200
    assert count("devices") == "1"


def test_inbox_deletion_validates_the_list(client):
    many = [inbox_of(f"v{n}") for n in range(101)]
    one = inbox_of("v0")
    assert delete_inboxes(client, many).status_code == 422
    assert delete_inboxes(client, []).status_code == 422
    assert delete_inboxes(client, [one, one]).status_code == 422
    assert client.request("DELETE", "/v3/inboxes", json={"inboxes": [one], "device_id": sha256_hex("d")}).status_code == 422


def test_a_withdrawal_racing_the_partners_scan_ends_in_one_consistent_state(client):
    """Alice withdraws while bob scans. The two take the same lock, so one runs first."""
    import asyncio

    import httpx

    from app.main import app

    async def race(c, boxes):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
            return await asyncio.gather(
                ac.post("/v3/cards/withdraw", json={"route_id": c["route_id"], "pickup_secret": pickup_secret(c, "alice")}),
                ac.post("/v3/cards", json={"route_id": c["route_id"], "pickup_secret": pickup_secret(c, "bob"), "box": boxes["bob"]}),
            )

    outcomes = set()
    for n in range(12):
        c = card(f"race{n}")
        boxes = {w: make_box(c, device(w)["device_id"], inbox_of(w)["inbox_id"]) for w in ("alice", "bob")}
        assert scan(client, c, "alice", boxes["alice"]).json() == {"status": "waiting"}
        withdrawn, scanned = client.portal.call(race, c, boxes)
        assert withdrawn.status_code == 200 and scanned.status_code == 200
        rows = sql(f"SELECT count(*) FROM cards_waiting WHERE route_id = '{c['route_id']}'")
        burned = sql(f"SELECT count(*) FROM cards_burned WHERE route_id_hash = '{raw_hash(c['route_id'])}'")
        alice_left = sql(
            f"SELECT count(*) FROM cards_waiting WHERE route_id = '{c['route_id']}' "
            f"AND (pickup_hash_1 = '{raw_hash(pickup_secret(c, 'alice'))}' OR pickup_hash_2 = '{raw_hash(pickup_secret(c, 'alice'))}')"
        )
        assert alice_left == "0"  # nothing of the withdrawing phone is ever left
        if scanned.json()["status"] == "waiting":
            # the withdrawal ran first: bob is alone on a card that is not burned
            assert (rows, burned) == ("1", "0")
            outcomes.add("withdrawn-first")
        else:
            # the scan ran first: the card is burned and only bob's box is left
            assert (rows, burned) == ("1", "1")
            assert scanned.json()["box"] == boxes["alice"]
            outcomes.add("scanned-first")
    assert outcomes  # either order is allowed; neither leaves a mixed state
