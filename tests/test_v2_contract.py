"""The v2.1 test vectors in docs/CRYPTO.md, recomputed with plain `cryptography` calls."""

import base64
import hashlib
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

CRYPTO_MD = Path(__file__).resolve().parent.parent / "docs" / "CRYPTO.md"

TOKEN = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
INSTALL_SECRET = bytes(range(0x20, 0x40))
NONCE = bytes(range(0xB0, 0xBC))
KEY_BOX_NONCE = bytes(range(0xC0, 0xCC))

ROUTE_ID = "7a4626761e714da82b642e9e700c6c96149003b47a360cc7a36568c0e5cedfd0"
BOX_KEY = "06cea07e18e7ded32a7300b5d327c1fea87d43c6235e0b9af249f41270f7299d"
OWN_SEAL_KEY = "ca146799348592b6e94ef926a1fe2757cb89a5bb2e28341cb050df5ae5d92f3a"
MSG_KEY = "45948aa1f2bf3af95770c57fd502e27f43e63756100406aac6862a780889f233"
SLOT_SECRET = "811ebc9091ea9e63aeccbcbdbb6571ca4b0af91b5e3be408073e08b4fa8eaae7"
SLOT_HASH = "22cddc42ca0f0cfa4959482778b43a7780f3c09a30eb5ed559d9a0980a01c2bc"
SEALED_JSON = '{"p":"ios","t":"' + "ab" * 32 + '","l":"de"}'
KEY_BOX_JSON = '{"k":"' + OWN_SEAL_KEY + '"}'
KEY_BOX = (
    "wMHCw8TFxsfIycrL2QBa1cfyn6fIkBEj2mkBpWprUaRvTKkefCX92gVdfiebxutEgpOfriOf/tabEEdnGr51oFLRS77YnQW9rpMyHUnGM4TYpxIuB5SU"
    "eWwg0r2aBX9BlsuZM48XHqf0qyuqx6if32TUblq4s8mK/9RgqLwI6UazW+N0x4aQIEa0K8Yj0pq0KbCr65sXyfAofM4yfyT8Vs6wT9QFe07V98u2BWz2"
    "L6rmhgSHAgzhKMgstrvwVD4/lhdrvjHosXNeW4AqR3fS4luUvdTvUbPouEgzDSgSbW0fZpdKkat/uEbV5UP+AxPMWD/MJqTjP5bkJsgG+zxG9L/hyGXH"
    "oTCdaAC8Mr8gsr0EZWpoy+H6hYfRnh0="
)
SEALED_PUSH = (
    "sLGys7S1tre4ubq76b4pTg2MWMtWKGIsD3d3czUZBn3KaX8cMXbV2sJFyI1equ7IwbRZwLgc45PoI9srW/peiCivs1XI3Haw0g+Jmsge0146mZh7mURJ"
    "erU5Dy7B4Lroh6oiBYPh+6EipAiWlCw1kx7GNVIi6EB4CW9ZN9T0XCch2nvXIGwQ+VEzA7KjX8XwTdf5jMAiObk/u9nHsTFgrXWIhjmeuy6i6Hgch5GI"
    "umjoedR+00bKRtcGf+nEv2tVzv2LXUW4h29XaCbTJ8u9wzWP5BaG8Ss8ToiF4M87NfJO2mIx3oly2QS2xJNwMefdLdifOVXajyVUgeeITQuCyL1BEUhF"
    "Up1mkTD8Mm5YKssuKnK1osZDcEtjAa8="
)

LABELS = (
    "aftercare/v2/route",
    "aftercare/v2/msg",
    "aftercare/v2/slot",
    "aftercare/v2/keybox",
    "aftercare/v2/own-seal",
)
REMOVED_SEAL_LABEL = "aftercare/v2/seal"


def _hkdf(ikm: bytes, info: str, salt: bytes | None = None) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info.encode()).derive(ikm)


def _doc() -> str:
    return CRYPTO_MD.read_text(encoding="utf-8")


def _section_41() -> str:
    doc = _doc()
    return doc[doc.index("### 4.1 Keys") : doc.index("### 4.2 Sealed push address")]


def test_derived_keys_match_the_doc():
    for value, expected in (
        (_hkdf(TOKEN, "aftercare/v2/route"), ROUTE_ID),
        (_hkdf(TOKEN, "aftercare/v2/keybox"), BOX_KEY),
        (_hkdf(TOKEN, "aftercare/v2/msg"), MSG_KEY),
    ):
        assert value.hex() == expected
        assert expected in _doc()


def test_the_card_derived_seal_key_is_gone_from_the_doc():
    assert f"`{REMOVED_SEAL_LABEL}`" not in _section_41()
    assert f"`{REMOVED_SEAL_LABEL}`" not in _doc()
    assert "| `seal_key` |" not in _section_41()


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


def test_own_seal_key_matches_the_doc():
    own = _hkdf(INSTALL_SECRET, "aftercare/v2/own-seal", bytes.fromhex(ROUTE_ID))
    assert own.hex() == OWN_SEAL_KEY
    assert own.hex() != SLOT_SECRET
    assert OWN_SEAL_KEY in _doc()
    assert "fixed for a card" in _doc()


def test_key_box_vector():
    assert len(KEY_BOX_JSON) == 72
    plaintext = KEY_BOX_JSON.encode().ljust(256, b"\x00")
    box_key = bytes.fromhex(BOX_KEY)
    blob = base64.b64encode(KEY_BOX_NONCE + AESGCM(box_key).encrypt(KEY_BOX_NONCE, plaintext, None)).decode()
    assert blob == KEY_BOX
    assert len(blob) == 380
    raw = base64.b64decode(blob, validate=True)
    assert len(raw) == 284
    assert raw[:12] == KEY_BOX_NONCE
    opened = AESGCM(box_key).decrypt(raw[:12], raw[12:], None)
    assert len(opened) == 256
    assert opened.rstrip(b"\x00") == KEY_BOX_JSON.encode()
    doc = _doc()
    for value in (KEY_BOX, KEY_BOX_JSON, KEY_BOX_NONCE.hex()):
        assert value in doc


def test_sealed_push_vector():
    plaintext = SEALED_JSON.encode().ljust(256, b"\x00")
    own = bytes.fromhex(OWN_SEAL_KEY)
    blob = base64.b64encode(NONCE + AESGCM(own).encrypt(NONCE, plaintext, None)).decode()
    assert blob == SEALED_PUSH
    assert len(blob) == 380
    raw = base64.b64decode(blob, validate=True)
    assert len(raw) == 284
    assert raw[:12] == NONCE
    opened = AESGCM(own).decrypt(raw[:12], raw[12:], None)
    assert len(opened) == 256
    assert opened.rstrip(b"\x00") == SEALED_JSON.encode()
    assert len(SEALED_JSON) == 91
    doc = _doc()
    assert SEALED_PUSH in doc
    assert SEALED_JSON in doc
    assert NONCE.hex() in doc
    assert TOKEN.hex() in doc


@pytest.mark.parametrize("label", (*LABELS, REMOVED_SEAL_LABEL))
def test_no_card_derived_key_opens_the_sealed_push(label):
    key = _hkdf(TOKEN, label)
    raw = base64.b64decode(SEALED_PUSH, validate=True)
    with pytest.raises(InvalidTag):
        AESGCM(key).decrypt(raw[:12], raw[12:], None)


def test_info_labels_are_in_the_doc():
    doc = _doc()
    for label in LABELS:
        assert label in doc
