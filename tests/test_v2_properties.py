"""Privacy properties of the v2 stored data and logs, not of single endpoints.

Everything is derived the way docs/CRYPTO.md section 4 recommends, so the
secrets searched for here are the real ones.
"""

import base64
import hashlib
import json
import logging
import os
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from tests.conftest import post_concurrently, sha256_hex, sql

MARKER = "chlamydia-marker"
A_INSTALL, B_INSTALL = bytes(range(32)), bytes(range(32, 64))
A_TOKEN, B_TOKEN = sha256_hex("prop:token:a"), sha256_hex("prop:token:b")


def hkdf(ikm: bytes, info: str, salt: bytes | None = None) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info.encode()).derive(ikm)


def card(label: str) -> dict:
    token = hashlib.sha256(label.encode()).digest()[:16]
    return {
        "token": token,
        "route_id": hkdf(token, "aftercare/v2/route").hex(),
        "box_key": hkdf(token, "aftercare/v2/keybox").hex(),
        "msg_key": hkdf(token, "aftercare/v2/msg").hex(),
    }


def padded(obj: dict) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode().ljust(256, b"\x00")


def seal(key_hex: str, plaintext: bytes) -> str:
    nonce = os.urandom(12)
    return base64.b64encode(nonce + AESGCM(bytes.fromhex(key_hex)).encrypt(nonce, plaintext, None)).decode()


def phone(install_secret: bytes, c: dict, push_token: str, lang: str = "en") -> dict:
    return {
        "card": c,
        "install_secret": install_secret,
        "slot_secret": hkdf(install_secret, "aftercare/v2/slot", bytes.fromhex(c["route_id"])).hex(),
        "own_seal_key": hkdf(install_secret, "aftercare/v2/own-seal", bytes.fromhex(c["route_id"])).hex(),
        "plaintext": padded({"p": "ios", "t": push_token, "l": lang}),
    }


def sealed(p: dict) -> str:
    return seal(p["own_seal_key"], p["plaintext"])


def key_box_of(p: dict) -> str:
    return seal(p["card"]["box_key"], padded({"k": p["own_seal_key"]}))


def open_box(box: str, box_key: str) -> str:
    raw = base64.b64decode(box, validate=True)
    return json.loads(AESGCM(bytes.fromhex(box_key)).decrypt(raw[:12], raw[12:], None).rstrip(b"\x00"))["k"]


def slot_hash_of(p: dict) -> str:
    return hashlib.sha256(bytes.fromhex(p["slot_secret"])).hexdigest()


def join(client, p):
    body = {
        "route_id": p["card"]["route_id"], "slot_secret": p["slot_secret"],
        "sealed_push": sealed(p), "key_box": key_box_of(p),
    }
    r = client.post("/v2/slots", json=body)
    assert r.status_code == 200, r.text
    p["key_box"] = body["key_box"]


def proof(p):
    return {"route_id": p["card"]["route_id"], "slot_secret": p["slot_secret"]}


def tables() -> list[str]:
    return sql("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").split("\n")


def rows(table: str) -> set[str]:
    out = sql(f'SELECT t::text FROM "{table}" t')
    return set(out.split("\n")) if out else set()


def all_rows() -> dict[str, set[str]]:
    return {t: rows(t) for t in tables()}


def dump() -> str:
    return "\n".join(sql(f'SELECT t::text FROM "{t}" t') for t in tables())


def partner_key(client, p):
    """The partner's own seal key, taken from the key box in p's inbox (before pickup)."""
    r = client.post("/v2/inbox", json={"cards": [proof(p)]})
    assert r.status_code == 200, r.text
    return open_box(r.json()["cards"][0]["partner_key_box"], p["card"]["box_key"])


def notify_body(client, sender, campaign=None):
    c = sender["card"]
    payload = seal(c["msg_key"], padded({"v": 2, "sti": MARKER}))
    return {
        "campaign_id": campaign or str(uuid4()),
        "deliveries": [{
            "route_id": c["route_id"], "slot_secret": sender["slot_secret"],
            "seal_key": partner_key(client, sender), "payload": payload,
        }],
    }


def pair(client, label):
    c = card(label)
    a, b = phone(A_INSTALL, c, A_TOKEN), phone(B_INSTALL, c, B_TOKEN)
    join(client, a)
    join(client, b)
    return a, b


def test_no_value_is_shared_between_two_cards(client):
    # Invariant 2: one phone on two cards cannot be linked by anything the server stores.
    cx, cy = card("card-x"), card("card-y")
    ax, bx = phone(A_INSTALL, cx, A_TOKEN), phone(B_INSTALL, cx, B_TOKEN)
    ay, by = phone(A_INSTALL, cy, A_TOKEN), phone(bytes(range(64, 96)), cy, sha256_hex("prop:token:c"))
    for p in (ax, bx, ay, by):
        join(client, p)
    assert client.post("/v2/notify", json=notify_body(client, ax)).status_code == 200
    assert client.post("/v2/notify", json=notify_body(client, ay)).status_code == 200

    def values(c):
        found = set()
        for t in ("slots", "slot_mailbox", "burned_routes"):
            for line in sql(f"SELECT * FROM {t} WHERE route_id = '{c['route_id']}'").split("\n"):
                for v in line.split("|"):
                    # Dates, n, counters and flags are under 32 characters; every identifier is at least 36.
                    if len(v) >= 32:
                        found.add(v)
        return found

    x, y = values(cx), values(cy)
    assert len(x) >= 5 and len(y) >= 5
    assert not (x & y)


def test_notify_leaves_no_row_naming_the_sender(client):
    # Invariant 2: the server cannot tell who sent a message.
    a, b = pair(client, "card-s")
    route, sender_hash = a["card"]["route_id"], slot_hash_of(a)
    sender_n = int(sql(f"SELECT n FROM slots WHERE slot_hash = '{sender_hash}'"))
    before = all_rows()
    assert client.post("/v2/notify", json=notify_body(client, a)).status_code == 200
    after = all_rows()
    new = {t: after[t] - before[t] for t in after}
    # Only the sender's own counters change in slots; its hash is stored there and nowhere else.
    assert len(new["slots"]) == 1 and sender_hash in next(iter(new["slots"]))
    # The one new mailbox row belongs to the recipient's (route_id, n).
    assert sql("SELECT n FROM slot_mailbox") == str(3 - sender_n)
    assert sql("SELECT COUNT(*) FROM slot_mailbox") == "1"
    for t, fresh in new.items():
        if t in ("slots", "slot_mailbox"):
            continue
        for row in fresh:
            assert sender_hash not in row and route not in row
    assert dump().count(sender_hash) == 1


def test_forget_leaves_nothing_of_the_slot(client):
    # Invariant 5: deleting data really deletes it; the partner is untouched.
    a, b = pair(client, "card-f")
    assert client.post("/v2/notify", json=notify_body(client, a)).status_code == 200  # a message for b
    assert client.post("/v2/notify", json=notify_body(client, b)).status_code == 200  # one for a
    route = a["card"]["route_id"]
    b_n = sql(f"SELECT n FROM slots WHERE slot_hash = '{slot_hash_of(b)}'")
    b_mail = sql(f"SELECT id FROM slot_mailbox WHERE route_id = '{route}' AND n = {b_n}")
    assert client.post("/v2/forget", json={"cards": [proof(a)]}).status_code == 200
    assert slot_hash_of(a) not in dump()
    assert sql(f"SELECT n FROM slots WHERE route_id = '{route}'") == b_n
    assert sql(f"SELECT id FROM slot_mailbox WHERE route_id = '{route}'") == b_mail
    assert sql("SELECT route_id FROM burned_routes") == route


def run_cycle(client, check):
    """join -> reseal -> notify -> inbox -> confirm -> forget; check() runs after each step."""
    c = card("card-cycle")
    a, b = phone(A_INSTALL, c, A_TOKEN, "de"), phone(B_INSTALL, c, B_TOKEN)
    join(client, a)
    check("join a")
    join(client, b)
    check("join b")
    fresh = sealed(a)
    r = client.post("/v2/slots/reseal", json={"cards": [{**proof(a), "sealed_push": fresh}]})
    assert r.status_code == 200
    check("reseal")
    assert client.post("/v2/notify", json=notify_body(client, a)).status_code == 200
    check("notify")
    r = client.post("/v2/inbox", json={"cards": [proof(b)], "first_open_today": True})
    assert r.status_code == 200 and len(r.json()["notifications"]) == 1
    check("inbox")
    ids = [n["id"] for n in r.json()["notifications"]]
    r = client.post("/v2/inbox/confirm", json={"cards": [proof(b)], "ids": ids})
    assert r.status_code == 200
    check("confirm")
    assert client.post("/v2/forget", json={"cards": [proof(a)]}).status_code == 200
    check("forget")
    return a, b, c, fresh


def secrets_of(a, b, c):
    plain = padded({"v": 2, "sti": MARKER})
    return [
        a["own_seal_key"], b["own_seal_key"], c["box_key"], c["msg_key"], A_TOKEN, B_TOKEN, a["slot_secret"], b["slot_secret"],
        A_INSTALL.hex(), B_INSTALL.hex(), MARKER, plain.hex(), base64.b64encode(plain).decode(),
        a["plaintext"].hex(), base64.b64encode(a["plaintext"]).decode(),
    ]


def test_dump_holds_no_secret_after_every_step(client):
    # Invariants 1 and 7: the server never holds keys, tokens or plaintext, at any point.
    c = card("card-cycle")
    secrets = secrets_of(phone(A_INSTALL, c, A_TOKEN, "de"), phone(B_INSTALL, c, B_TOKEN), c)

    def check(step):
        text = dump()
        for s in secrets:
            assert s not in text, step

    run_cycle(client, check)


def test_logs_hold_no_secret_or_route_id(client, caplog):
    # Invariant 3: logs carry counts and type names only.
    caplog.set_level(logging.DEBUG)
    a, b, c, fresh = run_cycle(client, lambda step: None)
    forbidden = secrets_of(a, b, c) + [c["route_id"], fresh]
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert text
    for s in forbidden:
        assert s not in text


def test_parallel_notifies_on_one_slot_stay_within_the_daily_limit(client):
    # Invariant 4: the abuse limit holds under a race.
    a, b = pair(client, "card-p")
    responses = post_concurrently(client, "/v2/notify", [notify_body(client, a) for _ in range(20)])
    assert sorted(r.status_code for r in responses) == [200, 200] + [429] * 18
    assert sql("SELECT COUNT(*) FROM slot_mailbox") == "2"


CARD_LABELS = (
    "aftercare/v2/route", "aftercare/v2/msg", "aftercare/v2/slot", "aftercare/v2/keybox",
    "aftercare/v2/own-seal", "aftercare/v2/seal",  # the last one is the removed card-derived seal key
)


def opens_any_stored_push(token: bytes) -> bool:
    """True if any key derived from the card token opens any stored sealed_push."""
    for stored in sql("SELECT sealed_push FROM slots").split("\n"):
        raw = base64.b64decode(stored, validate=True)
        for label in CARD_LABELS:
            try:
                AESGCM(hkdf(token, label)).decrypt(raw[:12], raw[12:], None)
            except InvalidTag:
                continue
            return True
    return False


def opens_any_stored_box(token: bytes) -> bool:
    """True if the card's box key opens any stored key_box (NULL boxes come back as empty lines)."""
    box_key = AESGCM(hkdf(token, "aftercare/v2/keybox"))
    for stored in sql("SELECT key_box FROM slots WHERE key_box IS NOT NULL").split("\n"):
        if not stored:
            continue
        raw = base64.b64decode(stored, validate=True)
        try:
            box_key.decrypt(raw[:12], raw[12:], None)
        except InvalidTag:
            continue
        return True
    return False


def test_after_forget_the_card_opens_nothing_stored(client):
    # Invariants 1 and 5: a database copy plus the card token opens no box and no push after a forget.
    a, b = pair(client, "card-forget")
    c = a["card"]
    assert opens_any_stored_box(c["token"])  # the check can fail: before the forget the box opens
    assert client.post("/v2/forget", json={"cards": [proof(a)]}).status_code == 200
    assert not opens_any_stored_box(c["token"])
    assert not opens_any_stored_push(c["token"])
    text = dump()
    assert a["own_seal_key"] not in text and b["own_seal_key"] not in text


def test_before_pickup_the_card_opens_the_box_and_after_pickup_nothing(client):
    # Invariants 1 and 7. The window before pickup is documented in CRYPTO.md section 4 ("Remaining window").
    a, b = pair(client, "card-window")
    c = a["card"]
    assert sql("SELECT COUNT(*) FROM slots WHERE key_box IS NOT NULL") == "2"
    box_a = sql(f"SELECT key_box FROM slots WHERE slot_hash = '{slot_hash_of(a)}'")
    assert open_box(box_a, hkdf(c["token"], "aftercare/v2/keybox").hex()) == a["own_seal_key"]
    # Even in the window the card alone opens no push address directly: it opens the box, then the key.
    assert not opens_any_stored_push(c["token"])

    for p in (a, b):
        assert client.post("/v2/inbox", json={"cards": [proof(p)]}).status_code == 200
    for p in (a, b):
        assert client.post("/v2/keys/confirm", json={"cards": [proof(p)]}).status_code == 200

    text = dump()
    assert a["key_box"] not in text and b["key_box"] not in text
    assert sql("SELECT COUNT(*) FROM slots WHERE key_box IS NOT NULL") == "0"
    assert not opens_any_stored_push(c["token"])
    assert hkdf(c["token"], "aftercare/v2/keybox").hex() not in text
    for s in secrets_of(a, b, c):
        assert s not in text
