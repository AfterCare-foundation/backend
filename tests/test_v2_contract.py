"""The v2.1 test vectors in docs/CRYPTO.md, recomputed with plain `cryptography` calls."""

import base64
import hashlib
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

CRYPTO_MD = Path(__file__).resolve().parent.parent / "docs" / "CRYPTO.md"

TOKEN = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
INSTALL_SECRET = bytes(range(0x20, 0x40))
NONCE = bytes(range(0xB0, 0xBC))

ROUTE_ID = "7a4626761e714da82b642e9e700c6c96149003b47a360cc7a36568c0e5cedfd0"
SEAL_KEY = "5bc9124fc1d449fa5d4925b0efc0e7d2d50e8b36b06d10abd950327a23124392"
MSG_KEY = "45948aa1f2bf3af95770c57fd502e27f43e63756100406aac6862a780889f233"
SLOT_SECRET = "811ebc9091ea9e63aeccbcbdbb6571ca4b0af91b5e3be408073e08b4fa8eaae7"
SLOT_HASH = "22cddc42ca0f0cfa4959482778b43a7780f3c09a30eb5ed559d9a0980a01c2bc"
SEALED_JSON = '{"p":"ios","t":"' + "ab" * 32 + '","l":"de"}'
SEALED_PUSH = (
    "sLGys7S1tre4ubq7/v9bvO6kelsER+cnlRIpCGbvjBNUt/fMYU6iTFzKYraGn8qu4n5ZXN2yqRxlltR5IyaG25z+FhLUXzJp6Wjomhw2mZZMLX3Hb73L"
    "6UBMAXcJUTRs3Z7hF+DfGkdeEEcgI+wx7YwGet/82D507A2fnlfungKrYJYtQ/usfrLMWXEpZ/PowVcFhA1zKQjUzJuq9FHtZfiBI/9Pwpq3Zmo9anqd"
    "6EoeRxGJJKbFslCoYGeY4b7Gm+hzRtZvbcUkAfTTnvReI7JlGOdvypMSs/SZLOE6w8tV0fZ6yNl6yd9fZ0gnYen2NmkvpLWsB4gsKufGX+o4AFLD9BTn"
    "VnbpJE/3whF9k93RJ3DCllZ/X2HIQmM="
)

LABELS = ("aftercare/v2/route", "aftercare/v2/seal", "aftercare/v2/msg", "aftercare/v2/slot")


def _hkdf(ikm: bytes, info: str, salt: bytes | None = None) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info.encode()).derive(ikm)


def _doc() -> str:
    return CRYPTO_MD.read_text(encoding="utf-8")


def test_derived_keys_match_the_doc():
    for value, expected in (
        (_hkdf(TOKEN, "aftercare/v2/route"), ROUTE_ID),
        (_hkdf(TOKEN, "aftercare/v2/seal"), SEAL_KEY),
        (_hkdf(TOKEN, "aftercare/v2/msg"), MSG_KEY),
    ):
        assert value.hex() == expected
        assert expected in _doc()


def test_absent_salt_equals_32_zero_bytes():
    assert _hkdf(TOKEN, "aftercare/v2/route") == _hkdf(TOKEN, "aftercare/v2/route", b"\x00" * 32)


def test_route_id_is_not_the_v1_et_hash():
    assert ROUTE_ID != hashlib.sha256(TOKEN).hexdigest()


def test_slot_secret_and_hash_match_the_doc():
    route_bytes = bytes.fromhex(ROUTE_ID)
    secret = _hkdf(INSTALL_SECRET, "aftercare/v2/slot", route_bytes)
    assert secret.hex() == SLOT_SECRET
    assert hashlib.sha256(secret).hexdigest() == SLOT_HASH
    doc = _doc()
    for value in (INSTALL_SECRET.hex(), SLOT_SECRET, SLOT_HASH):
        assert value in doc


def test_sealed_push_vector():
    plaintext = SEALED_JSON.encode().ljust(256, b"\x00")
    blob = base64.b64encode(NONCE + AESGCM(bytes.fromhex(SEAL_KEY)).encrypt(NONCE, plaintext, None)).decode()
    assert blob == SEALED_PUSH
    assert len(blob) == 380
    raw = base64.b64decode(blob, validate=True)
    assert len(raw) == 284
    assert raw[:12] == NONCE
    opened = AESGCM(bytes.fromhex(SEAL_KEY)).decrypt(raw[:12], raw[12:], None)
    assert len(opened) == 256
    assert opened.rstrip(b"\x00") == SEALED_JSON.encode()
    assert len(SEALED_JSON) == 91
    doc = _doc()
    assert SEALED_PUSH in doc
    assert SEALED_JSON in doc
    assert NONCE.hex() in doc
    assert TOKEN.hex() in doc


def test_info_labels_are_in_the_doc():
    doc = _doc()
    for label in LABELS:
        assert label in doc
