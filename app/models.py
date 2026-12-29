# app/models.py
#
# Shared validation rules for request bodies (the v3 bodies are built on them).
# Every error text is fixed: the value is never part of the message.

import base64
import binascii
import re
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from app.hashes import is_sha256_hex
from app.push_tokens import is_valid_push_token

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


# ---------------------------------------------------------------------------
# v3 request bodies (docs/CRYPTO.md section 5). Unknown fields are refused. Every
# id and secret is 64 lowercase hex, every box and payload 380 Base64 characters.
# ---------------------------------------------------------------------------


class _V3Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _hex_fields(*names):
    def check(cls, v, info):
        return require_hex64(info.field_name, v)

    return field_validator(*names)(classmethod(check))


def _require_unique(values, field: str) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"{field} must be unique within a request")


class V3InboxProof(_V3Model):
    inbox_id: str
    inbox_secret: str
    _hex = _hex_fields("inbox_id", "inbox_secret")


class V3DeviceRequest(_V3Model):
    device_id: str
    device_credential: str
    push_token: str
    platform: str
    lang: str | None = None
    _hex = _hex_fields("device_id", "device_credential")

    @field_validator("lang", mode="before")
    @classmethod
    def validate_lang(cls, v):
        return normalize_lang(v)

    @field_validator("platform")
    @classmethod
    def validate_platform(cls, v):
        if v not in ("ios", "android"):
            raise ValueError("platform must be 'ios' or 'android'")
        return v

    # Runs only if every field passed, so a bad platform gives one error, not two.
    @model_validator(mode="after")
    def validate_push_token(self):
        if not is_valid_push_token(self.platform, self.push_token):
            raise ValueError("push_token does not match the platform's format")
        return self


class V3DeleteDeviceRequest(_V3Model):
    device_id: str
    device_credential: str
    inboxes: list[V3InboxProof] = Field(max_length=100)
    _hex = _hex_fields("device_id", "device_credential")

    @model_validator(mode="after")
    def validate_unique(self):
        _require_unique([i.inbox_id for i in self.inboxes], "inbox_id")
        return self


class V3DeleteInboxesRequest(_V3Model):
    """Delete inboxes without touching the device: for phones with more than 100 of them."""
    inboxes: list[V3InboxProof] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_unique(self):
        _require_unique([i.inbox_id for i in self.inboxes], "inbox_id")
        return self


class V3CreateInboxRequest(V3InboxProof):
    pass


class V3CardProof(_V3Model):
    route_id: str
    pickup_secret: str
    _hex = _hex_fields("route_id", "pickup_secret")


class V3JoinCardRequest(V3CardProof):
    box: str

    @field_validator("box")
    @classmethod
    def validate_box(cls, v):
        return require_blob("box", v)


class V3CardAlertRequest(V3CardProof):
    """One locked alert, left with a card the partner has not scanned yet."""
    payload: str

    @field_validator("payload")
    @classmethod
    def validate_payload(cls, v):
        return require_blob("payload", v)


class V3Delivery(_V3Model):
    device_id: str
    inbox_id: str
    payload: str
    _hex = _hex_fields("device_id", "inbox_id")

    @field_validator("payload")
    @classmethod
    def validate_payload(cls, v):
        return require_blob("payload", v)


# One delivery per notify request (README "One delivery per request"). Rows written in one
# transaction share a transaction id and sit side by side on disk, so a batch would mark its
# inboxes as "same sender" in any database copy. The list shape is kept so the body stays the same.
MAX_DELIVERIES_PER_NOTIFY = 1


class V3NotifyRequest(_V3Model):
    campaign_id: UUID
    deliveries: list[V3Delivery] = Field(min_length=1, max_length=MAX_DELIVERIES_PER_NOTIFY)


class V3InboxRequest(_V3Model):
    inboxes: list[V3InboxProof] = Field(min_length=1, max_length=100)
    first_open_today: StrictBool = False
    first_open_this_month: StrictBool = False

    @model_validator(mode="after")
    def validate_unique(self):
        _require_unique([i.inbox_id for i in self.inboxes], "inbox_id")
        return self


class V3InboxConfirmRequest(_V3Model):
    inboxes: list[V3InboxProof] = Field(min_length=1, max_length=100)
    ids: list[UUID] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def validate_unique(self):
        _require_unique([i.inbox_id for i in self.inboxes], "inbox_id")
        return self
