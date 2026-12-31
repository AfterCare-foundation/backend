"""The v3 test vectors in docs/CRYPTO.md, recomputed with plain `cryptography` calls."""

import base64
import hashlib
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

CRYPTO_MD = Path(__file__).resolve().parent.parent / "docs" / "CRYPTO.md"

TOKEN = bytes(range(16))
INSTALL_SECRET = bytes(range(0x20, 0x40))
DEVICE_ID = bytes(range(0x40, 0x60)).hex()
INBOX_ID = bytes(range(0x60, 0x80)).hex()
NONCE = bytes(range(0xD0, 0xDC))

ROUTE_ID = "8f71f3e0614468976db5ec8d94a6d4f4b9434c8c6970b362e2ac6d7dd8f5aa28"
MATCH_KEY = "9c5c25f6766744ddb38d5771152b2240bc6cc6c3448d03e92e615e80dcd68489"
MSG_KEY = "4d32b6071507cd4c3fe9aa2012afe3f90ca66556a25145173c475f1323b1375c"
PICKUP_SECRET = "ef4673368ad0e09e3b8086bc54891c81cd3a5788c126f2053af054b3efdcdb44"
PICKUP_HASH = "d0fbc1ff569d56d3a639abfec948e38942ab57f6d8af381b72a9e14e8a22738c"
ROUTE_ID_HASH = "14232990fb973e321f0e268358d2db997a3de1073202647124fed713385bbd5e"
BOX_JSON = '{"device_id":"' + DEVICE_ID + '","inbox_id":"' + INBOX_ID + '"}'
BOX = (
    "0NHS09TV1tfY2drbZe4W/+hB+HVUm0kEYnq8+56EQVYD/z3rgr94JafokbGvzI72Pj8dyzgIbSuyB7605nBd5Npj4v3x2YnoC1nmR+2C8INbMvAOK+4f"
    "JT8qeiOWI6QTD0ZabZ1cCoHKIr82W1mzl6cOGXEJu9hAYUanMTYm375+9yzX5W/PBfVLYWSEWP9zk7DkU/9jvKJNM4dkJY83KL+TzeN/UiojZG1a1ZTU"
    "YrRQhKTxd7iw3YEFn3+4PCTwiKjXhOMwfguWHH7sC+ICh/qDEytytlAEHZg/Puc8KyfTLCrDh165JzaidRyaWoCq9oDICu96YD1G20it6G14515UWPKH"
    "202+zgiudcbneFpmnkmqiu+dvEIPp+Q="
)


def _hkdf(ikm: bytes, info: str, salt: bytes | None = None) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info.encode()).derive(ikm)


def _v3() -> str:
    doc = CRYPTO_MD.read_text(encoding="utf-8")
    return doc[doc.index("## 5. v3 matching") :]


def test_derived_keys_match_the_doc():
    doc = _v3()
    for label, expected in (
        ("aftercare/v3/route", ROUTE_ID),
        ("aftercare/v3/match", MATCH_KEY),
        ("aftercare/v3/msg", MSG_KEY),
    ):
        assert _hkdf(TOKEN, label).hex() == expected
        assert expected in doc
        assert label in doc


def test_pickup_secret_and_hashes_match_the_doc():
    route = bytes.fromhex(ROUTE_ID)
    pickup = _hkdf(INSTALL_SECRET, "aftercare/v3/pickup", route)
    assert pickup.hex() == PICKUP_SECRET
    assert hashlib.sha256(pickup).hexdigest() == PICKUP_HASH
    assert hashlib.sha256(route).hexdigest() == ROUTE_ID_HASH
    doc = _v3()
    for value in (INSTALL_SECRET.hex(), PICKUP_SECRET, PICKUP_HASH, ROUTE_ID_HASH, "aftercare/v3/pickup"):
        assert value in doc


def test_v3_keys_differ_from_each_other_and_from_v2():
    keys = {_hkdf(TOKEN, f"aftercare/v3/{n}") for n in ("route", "match", "msg")}
    assert len(keys) == 3
    assert ROUTE_ID != hashlib.sha256(TOKEN).hexdigest()


def test_box_vector():
    assert len(BOX_JSON) == 158
    plaintext = BOX_JSON.encode().ljust(256, b"\x00")
    key = bytes.fromhex(MATCH_KEY)
    blob = base64.b64encode(NONCE + AESGCM(key).encrypt(NONCE, plaintext, None)).decode()
    assert blob == BOX
    assert len(blob) == 380
    raw = base64.b64decode(blob, validate=True)
    assert len(raw) == 284
    opened = AESGCM(key).decrypt(raw[:12], raw[12:], None)
    assert len(opened) == 256
    assert opened.rstrip(b"\x00") == BOX_JSON.encode()
    doc = _v3()
    for value in (BOX, BOX_JSON, NONCE.hex(), DEVICE_ID, INBOX_ID, TOKEN.hex()):
        assert value in doc


def test_endpoints_are_in_the_doc():
    doc = _v3()
    for path in (
        "/v3/devices", "/v3/inboxes", "/v3/cards", "/v3/cards/pickup", "/v3/cards/confirm",
        "/v3/cards/withdraw", "/v3/cards/alert", "/v3/notify", "/v3/inbox", "/v3/inbox/confirm",
    ):
        assert f"`POST {path}" in doc
    for line in ("`DELETE /v3/devices", "`DELETE /v3/inboxes"):
        assert line in doc
    for detail in ("device_mismatch", "unknown_inbox", "code_in_use", "unknown_card", "campaign_already_used", "busy"):
        assert detail in doc
    assert "one delivery per notify request" in doc.lower()
