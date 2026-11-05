"""Every encrypted_payload is exactly one size: 380 Base64 chars = 284 bytes."""

import hashlib
import logging
import time
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from tests.conftest import payload_for, sha256_hex, sql, subscribe, waiting

TOKEN = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
NONCE = bytes.fromhex("a0a1a2a3a4a5a6a7a8a9aaab")
VECTOR_JSON = b'{"v":2,"id":"QEFCQ0RFRkdISUpLTE1OTw","d":"2026-11-04","sti":["gonorrhoea","hiv"]}'
VECTOR_PAYLOAD = (
    "oKGio6SlpqeoqaqrHjn3jZsQ/uuY91afMvEAPlnWO9N/MIuDIrsLhRnYppG1EXjRBY0qzFXOXBs+bsaTmS1ygZCVHejLeeHeACFYQEQVf3aFyYS8k+12"
    "fP8eJUdgjxAn4qTKyF8Fa5MuFoifKTOo4WSfRXFgr1Z4FCFm8YLy/mjZbrNM/ylbR/rtJYqQXi77wwkCmkWvcDVqsF2ZohSiIS9lqUfYrcpamjR+cUw0"
    "c2c+FTDjGTD50Eo9aH5Ij26tupHIxMOo4wq/8vl6uqJVGMNHIK68YFt+zN5F4KtVLFPWpJ1vQisuEf05o7JpBrmnjwOb5aS9sARhup7mkkjg6+NqdxwP"
    "hfm8BSygs50Q3NNJK5V0124hcLHwNUk="
)
FIXED_MESSAGE = "encrypted_payload must be 380 Base64 characters (one padded message)"

CRYPTO_MD = Path(__file__).resolve().parent.parent / "docs" / "CRYPTO.md"


def _key() -> bytes:
    return hashlib.sha256(b"aftercare-enc-v1" + TOKEN).digest()


def test_vector_payload_is_380_chars():
    assert len(VECTOR_PAYLOAD) == 380


def test_crypto_md_vector_decrypts_to_padded_v2_json():
    import base64

    raw = base64.b64decode(VECTOR_PAYLOAD, validate=True)
    assert len(raw) == 284
    assert raw[:12] == NONCE
    plaintext = AESGCM(_key()).decrypt(raw[:12], raw[12:], None)
    assert len(plaintext) == 256
    assert plaintext.startswith(VECTOR_JSON)
    assert plaintext[len(VECTOR_JSON):] == b"\x00" * (256 - len(VECTOR_JSON))


def test_crypto_md_vector_reencrypts_to_the_same_payload():
    import base64

    padded = VECTOR_JSON + b"\x00" * (256 - len(VECTOR_JSON))
    sealed = AESGCM(_key()).encrypt(NONCE, padded, None)
    assert base64.b64encode(NONCE + sealed).decode() == VECTOR_PAYLOAD


def test_crypto_md_contains_the_vector_payload():
    assert VECTOR_PAYLOAD in CRYPTO_MD.read_text(encoding="utf-8")


def _post(client, payload: str):
    body = {
        "sender_push_id_hash": sha256_hex("push:alice"),
        "device_credential": sha256_hex("secret:alice"),
        "campaign_id": str(uuid4()),
        "deliveries": [{"et_hash": sha256_hex("card:pink"), "encrypted_payload": payload}],
    }
    return client.post("/notify", json=body)


def _two_phones(client):
    subscribe(client, device="alice", card="pink")
    subscribe(client, device="bob", card="pink")


def test_notify_accepts_the_vector_payload(client, sent):
    _two_phones(client)
    response = _post(client, VECTOR_PAYLOAD)
    assert response.status_code == 200, response.text
    assert waiting(client, device="bob") == [VECTOR_PAYLOAD]


def _bad_payloads():
    good = payload_for("pink")
    assert len(good) == 380 and good.endswith("=") and not good.endswith("==")
    cases = {
        "379 chars": good[:-1],
        "381 chars": good + "A",
        "empty": "",
        "trailing newline": good + "\n",
        "equals in the middle": good[:100] + "=" + good[101:],
        "ends in two equals (283 bytes)": good[:378] + "==",
        "no padding, wrong byte count": good[:379] + "A",
        "100000 chars": "A" * 100_000,
    }
    for ch in ("-", "_", " ", "é", "\n", "\x00"):
        cases[f"char {ch!r} inside"] = good[:10] + ch + good[11:]
    return cases


BAD = _bad_payloads()


@pytest.mark.parametrize("name", list(BAD))
def test_notify_refuses_anything_but_one_padded_message(client, sent, caplog, name):
    bad = BAD[name]
    _two_phones(client)
    with caplog.at_level(logging.DEBUG):
        start = time.perf_counter()
        response = _post(client, bad)
        elapsed = time.perf_counter() - start

    assert response.status_code == 422, response.text
    errors = response.json()["detail"]
    assert len(errors) == 1
    assert errors[0]["type"] == "value_error"
    assert errors[0]["msg"].endswith(FIXED_MESSAGE)
    assert errors[0]["loc"] == ["body", "deliveries", 0, "encrypted_payload"]
    if len(bad) > 20:
        assert bad not in response.text
        assert bad not in caplog.text
    assert sql("SELECT count(*) FROM mailbox") == "0"
    assert sent == []
    if len(bad) >= 100_000:
        assert elapsed < 2


def test_a_wrong_payload_in_one_delivery_stores_nothing_for_the_others(client, sent):
    _two_phones(client)
    subscribe(client, device="cara", card="green")
    body = {
        "sender_push_id_hash": sha256_hex("push:alice"),
        "device_credential": sha256_hex("secret:alice"),
        "campaign_id": str(uuid4()),
        "deliveries": [
            {"et_hash": sha256_hex("card:pink"), "encrypted_payload": payload_for("pink")},
            {"et_hash": sha256_hex("card:green"), "encrypted_payload": payload_for("green")[:-1]},
        ],
    }
    assert client.post("/notify", json=body).status_code == 422
    assert sql("SELECT count(*) FROM mailbox") == "0"
