# app/services/sealing.py
#
# Opens a sealed push address (docs/CRYPTO.md section 4.2). Pure functions:
# no database, no logging, no I/O. There is no HKDF here: the server never
# has a card TOKEN, so it cannot derive a seal key; the phone sends one.
#
# Every failure raises SealError with fixed text that carries no input and no
# cause. Callers must not log tracebacks with locals: the frames of this
# module hold the key and the blob as arguments.

import json
import re
from hashlib import sha256

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.models import decode_payload
from app.push_tokens import is_valid_push_token

SEAL_ERROR_TEXT = "sealed push address could not be opened"
SEALED_PLAINTEXT_BYTES = 256

# fullmatch, not app.hashes.is_sha256_hex: "$" there also accepts a trailing newline.
_HEX64 = re.compile(r"[0-9a-f]{64}")


class SealError(Exception):
    def __init__(self) -> None:
        super().__init__(SEAL_ERROR_TEXT)


def _is_hex64(value) -> bool:
    return isinstance(value, str) and _HEX64.fullmatch(value) is not None


def slot_hash(slot_secret_hex: str) -> str:
    """SHA-256 of the 32 raw secret bytes, lowercase hex."""
    if not _is_hex64(slot_secret_hex):
        raise SealError()
    return sha256(bytes.fromhex(slot_secret_hex)).hexdigest()


def _no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _open(seal_key_hex, sealed_push):
    if not _is_hex64(seal_key_hex):
        raise ValueError
    raw = decode_payload(sealed_push)
    plaintext = AESGCM(bytes.fromhex(seal_key_hex)).decrypt(raw[:12], raw[12:], None)
    if len(plaintext) != SEALED_PLAINTEXT_BYTES:
        raise ValueError
    body, zero, padding = plaintext.partition(b"\x00")
    if padding.strip(b"\x00"):
        raise ValueError
    text = body.decode("utf-8")  # strict, before parsing: json.loads on bytes guesses UTF-16/32
    data = json.loads(text, object_pairs_hook=_no_duplicate_keys)
    if not isinstance(data, dict) or set(data) != {"p", "t", "l"}:
        raise ValueError
    platform, token, lang = data["p"], data["t"], data["l"]
    if not (isinstance(platform, str) and isinstance(token, str) and isinstance(lang, str)):
        raise ValueError
    if platform not in ("ios", "android") or lang not in ("en", "de"):
        raise ValueError
    if not is_valid_push_token(platform, token):
        raise ValueError
    return platform, token, lang


def open_sealed(seal_key_hex: str, sealed_push: str) -> tuple[str, str, str]:
    """Return (platform, push token, lang), or raise SealError."""
    failed = False
    try:
        return _open(seal_key_hex, sealed_push)
    except Exception:
        failed = True
    # Raised outside the except block so no __context__ or __cause__ is attached.
    assert failed
    raise SealError()
