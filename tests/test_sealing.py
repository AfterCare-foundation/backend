"""The sealed-push opener: the doc vector opens, every bad input fails with fixed text."""

import base64
import json
import traceback

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.services.sealing import SEAL_ERROR_TEXT, SealError, open_sealed, slot_hash

SEAL_KEY = "5bc9124fc1d449fa5d4925b0efc0e7d2d50e8b36b06d10abd950327a23124392"
SLOT_SECRET = "811ebc9091ea9e63aeccbcbdbb6571ca4b0af91b5e3be408073e08b4fa8eaae7"
SLOT_HASH = "22cddc42ca0f0cfa4959482778b43a7780f3c09a30eb5ed559d9a0980a01c2bc"
SEALED_PUSH = (
    "sLGys7S1tre4ubq7/v9bvO6kelsER+cnlRIpCGbvjBNUt/fMYU6iTFzKYraGn8qu4n5ZXN2yqRxlltR5IyaG25z+FhLUXzJp6Wjomhw2mZZMLX3Hb73L"
    "6UBMAXcJUTRs3Z7hF+DfGkdeEEcgI+wx7YwGet/82D507A2fnlfungKrYJYtQ/usfrLMWXEpZ/PowVcFhA1zKQjUzJuq9FHtZfiBI/9Pwpq3Zmo9anqd"
    "6EoeRxGJJKbFslCoYGeY4b7Gm+hzRtZvbcUkAfTTnvReI7JlGOdvypMSs/SZLOE6w8tV0fZ6yNl6yd9fZ0gnYen2NmkvpLWsB4gsKufGX+o4AFLD9BTn"
    "VnbpJE/3whF9k93RJ3DCllZ/X2HIQmM="
)
TOKEN = "ab" * 32
NONCE = bytes(range(0xB0, 0xBC))


def seal(plaintext: bytes, key_hex: str = SEAL_KEY) -> str:
    return base64.b64encode(NONCE + AESGCM(bytes.fromhex(key_hex)).encrypt(NONCE, plaintext, None)).decode()


def seal_json(obj_text: str) -> str:
    return seal(obj_text.encode().ljust(256, b"\x00"))


def good_json(p="ios", t=TOKEN, l="de") -> str:
    return json.dumps({"p": p, "t": t, "l": l}, separators=(",", ":"))


def test_doc_vector_opens():
    assert open_sealed(SEAL_KEY, SEALED_PUSH) == ("ios", TOKEN, "de")


def test_fresh_seal_roundtrips_for_android():
    token = "A1_:.-" * 10
    assert open_sealed(SEAL_KEY, seal_json(good_json("android", token, "en"))) == ("android", token, "en")


def test_unpadded_256_byte_json_is_allowed():
    token = "ab" * 100  # 200 chars, the ios maximum
    text = good_json(t=token)
    padded = text.encode() + b"\x00" * (256 - len(text))
    assert open_sealed(SEAL_KEY, seal(padded))[1] == token


def test_slot_hash_matches_vector():
    assert slot_hash(SLOT_SECRET) == SLOT_HASH


@pytest.mark.parametrize("bad", [SLOT_SECRET.upper(), SLOT_SECRET[:63], SLOT_SECRET + "\n", None, 5, "zz" * 32])
def test_slot_hash_refuses_bad_input(bad):
    with pytest.raises(SealError):
        slot_hash(bad)


def _flipped():
    raw = bytearray(base64.b64decode(SEALED_PUSH))
    raw[20] ^= 1
    return base64.b64encode(bytes(raw)).decode()


OTHER_KEY = "00" * 32
UTF16 = good_json().encode("utf-16").ljust(256, b"\x00")

CASES = {
    "wrong_key": (OTHER_KEY, SEALED_PUSH),
    "flipped_bit": (SEAL_KEY, _flipped()),
    "short_379": (SEAL_KEY, SEALED_PUSH[:379]),
    "long_381": (SEAL_KEY, SEALED_PUSH + "A"),
    "not_base64": (SEAL_KEY, "!" + SEALED_PUSH[1:]),
    "nonzero_padding": (SEAL_KEY, seal(good_json().encode().ljust(255, b"\x00") + b"\x01")),
    "nonzero_after_zero": (SEAL_KEY, seal(good_json().encode() + b"\x00\x01".ljust(256 - len(good_json()), b"\x00"))),
    "utf16": (SEAL_KEY, seal(UTF16[:256])),
    "wrong_plaintext_size": (SEAL_KEY, seal(good_json().encode().ljust(255, b"\x00"))),
    "extra_key": (SEAL_KEY, seal_json(json.dumps({"p": "ios", "t": TOKEN, "l": "de", "x": 1}, separators=(",", ":")))),
    "missing_key": (SEAL_KEY, seal_json(json.dumps({"p": "ios", "t": TOKEN}, separators=(",", ":")))),
    "duplicate_key": (SEAL_KEY, seal_json('{"p":"ios","t":"%s","l":"de","l":"en"}' % TOKEN)),
    "unknown_platform": (SEAL_KEY, seal_json(good_json(p="web"))),
    "unknown_lang": (SEAL_KEY, seal_json(good_json(l="fr"))),
    "short_ios_token": (SEAL_KEY, seal_json(good_json(t="ab" * 31 + "a"))),
    "non_hex_ios_token": (SEAL_KEY, seal_json(good_json(t="zz" * 32))),
    "list_platform": (SEAL_KEY, seal_json('{"p":["ios"],"t":"%s","l":"de"}' % TOKEN)),
    "not_an_object": (SEAL_KEY, seal_json("[1,2,3]")),
    "not_json": (SEAL_KEY, seal_json("hello")),
    "uppercase_key": (SEAL_KEY.upper(), SEALED_PUSH),
    "key_trailing_newline": (SEAL_KEY + "\n", SEALED_PUSH),
    "short_key": (SEAL_KEY[:62], SEALED_PUSH),
    "non_str_key": (12345, SEALED_PUSH),
    "non_str_blob": (SEAL_KEY, 12345),
    "none_blob": (SEAL_KEY, None),
}


@pytest.mark.parametrize("name", list(CASES))
def test_failures_raise_fixed_sealerror_and_leak_nothing(name):
    key, blob = CASES[name]
    with pytest.raises(SealError) as info:
        open_sealed(key, blob)
    exc = info.value
    assert str(exc) == SEAL_ERROR_TEXT
    assert repr(exc) == f"SealError({SEAL_ERROR_TEXT!r})"
    assert exc.__cause__ is None
    assert exc.__context__ is None
    text = "".join(traceback.format_exception(exc))
    secrets = [TOKEN, SEAL_KEY, OTHER_KEY * 1]
    if isinstance(key, str) and len(key) > 8:
        secrets.append(key.strip())
    if isinstance(blob, str) and len(blob) > 8:
        secrets.append(blob[:40])
    for secret in secrets:
        assert secret not in text
