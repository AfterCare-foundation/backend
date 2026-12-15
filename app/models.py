# app/models.py
#
# Shared validation rules for request bodies (the v3 bodies are built on them).
# Every error text is fixed: the value is never part of the message.

import base64
import binascii
import re

from app.hashes import is_sha256_hex

PAYLOAD_BYTES = 284  # 12-byte nonce + 256-byte padded plaintext + 16-byte GCM tag
PAYLOAD_B64_CHARS = 380  # 284 bytes as padded standard Base64
# Alphabet only, "=" only as the last one or two characters.
_PAYLOAD_RE = re.compile(r"[A-Za-z0-9+/]{376}(?:[A-Za-z0-9+/]{4}|[A-Za-z0-9+/]{3}=|[A-Za-z0-9+/]{2}==)")


def decode_payload(v: str) -> bytes:
    """The fixed-size Base64 rule: 380 characters decoding to 284 bytes.

    Length first: a huge value is refused before any regex or decoding.
    The message is fixed text: the value must never be echoed or logged.
    """
    problem = ValueError(f"encrypted_payload must be {PAYLOAD_B64_CHARS} Base64 characters (one padded message)")
    if len(v) != PAYLOAD_B64_CHARS or _PAYLOAD_RE.fullmatch(v) is None:
        raise problem
    try:
        decoded = base64.b64decode(v, validate=True)
    except (binascii.Error, ValueError):
        raise problem from None
    if len(decoded) != PAYLOAD_BYTES:
        raise problem
    return decoded


def normalize_lang(value):
    """'en' or 'de' stay; anything else becomes 'en'; missing stays missing.
    Runs before type checking, so a bad value is never rejected or echoed back."""
    if value is None:
        return None
    return value if value in ("en", "de") else "en"


def require_hex64(field: str, v) -> str:
    if not is_sha256_hex(v):
        raise ValueError(f"{field} must be 64 lowercase hex characters")
    return v


def require_blob(field: str, v) -> str:
    try:
        decode_payload(v)
    except ValueError:
        raise ValueError(f"{field} must be {PAYLOAD_B64_CHARS} Base64 characters (one padded message)") from None
    return v
