"""POST /v2/inbox, /v2/inbox/confirm and /v2/forget."""

import asyncio
import hashlib
from uuid import uuid4

import httpx

from app.main import app

from tests.conftest import JOIN_KEYS, payload_for, sha256_hex, sql, v2_card
from tests.test_v2_notify import delivery, join, notify, pair


def proof(card, phone):
    c = v2_card(card, phone)
    return {"route_id": c["route_id"], "slot_secret": c["slot_secret"]}


def inbox(client, *cards, **flags):
    return client.post("/v2/inbox", json={"cards": [proof(*c) for c in cards], **flags})


def confirm(client, cards, ids):
    return client.post("/v2/inbox/confirm", json={"cards": [proof(*c) for c in cards], "ids": ids})


def forget(client, *cards):
    return client.post("/v2/forget", json={"cards": [proof(*c) for c in cards]})


def hash_of(card, phone):
    return hashlib.sha256(bytes.fromhex(v2_card(card, phone)["slot_secret"])).hexdigest()


def all_tables_except(*skip):
    tables = sql("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1").split("\n")
    return "\n".join(f"{t}: " + sql(f'SELECT t::text FROM "{t}" t ORDER BY 1') for t in tables if t not in skip)


def test_each_phone_reads_only_its_own_messages_oldest_first(client, sent):
    pair(client, "pink")
    assert notify(client, [delivery("pink", "a", payload_for("one"))]).status_code == 200
    mine = inbox(client, ("pink", "b")).json()
    assert [n["enc"] for n in mine["notifications"]] == [payload_for("one")]
    assert inbox(client, ("pink", "a")).json()["notifications"] == []


def test_inbox_orders_by_day_and_caps_at_200(client, sent):
    pair(client, "pink")
    route = v2_card("pink", "a")["route_id"]
    for i in range(3):
        sql(f"INSERT INTO slot_mailbox (route_id, n, payload, created_date) SELECT '{route}', n, '{payload_for(str(i))}', "
            f"CURRENT_DATE - {i} FROM slots WHERE slot_hash = '{hash_of('pink', 'b')}'")
    got = [n["enc"] for n in inbox(client, ("pink", "b")).json()["notifications"]]
    assert got == [payload_for("2"), payload_for("1"), payload_for("0")]
    sql(f"INSERT INTO slot_mailbox (route_id, n, payload) SELECT '{route}', n, '{payload_for('x')}' "
        f"FROM slots, generate_series(1, 250) WHERE slot_hash = '{hash_of('pink', 'b')}'")
    assert len(inbox(client, ("pink", "b")).json()["notifications"]) == 200


def test_unproven_card_fails_the_whole_inbox_request(client, sent):
    pair(client, "pink")
    bad = {"route_id": v2_card("blue", "a")["route_id"], "slot_secret": sha256_hex("x")}
    r = client.post("/v2/inbox", json={"cards": [proof("pink", "a"), bad]})
    assert (r.status_code, r.json()) == (403, {"detail": "unknown_card"})


def test_connected_flips_when_the_partner_joins(client, sent):
    join(client, v2_card("pink", "a"))
    assert inbox(client, ("pink", "a")).json()["cards"] == [
        {"route_id": v2_card("pink", "a")["route_id"], "connected": False, "partner_key_box": None}
    ]
    join(client, v2_card("pink", "b"))
    assert inbox(client, ("pink", "a")).json()["cards"][0]["connected"] is True


def test_cannot_confirm_the_partners_or_another_cards_messages(client, sent):
    pair(client, "pink")
    pair(client, "blue")
    notify(client, [delivery("pink", "a")])  # lands in pink/b
    msg_id = inbox(client, ("pink", "b")).json()["notifications"][0]["id"]
    for who in (("pink", "a"), ("blue", "b")):
        r = confirm(client, [who], [msg_id])
        assert (r.status_code, r.json()) == (200, {"status": "ok", "deleted": 0})
        assert sql("SELECT COUNT(*) FROM slot_mailbox") == "1"
    assert inbox(client, ("pink", "a")).json()["notifications"] == []
    assert inbox(client, ("blue", "b")).json()["notifications"] == []
    r = confirm(client, [("pink", "b")], [msg_id, str(uuid4())])
    assert r.json() == {"status": "ok", "deleted": 1}
    assert sql("SELECT COUNT(*) FROM slot_mailbox") == "0"
    assert sql("SELECT value FROM daily_stats WHERE metric = 'messages_collected'") == "1"


def test_confirm_with_a_wrong_secret_is_403_and_deletes_nothing(client, sent):
    pair(client, "pink")
    notify(client, [delivery("pink", "a")])
    msg_id = inbox(client, ("pink", "b")).json()["notifications"][0]["id"]
    bad = {"route_id": v2_card("pink", "b")["route_id"], "slot_secret": sha256_hex("x")}
    r = client.post("/v2/inbox/confirm", json={"cards": [bad], "ids": [msg_id]})
    assert r.status_code == 403
    assert sql("SELECT COUNT(*) FROM slot_mailbox") == "1"


def test_usage_flags_change_only_daily_stats(client, sent):
    pair(client, "pink")
    notify(client, [delivery("pink", "a")])
    before = all_tables_except("daily_stats")
    assert inbox(client, ("pink", "b"), first_open_today=True, first_open_this_month=True).status_code == 200
    inbox(client, ("pink", "b"), first_open_today=False)
    assert all_tables_except("daily_stats") == before
    assert sql("SELECT value FROM daily_stats WHERE metric = 'first_open_today'") == "1"
    assert sql("SELECT value FROM daily_stats WHERE metric = 'first_open_this_month'") == "1"


def test_forget_removes_the_slot_burns_the_card_and_keeps_the_partner(client, sent):
    pair(client, "pink")
    notify(client, [delivery("pink", "a")])  # a message for b
    notify(client, [delivery("pink", "b")])  # a message for a
    a_hash, b_hash = hash_of("pink", "a"), hash_of("pink", "b")
    route = v2_card("pink", "a")["route_id"]
    r = forget(client, ("pink", "a"))
    assert (r.status_code, r.json()) == (200, {"status": "ok"})

    assert sql(f"SELECT COUNT(*) FROM slots WHERE slot_hash = '{a_hash}'") == "0"
    assert sql(f"SELECT COUNT(*) FROM slots WHERE slot_hash = '{b_hash}'") == "1"
    assert sql(f"SELECT COUNT(*) FROM slot_mailbox m JOIN slots s USING (route_id, n) WHERE s.slot_hash = '{b_hash}'") == "1"
    assert sql("SELECT COUNT(*) FROM slot_mailbox") == "1"
    assert sql(f"SELECT COUNT(*) FROM burned_routes WHERE route_id = '{route}'") == "1"
    assert sql("SELECT value FROM daily_stats WHERE metric = 'delete_requests'") == "1"
    # Nothing but burned_routes mentions the route together with the forgotten slot.
    assert a_hash not in all_tables_except("burned_routes")

    r = client.post("/v2/slots", json={k: v2_card("pink", "new")[k] for k in JOIN_KEYS})
    assert (r.status_code, r.json()) == (409, {"detail": "code_in_use"})
    # The partner still works, and forgetting again needs a proven slot.
    assert inbox(client, ("pink", "b")).status_code == 200
    assert forget(client, ("pink", "a")).status_code == 403


def test_forget_with_one_unproven_card_changes_nothing(client, sent):
    pair(client, "pink")
    pair(client, "blue")
    before = all_tables_except()
    bad = {"route_id": v2_card("blue", "a")["route_id"], "slot_secret": sha256_hex("x")}
    r = client.post("/v2/forget", json={"cards": [proof("pink", "a"), bad]})
    assert r.status_code == 403
    assert all_tables_except() == before


def test_reseal_and_notify_in_opposite_card_order_do_not_deadlock(client, sent):
    pair(client, "pink")
    pair(client, "blue")
    a, b = v2_card("pink", "a"), v2_card("blue", "a")
    reseal = {"cards": [{k: c[k] for k in ("route_id", "slot_secret", "sealed_push")} for c in (b, a)]}
    notify_body = {"campaign_id": str(uuid4()), "deliveries": [delivery("pink", "a"), delivery("blue", "a")]}

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
            return await asyncio.gather(
                *[ac.post("/v2/slots/reseal", json=reseal) for _ in range(3)],
                ac.post("/v2/notify", json=notify_body),
            )

    results = client.portal.call(run)
    assert all(r.status_code == 200 for r in results)
