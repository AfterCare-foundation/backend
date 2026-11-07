"""The key box: POST /v2/slots, /v2/slots/reseal, /v2/inbox and /v2/keys/confirm.

Each phone seals with a key of its own and hands it to its partner in a key box.
These tests use the real derivations (own keys differ per phone).
"""

import asyncio
import hashlib
import logging
from uuid import uuid4

import httpx
import pytest

from app.main import app
from tests.conftest import JOIN_KEYS, sha256_hex, sql, v2_card
from tests.test_v2_inbox import all_tables_except
from tests.test_v2_notify import PAYLOAD, count, notify, stat
from tests.test_v2_properties import all_rows, dump, open_box


def phone(card, name, **kw):
    """A phone with an own seal key of its own (the key its partner will receive)."""
    return v2_card(card, name, seal_key=sha256_hex(f"own:{card}:{name}"), **kw)


def join(client, c, **extra):
    return client.post("/v2/slots", json={**{k: c[k] for k in JOIN_KEYS}, **extra})


def join_ok(client, *cs):
    for c in cs:
        r = join(client, c)
        assert r.status_code == 200, r.text


def proof(c):
    return {"route_id": c["route_id"], "slot_secret": c["slot_secret"]}


def inbox(client, *cs):
    return client.post("/v2/inbox", json={"cards": [proof(c) for c in cs]})


def confirm(client, *cs):
    return client.post("/v2/keys/confirm", json={"cards": [proof(c) for c in cs]})


def reseal(client, *cs, **box):
    cards = [{**{k: c[k] for k in ("route_id", "slot_secret", "sealed_push")}, **box} for c in cs]
    return client.post("/v2/slots/reseal", json={"cards": cards})


def stored_box(c):
    h = hashlib.sha256(bytes.fromhex(c["slot_secret"])).hexdigest()
    return sql(f"SELECT key_box FROM slots WHERE slot_hash = '{h}'")  # "" means NULL


def pair(client, card="pink"):
    a, b = phone(card, "a"), phone(card, "b")
    join_ok(client, a, b)
    return a, b


def gather(client, calls):
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
            return await asyncio.gather(*(ac.post(path, json=body) for path, body in calls))

    return client.portal.call(run)


# --- join -------------------------------------------------------------------


def _bad_boxes():
    good = phone("pink", "a")["key_box"]
    return {
        "missing": None,
        "379": good[:379],
        "381": good + "A",
        "not_base64": "!" * 380,
        "null": None,
    }


@pytest.mark.parametrize("kind", ["missing", "379", "381", "not_base64", "null"])
def test_join_refuses_a_bad_key_box_and_stores_nothing(client, kind):
    c = phone("pink", "a")
    body = {k: c[k] for k in JOIN_KEYS}
    value = _bad_boxes()[kind]
    if kind == "missing":
        del body["key_box"]
    else:
        body["key_box"] = value
    r = client.post("/v2/slots", json=body)
    assert r.status_code == 422
    if value:
        assert value not in r.text
    assert count("slots") == 0 and count("burned_routes") == 0


def test_a_rescan_without_a_key_box_is_refused_and_keeps_the_stored_one(client):
    a, _ = pair(client)
    before = stored_box(a)
    body = {k: a[k] for k in ("route_id", "slot_secret", "sealed_push")}
    assert client.post("/v2/slots", json=body).status_code == 422
    assert stored_box(a) == before


# --- inbox ------------------------------------------------------------------


def test_a_box_goes_to_the_partner_only(client):
    a, b = phone("pink", "a"), phone("pink", "b")
    join_ok(client, a)
    r = inbox(client, a)
    assert r.json()["cards"] == [{"route_id": a["route_id"], "connected": False, "partner_key_box": None}]
    join_ok(client, b)
    ra, rb = inbox(client, a), inbox(client, b)
    assert ra.json()["cards"][0]["partner_key_box"] == b["key_box"]
    assert rb.json()["cards"][0]["partner_key_box"] == a["key_box"]
    assert a["key_box"] not in ra.text and b["key_box"] not in rb.text


def test_the_partners_key_opens_with_the_card_key(client):
    a, b = pair(client)
    box = inbox(client, b).json()["cards"][0]["partner_key_box"]
    assert open_box(box, a["box_key"]) == a["seal_key"]


def test_unproven_callers_get_nothing(client):
    a, _ = pair(client)
    wrong = {**proof(a), "slot_secret": sha256_hex("wrong")}
    unknown = {"route_id": sha256_hex("nowhere"), "slot_secret": a["slot_secret"]}
    for bad in (wrong, unknown):
        r = client.post("/v2/inbox", json={"cards": [bad]})
        assert (r.status_code, r.json()) == (403, {"detail": "unknown_card"})
    c, _ = pair(client, "blue")
    r = client.post("/v2/inbox", json={"cards": [proof(c), wrong]})
    assert r.status_code == 403 and "cards" not in r.json()


# --- confirm ----------------------------------------------------------------


def test_confirm_clears_the_partners_box_only(client):
    a, b = pair(client)
    r = confirm(client, b)
    assert (r.status_code, r.json()) == (200, {"status": "ok"})
    assert stored_box(a) == "" and stored_box(b) == b["key_box"]
    assert inbox(client, b).json()["cards"][0]["partner_key_box"] is None
    assert inbox(client, a).json()["cards"][0]["partner_key_box"] == b["key_box"]
    assert confirm(client, a).status_code == 200
    assert stored_box(b) == ""


def test_confirm_refuses_someone_elses_route_or_a_wrong_secret(client):
    a, b = pair(client)
    other = phone("blue", "a")
    join_ok(client, other)
    before = all_rows()
    wrong = {**proof(a), "slot_secret": sha256_hex("wrong")}
    foreign = {"route_id": a["route_id"], "slot_secret": other["slot_secret"]}
    for bad in (wrong, foreign):
        r = client.post("/v2/keys/confirm", json={"cards": [bad]})
        assert (r.status_code, r.json()) == (403, {"detail": "unknown_card"})
    assert stored_box(a) == a["key_box"] and stored_box(b) == b["key_box"]
    assert all_rows() == before


def test_one_bad_card_in_a_confirm_list_changes_nothing(client):
    a, b = pair(client, "pink")
    c, d = pair(client, "blue")
    before = all_rows()
    bad = {**proof(c), "slot_secret": sha256_hex("wrong")}
    r = client.post("/v2/keys/confirm", json={"cards": [proof(b), bad]})
    assert (r.status_code, r.json()) == (403, {"detail": "unknown_card"})
    assert all_rows() == before


def test_confirm_is_idempotent_and_creates_no_rows(client):
    a, b = phone("pink", "a"), phone("pink", "b")
    join_ok(client, a)
    before = all_rows()
    for _ in range(2):  # no partner yet: nothing waits, still 200
        assert confirm(client, a).json() == {"status": "ok"}
    assert all_rows() == before
    join_ok(client, b)
    before = all_rows()
    for _ in range(2):  # before any inbox fetch, then again
        r = confirm(client, b)
        assert (r.status_code, r.json()) == (200, {"status": "ok"})
    assert stored_box(a) == "" and stored_box(b) == b["key_box"]
    after = all_rows()
    assert {t: len(v) for t, v in after.items()} == {t: len(v) for t, v in before.items()}
    assert count("slots") == 2


def test_confirm_validation(client):
    a, _ = pair(client)
    for body in ({"cards": []}, {"cards": [proof(a), proof(a)]}, {"cards": [proof(a)], "ids": []}):
        assert client.post("/v2/keys/confirm", json=body).status_code == 422
    too_many = [{"route_id": sha256_hex(f"r{i}"), "slot_secret": sha256_hex(f"s{i}")} for i in range(101)]
    assert client.post("/v2/keys/confirm", json={"cards": too_many}).status_code == 422


# --- replace rules ----------------------------------------------------------


def test_a_rescan_replaces_the_box(client):
    a, _ = pair(client)
    fresh = phone("pink", "a")  # same secret, new random nonce, so a different box
    assert fresh["key_box"] != a["key_box"]
    assert join(client, fresh).status_code == 200
    assert stored_box(a) == fresh["key_box"]
    assert count("slots") == 2


def test_reseal_replaces_the_box_only_when_it_carries_one(client):
    a, b = pair(client)
    original = stored_box(a)
    assert reseal(client, a).status_code == 200
    assert stored_box(a) == original
    assert reseal(client, a, key_box=None).status_code == 200
    assert stored_box(a) == original
    fresh = phone("pink", "a")["key_box"]
    assert reseal(client, a, key_box=fresh).status_code == 200
    assert stored_box(a) == fresh
    assert stored_box(b) == b["key_box"]


def test_reseal_refuses_a_bad_box_and_changes_nothing(client):
    a, _ = pair(client)
    before = all_rows()
    bad = a["key_box"][:379]
    r = reseal(client, a, key_box=bad)
    assert r.status_code == 422 and bad not in r.text
    assert all_rows() == before


def test_a_reshared_box_comes_back_after_the_partner_confirmed(client):
    a, b = pair(client)
    assert confirm(client, b).status_code == 200
    assert inbox(client, b).json()["cards"][0]["partner_key_box"] is None
    again = phone("pink", "a")["key_box"]
    assert reseal(client, a, key_box=again).status_code == 200
    assert inbox(client, b).json()["cards"][0]["partner_key_box"] == again
    assert open_box(again, a["box_key"]) == a["seal_key"]  # same own key as before: nothing to relearn


def test_a_hundred_cards_with_boxes_fit_in_one_reseal(client):
    # About 95 KB of the 128 KB body cap: a later cap cut or new field shows up here.
    cards = []
    values = []
    for i in range(100):
        c = phone(f"bulk{i}", "a")
        h = hashlib.sha256(bytes.fromhex(c["slot_secret"])).hexdigest()
        values.append(f"('{c['route_id']}', 1, '{h}', '{c['sealed_push']}')")
        cards.append({k: c[k] for k in ("route_id", "slot_secret", "sealed_push", "key_box")})
    sql("INSERT INTO slots (route_id, n, slot_hash, sealed_push) VALUES " + ",".join(values))
    r = client.post("/v2/slots/reseal", json={"cards": cards})
    assert r.status_code == 200, r.text[:200]
    assert sql("SELECT COUNT(*) FROM slots WHERE key_box IS NOT NULL") == "100"


# --- notify with own keys ---------------------------------------------------


def _delivery(sender, key):
    return {"route_id": sender["route_id"], "slot_secret": sender["slot_secret"], "seal_key": key, "payload": PAYLOAD}


def test_notify_with_the_partners_own_key_wakes_them(client, sent):
    a, b = pair(client)
    assert a["seal_key"] != b["seal_key"]
    box = inbox(client, b).json()["cards"][0]["partner_key_box"]
    key_of_a = open_box(box, b["box_key"])
    r = notify(client, [_delivery(b, key_of_a)])
    assert r.json() == {"status": "ok", "sent": 1, "waiting": 0}
    assert [c["push_token"] for c in sent] == [sha256_hex("push-token:a")]
    assert stat("pushes_ok") == "1"


def test_notify_with_the_senders_own_key_does_not_open_the_seal(client, sent):
    a, b = pair(client)
    r = notify(client, [_delivery(b, b["seal_key"])])
    assert r.json() == {"status": "ok", "sent": 1, "waiting": 0}
    assert sent == []
    assert stat("pushes_failed") == "1"
    assert count("slot_mailbox") == 1  # the message still waits in the mailbox


def test_notify_still_works_after_pickup(client, sent):
    a, b = pair(client)
    key_of_a = open_box(inbox(client, b).json()["cards"][0]["partner_key_box"], b["box_key"])
    assert confirm(client, b).status_code == 200
    assert stored_box(a) == ""
    assert notify(client, [_delivery(b, key_of_a)]).json()["sent"] == 1
    assert len(sent) == 1


# --- deadlocks --------------------------------------------------------------


def test_confirm_and_reseal_on_one_card_do_not_deadlock(client, sent):
    a, b = pair(client)
    calls = []
    for _ in range(4):
        calls.append(("/v2/keys/confirm", {"cards": [proof(b)]}))
        calls.append(("/v2/slots/reseal", {"cards": [{k: a[k] for k in ("route_id", "slot_secret", "sealed_push")}]}))
        calls.append(("/v2/keys/confirm", {"cards": [proof(a)]}))
    assert all(r.status_code == 200 for r in gather(client, calls))


def test_both_phones_confirming_at_once_do_not_deadlock(client):
    a, b = pair(client)
    calls = [("/v2/keys/confirm", {"cards": [proof(c)]}) for c in (a, b) * 5]
    assert all(r.status_code == 200 for r in gather(client, calls))
    assert stored_box(a) == "" and stored_box(b) == ""


def test_confirm_reseal_and_notify_in_opposite_card_order_do_not_deadlock(client, sent):
    pa, pb = pair(client, "pink")
    ba, bb = pair(client, "blue")
    confirm_fwd = {"cards": [proof(pa), proof(ba)]}
    confirm_rev = {"cards": [proof(bb), proof(pb)]}
    reseal_rev = {"cards": [{k: c[k] for k in ("route_id", "slot_secret", "sealed_push")} for c in (ba, pa)]}
    deliveries = [_delivery(pa, pb["seal_key"]), _delivery(ba, bb["seal_key"])]
    calls = [("/v2/keys/confirm", confirm_fwd), ("/v2/keys/confirm", confirm_rev),
             ("/v2/slots/reseal", reseal_rev), ("/v2/keys/confirm", confirm_fwd),
             ("/v2/notify", {"campaign_id": str(uuid4()), "deliveries": deliveries}),
             ("/v2/keys/confirm", confirm_rev)]
    assert all(r.status_code == 200 for r in gather(client, calls))


# --- forget and logs --------------------------------------------------------


def forget(client, *cs):
    return client.post("/v2/forget", json={"cards": [proof(c) for c in cs]})


def slot_count(c):
    return sql(f"SELECT COUNT(*) FROM slots WHERE route_id = '{c['route_id']}'")


def sealed_of(c):
    h = hashlib.sha256(bytes.fromhex(c["slot_secret"])).hexdigest()
    return sql(f"SELECT sealed_push FROM slots WHERE slot_hash = '{h}'")


def test_forgetting_a_slot_takes_both_boxes_with_it(client):
    a, b = pair(client)
    assert a["key_box"] in dump() and stored_box(b) == b["key_box"]
    sealed_b = sealed_of(b)
    r = forget(client, a)
    assert (r.status_code, r.json()) == (200, {"status": "ok"})
    assert a["key_box"] not in dump() and b["key_box"] not in dump()
    assert stored_box(b) == ""
    assert slot_count(a) == "1" and sealed_of(b) == sealed_b  # B's slot and sealed push remain
    assert sql(f"SELECT COUNT(*) FROM burned_routes WHERE route_id = '{a['route_id']}'") == "1"
    assert sql(f"SELECT COUNT(*) FROM slots WHERE slot_hash = '{hashlib.sha256(bytes.fromhex(a['slot_secret'])).hexdigest()}'") == "0"
    assert inbox(client, b).json()["cards"] == [
        {"route_id": b["route_id"], "connected": False, "partner_key_box": None}
    ]


def test_forgetting_after_both_confirmed_is_still_ok(client):
    a, b = pair(client)
    assert confirm(client, a).status_code == 200 and confirm(client, b).status_code == 200
    r = forget(client, a)
    assert (r.status_code, r.json()) == (200, {"status": "ok"})
    assert stored_box(b) == ""


def test_one_bad_card_in_a_forget_list_changes_nothing(client):
    a, b = pair(client, "pink")
    c, d = pair(client, "blue")
    before = all_tables_except()
    bad = {**proof(c), "slot_secret": sha256_hex("wrong")}
    r = client.post("/v2/forget", json={"cards": [proof(a), bad]})
    assert (r.status_code, r.json()) == (403, {"detail": "unknown_card"})
    assert all_tables_except() == before
    assert stored_box(b) == b["key_box"] and stored_box(d) == d["key_box"]


def test_a_burned_card_keeps_no_box_after_a_reseal_or_rescan(client):
    a, b = pair(client)
    assert forget(client, a).status_code == 200
    assert reseal(client, b, key_box=b["key_box"]).status_code == 200
    assert stored_box(b) == ""
    assert join(client, b).status_code == 200
    assert stored_box(b) == ""
    assert b["key_box"] not in dump()


def _no_500(responses):
    assert [r.status_code for r in responses] == [200] * len(responses)


def test_forget_and_notify_do_not_deadlock(client, sent):
    a, b = pair(client)
    assert stored_box(b) == b["key_box"]
    notifies = [("/v2/notify", {"campaign_id": str(uuid4()), "deliveries": [_delivery(b, a["seal_key"])]})
                for _ in range(2)]
    _no_500(gather(client, [("/v2/forget", {"cards": [proof(a)]}), *notifies]))
    assert stored_box(b) == "" and slot_count(b) == "1"


def test_forget_and_confirm_do_not_deadlock(client):
    a, b = pair(client)
    assert stored_box(b) == b["key_box"]
    calls = [("/v2/forget", {"cards": [proof(a)]})] + [("/v2/keys/confirm", {"cards": [proof(b)]})] * 3
    _no_500(gather(client, calls))
    assert stored_box(b) == ""


def test_both_phones_forgetting_at_once_do_not_deadlock(client):
    a, b = pair(client)
    assert stored_box(a) == a["key_box"] and stored_box(b) == b["key_box"]
    _no_500(gather(client, [("/v2/forget", {"cards": [proof(a)]}), ("/v2/forget", {"cards": [proof(b)]})]))
    assert slot_count(a) == "0"
    assert sql(f"SELECT COUNT(*) FROM burned_routes WHERE route_id = '{a['route_id']}'") == "1"


def test_forget_and_reseal_with_a_box_leave_no_box(client):
    a, b = pair(client)
    assert confirm(client, a).status_code == 200 and stored_box(b) == ""
    calls = [("/v2/forget", {"cards": [proof(a)]})]
    calls += [("/v2/slots/reseal", {"cards": [{**{k: b[k] for k in ("route_id", "slot_secret", "sealed_push")},
                                                 "key_box": b["key_box"]}]})] * 3
    _no_500(gather(client, calls))
    assert stored_box(b) == "" and slot_count(b) == "1"


def test_forget_notify_confirm_and_reseal_over_two_cards_in_opposite_order_do_not_deadlock(client, sent):
    pa, pb = pair(client, "pink")
    ba, bb = pair(client, "blue")
    plain = ("route_id", "slot_secret", "sealed_push")
    assert all(stored_box(c) == c["key_box"] for c in (pa, pb, ba, bb))
    deliveries = [_delivery(pb, pa["seal_key"]), _delivery(bb, ba["seal_key"])]
    calls = [
        ("/v2/forget", {"cards": [proof(ba), proof(pa)]}),
        ("/v2/notify", {"campaign_id": str(uuid4()), "deliveries": deliveries}),
        ("/v2/keys/confirm", {"cards": [proof(bb), proof(pb)]}),
        ("/v2/slots/reseal", {"cards": [{k: c[k] for k in plain} | {"key_box": c["key_box"]} for c in (pb, bb)]}),
        ("/v2/keys/confirm", {"cards": [proof(pb), proof(bb)]}),
    ]
    _no_500(gather(client, calls))
    assert stored_box(pb) == "" and stored_box(bb) == ""


def test_logs_hold_no_box_key_or_secret(client, caplog):
    caplog.set_level(logging.DEBUG)
    a, b = phone("pink", "a"), phone("pink", "b")
    join_ok(client, a, b)
    inbox(client, a, b)
    confirm(client, a, b)
    bad = {**proof(a), "slot_secret": sha256_hex("wrong")}
    assert client.post("/v2/keys/confirm", json={"cards": [bad]}).status_code == 403
    reseal(client, a, key_box=a["key_box"])
    forbidden = [
        a["key_box"], b["key_box"], a["seal_key"], b["seal_key"], a["box_key"],
        a["slot_secret"], b["slot_secret"], a["route_id"], a["sealed_push"],
    ]
    # These paths log nothing at all, which is the strongest form of the rule.
    text = "\n".join(r.getMessage() for r in caplog.records)
    for s in forbidden:
        assert s not in text
