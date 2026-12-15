"""The card swap: join, exchange, pickup, confirm, burned cards."""

import hashlib

from tests.conftest import (
    card, card_call, create_inbox, device, inbox_of, make_box, open_box, pair, post_concurrently,
    pickup_secret, register, scan, sha256_hex, sql,
)

REFUSED = {"detail": "code_in_use"}


def rows(table):
    return sql(f"SELECT count(*) FROM {table}")


def test_a_full_swap_gives_each_phone_the_others_contact(client):
    p = pair(client, "swap", confirm=False)
    assert open_box(p["card"], p["boxes"]["alice"]) == {
        "device_id": device("alice")["device_id"], "inbox_id": inbox_of("alice:swap")["inbox_id"],
    }
    assert card_call(client, "pickup", p["card"], "bob").json() == {"box": p["boxes"]["alice"]}
    assert rows("burned_cards") == "1"


def test_a_third_scan_is_refused_the_same_way_before_and_after_both_confirm(client):
    c = card("third")
    p = pair(client, "third", confirm=False)
    full = scan(client, c, "carol")
    assert (full.status_code, full.json()) == (409, REFUSED)
    card_call(client, "confirm", c, "alice")
    card_call(client, "confirm", c, "bob")
    assert rows("waiting_cards") == "0"
    burned = scan(client, c, "carol")
    assert (burned.status_code, burned.json()) == (409, REFUSED)
    assert burned.content == full.content
    assert p  # silence unused


def test_a_burned_card_refuses_everyone_but_stores_nothing(client):
    pair(client, "burn")
    before = (rows("waiting_cards"), rows("burned_cards"))
    for who in ("alice", "bob", "dave"):
        response = scan(client, card("burn"), who)
        assert (response.status_code, response.json()) == (409, REFUSED)
    assert (rows("waiting_cards"), rows("burned_cards")) == before


def test_a_wrong_pickup_secret_gets_no_box_from_pickup_or_confirm(client):
    p = pair(client, "wrong", confirm=False)
    c = p["card"]
    bad = sha256_hex("not-the-secret")
    for path in ("pickup", "confirm"):
        response = card_call(client, path, c, "alice", secret=bad)
        assert (response.status_code, response.json()) == (403, {"detail": "unknown_card"})
    unknown = card_call(client, "pickup", card("nobody"), "alice")
    assert (unknown.status_code, unknown.json()) == (403, {"detail": "unknown_card"})
    # nothing changed: both boxes still wait for their receivers
    assert sql("SELECT (box_1 IS NOT NULL AND box_2 IS NOT NULL) FROM waiting_cards") == "t"


def test_a_second_confirm_is_harmless_and_the_row_goes_after_both(client):
    p = pair(client, "twice", confirm=False)
    c = p["card"]
    assert card_call(client, "confirm", c, "alice").json() == {"status": "ok"}
    assert card_call(client, "confirm", c, "alice").json() == {"status": "ok"}
    assert rows("waiting_cards") == "1"  # bob has not confirmed yet
    assert sql("SELECT box_2 IS NULL FROM waiting_cards") == "t"
    assert card_call(client, "confirm", c, "bob").status_code == 200
    assert rows("waiting_cards") == "0"
    # the swap is done: the same answer as for an unknown card
    assert card_call(client, "confirm", c, "bob").status_code == 403
    assert card_call(client, "pickup", c, "alice").status_code == 403


def test_the_first_scanner_confirming_early_keeps_its_own_box_for_the_partner(client):
    register(client, "alice")
    c = card("early")
    assert scan(client, c, "alice").json() == {"status": "waiting"}
    assert card_call(client, "confirm", c, "alice").status_code == 200
    assert card_call(client, "pickup", c, "alice").json() == {"box": None}
    second = scan(client, c, "bob")
    assert second.json()["status"] == "paired" and second.json()["box"] is not None


def test_a_rescan_replaces_the_box_only_until_the_partner_joins(client):
    c = card("rescan")
    first = make_box(c, device("alice")["device_id"], inbox_of("a1")["inbox_id"])
    second = make_box(c, device("alice")["device_id"], inbox_of("a2")["inbox_id"])
    assert scan(client, c, "alice", first).json() == {"status": "waiting"}
    assert scan(client, c, "alice", second).json() == {"status": "waiting"}
    assert sql("SELECT box_1 FROM waiting_cards") == second
    assert scan(client, c, "bob").json() == {"status": "paired", "box": second}
    # after the exchange a re-scan never replaces a stored box
    assert scan(client, c, "alice", first).json()["status"] == "paired"
    assert sql("SELECT box_1 FROM waiting_cards") == second


def test_an_exchange_burns_the_card_by_hash_only(client):
    pair(client, "hash")
    c = card("hash")
    assert sql("SELECT route_id_hash FROM burned_cards") == hashlib.sha256(c["route_bytes"]).hexdigest()
    assert c["route_id"] not in sql("SELECT string_agg(t::text, ' ') FROM burned_cards t")


def test_parallel_second_scans_pair_exactly_one(client):
    c = card("race")
    assert scan(client, c, "alice").json() == {"status": "waiting"}
    bodies = [
        {"route_id": c["route_id"], "pickup_secret": pickup_secret(c, who),
         "box": make_box(c, device(who)["device_id"], inbox_of(who)["inbox_id"])}
        for who in ("bob", "carol", "dave", "erin")
    ]
    responses = post_concurrently(client, "/v3/cards", bodies)
    assert sorted(r.status_code for r in responses) == [200, 409, 409, 409]
    assert rows("burned_cards") == "1"


def test_parallel_confirms_still_leave_no_row(client):
    for i in range(5):
        p = pair(client, f"par{i}", confirm=False)
        c = p["card"]
        bodies = [{"route_id": c["route_id"], "pickup_secret": pickup_secret(c, w)} for w in ("alice", "bob")] * 2
        responses = post_concurrently(client, "/v3/cards/confirm", bodies)
        assert all(r.status_code in (200, 403) for r in responses)
        assert sql(f"SELECT count(*) FROM waiting_cards WHERE route_id = '{c['route_id']}'") == "0"


def test_malformed_bodies_are_refused(client):
    c = card("bad")
    good = {"route_id": c["route_id"], "pickup_secret": pickup_secret(c, "a"), "box": make_box(c, "00" * 32, "11" * 32)}
    for change in (
        {"box": good["box"][:-4]}, {"route_id": c["route_id"].upper()}, {"extra": 1}, {"pickup_secret": "zz" * 32},
    ):
        assert client.post("/v3/cards", json={**good, **change}).status_code == 422
    assert client.post("/v3/cards", content=b"{not json", headers={"content-type": "application/json"}).status_code == 422
    assert rows("waiting_cards") == "0"


def test_the_new_card_breaker_answers_503_and_stores_nothing(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "breaker_new_slots_per_hour", 0)
    c = card("busy")
    response = scan(client, c, "alice")
    assert (response.status_code, response.json()) == (503, {"detail": "busy"})
    assert rows("waiting_cards") == "0"
