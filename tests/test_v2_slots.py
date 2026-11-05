"""POST /v2/slots and /v2/slots/reseal."""

from tests.conftest import post_concurrently, sha256_hex, sql, v2_card


def join(client, c, **extra):
    body = {k: c[k] for k in ("route_id", "slot_secret", "sealed_push")}
    return client.post("/v2/slots", json={**body, **extra})


def slots_dump():
    return sql("SELECT s::text FROM slots s ORDER BY route_id, n")


def test_two_phones_join_and_a_third_gets_the_same_409_as_a_burned_card(client):
    assert join(client, v2_card("pink", "a")).json() == {"status": "ok"}
    assert join(client, v2_card("pink", "b")).json() == {"status": "ok"}
    third = join(client, v2_card("pink", "c"))

    burned = v2_card("green", "a")
    sql(f"INSERT INTO burned_routes (route_id) VALUES ('{burned['route_id']}')")
    burned_resp = join(client, burned)

    assert third.status_code == burned_resp.status_code == 409
    assert third.json() == burned_resp.json() == {"detail": "code_in_use"}
    assert sql("SELECT string_agg(n::text, ',' ORDER BY n) FROM slots") == "1,2"
    assert sql("SELECT value FROM daily_stats WHERE metric = 'slots_joined'") == "2"
    assert sql("SELECT value FROM daily_stats WHERE metric = 'pairings_completed'") == "1"


def test_same_slot_hash_on_another_route_is_code_in_use(client):
    a = v2_card("pink", "a")
    assert join(client, a).status_code == 200
    other = {**v2_card("blue", "a"), "slot_secret": a["slot_secret"]}
    r = join(client, other)
    assert (r.status_code, r.json()) == (409, {"detail": "code_in_use"})


def test_concurrent_first_scans_both_succeed_and_a_third_is_refused(client):
    bodies = [{k: v2_card("pink", p)[k] for k in ("route_id", "slot_secret", "sealed_push")} for p in "abc"]
    results = post_concurrently(client, "/v2/slots", bodies)
    assert sorted(r.status_code for r in results) == [200, 200, 409]
    assert sql("SELECT string_agg(n::text, ',' ORDER BY n) FROM slots") == "1,2"


def test_concurrent_scans_of_two_cards_dont_interfere(client):
    bodies = [{k: v2_card(card, p)[k] for k in ("route_id", "slot_secret", "sealed_push")}
              for card in ("x", "y") for p in "ab"]
    results = post_concurrently(client, "/v2/slots", bodies)
    assert [r.status_code for r in results] == [200] * 4


def test_rescan_is_idempotent_replaces_sealed_push_and_keeps_created_date(client):
    first = v2_card("pink", "a")
    join(client, first)
    sql("UPDATE slots SET created_date = CURRENT_DATE - 10, dead_since = CURRENT_DATE - 1")
    before = sql("SELECT created_date FROM slots")
    again = v2_card("pink", "a", lang="de")
    r = join(client, again)
    assert (r.status_code, r.json()) == (200, {"status": "ok"})
    assert sql("SELECT created_date FROM slots") == before
    assert sql("SELECT dead_since IS NULL FROM slots") == "t"
    assert sql("SELECT sealed_push FROM slots") == again["sealed_push"]
    assert sql("SELECT COUNT(*) FROM slots") == "1"
    assert sql("SELECT value FROM daily_stats WHERE metric = 'slots_joined'") == "1"


def test_rescan_of_own_slot_works_on_a_burned_card_but_a_stranger_is_refused(client):
    join(client, v2_card("pink", "a"))
    join(client, v2_card("pink", "b"))
    sql(f"INSERT INTO burned_routes (route_id) VALUES ('{v2_card('pink', 'a')['route_id']}')")
    assert join(client, v2_card("pink", "b")).status_code == 200
    assert join(client, v2_card("pink", "c")).status_code == 409


def test_a_partner_slot_gets_the_free_number(client):
    join(client, v2_card("pink", "a"))
    join(client, v2_card("pink", "b"))
    sql("DELETE FROM slots WHERE n = 1")
    join(client, v2_card("pink", "c"))
    assert sql("SELECT string_agg(n::text, ',' ORDER BY n) FROM slots") == "1,2"


def test_new_install_counts_once_and_a_409_counts_nothing(client):
    join(client, v2_card("pink", "a"), new_install=True)
    join(client, v2_card("pink", "a"), new_install=True)
    assert sql("SELECT value FROM daily_stats WHERE metric = 'new_installs'") == "2"
    join(client, v2_card("pink", "b"))
    join(client, v2_card("pink", "c"), new_install=True)
    assert sql("SELECT value FROM daily_stats WHERE metric = 'new_installs'") == "2"


def test_reseal_replaces_and_clears_dead_since(client):
    join(client, v2_card("pink", "a"))
    sql("UPDATE slots SET dead_since = CURRENT_DATE")
    new = v2_card("pink", "a", lang="de")
    r = client.post("/v2/slots/reseal", json={"cards": [{k: new[k] for k in ("route_id", "slot_secret", "sealed_push")}]})
    assert (r.status_code, r.json()) == (200, {"status": "ok"})
    assert sql("SELECT sealed_push FROM slots") == new["sealed_push"]
    assert sql("SELECT dead_since IS NULL FROM slots") == "t"


def test_reseal_with_a_wrong_secret_changes_nothing(client):
    good, other = v2_card("pink", "a"), v2_card("blue", "a")
    join(client, good)
    join(client, other)
    before = slots_dump()
    bad = {**v2_card("pink", "a", lang="de"), "slot_secret": sha256_hex("wrong")}
    cards = [
        {k: v2_card("blue", "a", lang="de")[k] for k in ("route_id", "slot_secret", "sealed_push")},
        {k: bad[k] for k in ("route_id", "slot_secret", "sealed_push")},
    ]
    r = client.post("/v2/slots/reseal", json={"cards": cards})
    assert (r.status_code, r.json()) == (403, {"detail": "unknown_card"})
    assert slots_dump() == before


def test_wrong_secret_and_unknown_route_answer_alike(client):
    join(client, v2_card("pink", "a"))
    c = v2_card("pink", "a")
    wrong_secret = {"route_id": c["route_id"], "slot_secret": sha256_hex("x"), "sealed_push": c["sealed_push"]}
    unknown = {"route_id": sha256_hex("nope"), "slot_secret": c["slot_secret"], "sealed_push": c["sealed_push"]}
    a = client.post("/v2/slots/reseal", json={"cards": [wrong_secret]})
    b = client.post("/v2/slots/reseal", json={"cards": [unknown]})
    assert (a.status_code, a.json()) == (b.status_code, b.json()) == (403, {"detail": "unknown_card"})


def test_422_leaks_no_input(client):
    c = v2_card("pink", "a")
    bad_secret = c["slot_secret"].upper()
    r = client.post("/v2/slots", json={"route_id": c["route_id"], "slot_secret": bad_secret, "sealed_push": c["sealed_push"]})
    assert r.status_code == 422
    for secret in (bad_secret, c["route_id"], c["sealed_push"]):
        assert secret not in r.text
    r = client.post("/v2/slots", json={**{k: c[k] for k in ("route_id", "slot_secret", "sealed_push")}, "extra": c["slot_secret"]})
    assert r.status_code == 422
    assert c["slot_secret"] not in r.text
