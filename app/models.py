# app/models.py
#
# Expected shape of every API request body.
# FastAPI rejects invalid JSON with 422 before our route code runs.

import base64
import binascii
import re
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from app.hashes import is_sha256_hex
from app.push_tokens import is_valid_push_token

CREDENTIAL_HEX = 64  # 256-bit secret, lowercase hex
PAYLOAD_BYTES = 284  # 12-byte nonce + 256-byte padded plaintext + 16-byte GCM tag
PAYLOAD_B64_CHARS = 380  # 284 bytes as padded standard Base64
# Alphabet only, "=" only as the last one or two characters.
_PAYLOAD_RE = re.compile(r"[A-Za-z0-9+/]{376}(?:[A-Za-z0-9+/]{4}|[A-Za-z0-9+/]{3}=|[A-Za-z0-9+/]{2}==)")


def require_hash(value: str) -> str:
    if not is_sha256_hex(value):
        raise ValueError("Must be a 64-character lowercase hex string (SHA-256)")
    return value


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


def require_credential(value: str) -> str:
    if not is_sha256_hex(value):
        raise ValueError("device_credential must be 32 random bytes as 64 lowercase hex chars")
    return value


def normalize_lang(value):
    """'en' or 'de' stay; anything else becomes 'en'; missing stays missing.
    Runs before type checking, so a bad value is never rejected or echoed back."""
    if value is None:
        return None
    return value if value in ("en", "de") else "en"


class SubscribeRequest(BaseModel):
    et_hash: str
    push_id_hash: str
    push_token: str
    platform: str
    device_credential: str = Field(description="256-bit secret from Keychain / Keystore, hex-encoded")
    lang: str | None = Field(default=None, description="'en' (default) or 'de': language of the push text")

    @field_validator("lang", mode="before")
    @classmethod
    def validate_lang(cls, v):
        return normalize_lang(v)

    @field_validator("et_hash", "push_id_hash")
    @classmethod
    def validate_hash(cls, v: str) -> str:
        return require_hash(v)

    @field_validator("device_credential")
    @classmethod
    def validate_credential(cls, v: str) -> str:
        return require_credential(v)

    @field_validator("platform")
    @classmethod
    def validate_platform(cls, v: str) -> str:
        if v not in ("ios", "android"):
            raise ValueError("Must be 'ios' or 'android'")
        return v

    # Runs only if every field passed, so a bad platform gives one error, not two.
    # The message is fixed text: the token must never be echoed or logged.
    @model_validator(mode="after")
    def validate_push_token(self):
        if not is_valid_push_token(self.platform, self.push_token):
            raise ValueError("push_token does not match the platform's format")
        return self


class Delivery(BaseModel):
    # Unknown fields (for example the removed scheduled_at) are rejected with 422,
    # so a client that still tries to schedule finds out instead of being ignored.
    model_config = ConfigDict(extra="forbid")

    et_hash: str
    encrypted_payload: str = Field(
        description=(
            "STI type encrypted on the phone with a key derived from THIS card's "
            "raw token. Each contact needs its own ciphertext. Server never decrypts. "
            "Always exactly 380 Base64 characters (284 bytes: nonce, 256 padded bytes, tag)."
        ),
    )

    @field_validator("encrypted_payload")
    @classmethod
    def validate_payload(cls, v: str) -> str:
        decode_payload(v)
        return v

    @field_validator("et_hash")
    @classmethod
    def validate_hash(cls, v: str) -> str:
        return require_hash(v)


class NotifyRequest(BaseModel):
    """One 'Notify contacts' tap, sent in one request with a fresh campaign_id."""
    sender_push_id_hash: str
    device_credential: str
    campaign_id: UUID
    deliveries: list[Delivery] = Field(min_length=1, max_length=100)

    @field_validator("sender_push_id_hash")
    @classmethod
    def validate_hash(cls, v: str) -> str:
        return require_hash(v)

    @field_validator("device_credential")
    @classmethod
    def validate_credential(cls, v: str) -> str:
        return require_credential(v)


class InboxRequest(BaseModel):
    """Fetch the messages waiting for this device."""
    push_id_hash: str
    device_credential: str

    @field_validator("push_id_hash")
    @classmethod
    def validate_hash(cls, v: str) -> str:
        return require_hash(v)


class InboxConfirmRequest(BaseModel):
    """Tell the server these messages arrived safely, so it can delete them."""
    push_id_hash: str
    device_credential: str
    ids: list[UUID] = Field(min_length=1, max_length=200)

    @field_validator("push_id_hash")
    @classmethod
    def validate_hash(cls, v: str) -> str:
        return require_hash(v)


class DeleteSubscriptionRequest(BaseModel):
    push_id_hash: str
    device_credential: str

    @field_validator("push_id_hash")
    @classmethod
    def validate_hash(cls, v: str) -> str:
        return require_hash(v)

    @field_validator("device_credential")
    @classmethod
    def validate_credential(cls, v: str) -> str:
        return require_credential(v)


class UpdatePushIdRequest(BaseModel):
    old_push_id_hash: str
    new_push_id_hash: str
    new_push_token: str
    new_platform: str
    device_credential: str
    lang: str | None = Field(default=None, description="'en' (default) or 'de': language of the push text")

    @field_validator("lang", mode="before")
    @classmethod
    def validate_lang(cls, v):
        return normalize_lang(v)

    @field_validator("old_push_id_hash", "new_push_id_hash")
    @classmethod
    def validate_hash(cls, v: str) -> str:
        return require_hash(v)

    @field_validator("device_credential")
    @classmethod
    def validate_credential(cls, v: str) -> str:
        return require_credential(v)

    @field_validator("new_platform")
    @classmethod
    def validate_platform(cls, v: str) -> str:
        if v not in ("ios", "android"):
            raise ValueError("Must be 'ios' or 'android'")
        return v

    @model_validator(mode="after")
    def validate_push_token(self):
        if not is_valid_push_token(self.new_platform, self.new_push_token):
            raise ValueError("new_push_token does not match the platform's format")
        return self


# ---------------------------------------------------------------------------
# v2.1 request bodies (docs/CRYPTO.md section 4). Every error text is fixed:
# the field name is a constant, the value is never part of the message.
# ---------------------------------------------------------------------------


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


def _require_unique_routes(items) -> None:
    routes = [item.route_id for item in items]
    if len(set(routes)) != len(routes):
        raise ValueError("route_id must be unique within a request")


class _V2Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class V2Card(_V2Model):
    route_id: str
    slot_secret: str

    @field_validator("route_id", "slot_secret")
    @classmethod
    def validate_hex(cls, v, info):
        return require_hex64(info.field_name, v)


class V2SealedCard(V2Card):
    sealed_push: str

    @field_validator("sealed_push")
    @classmethod
    def validate_sealed(cls, v):
        return require_blob("sealed_push", v)


class V2JoinRequest(V2SealedCard):
    key_box: str
    new_install: StrictBool = False

    @field_validator("key_box")
    @classmethod
    def validate_key_box(cls, v):
        return require_blob("key_box", v)


class V2ResealCard(V2SealedCard):
    key_box: str | None = None

    @field_validator("key_box")
    @classmethod
    def validate_key_box(cls, v):
        if v is None:  # null counts as absent: the stored box stays
            return None
        return require_blob("key_box", v)


class V2ResealRequest(_V2Model):
    cards: list[V2ResealCard] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_unique(self):
        _require_unique_routes(self.cards)
        return self


class V2Delivery(V2Card):
    seal_key: str
    payload: str

    @field_validator("seal_key")
    @classmethod
    def validate_seal_key(cls, v):
        return require_hex64("seal_key", v)

    @field_validator("payload")
    @classmethod
    def validate_payload(cls, v):
        return require_blob("payload", v)


class V2NotifyRequest(_V2Model):
    campaign_id: UUID
    deliveries: list[V2Delivery] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_unique(self):
        _require_unique_routes(self.deliveries)
        return self


class V2CardsRequest(_V2Model):
    cards: list[V2Card] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_unique(self):
        _require_unique_routes(self.cards)
        return self


class V2InboxRequest(V2CardsRequest):
    first_open_today: StrictBool = False
    first_open_this_month: StrictBool = False


class V2ConfirmRequest(V2CardsRequest):
    ids: list[UUID] = Field(min_length=1, max_length=200)


class V2ForgetRequest(V2CardsRequest):
    pass


class V2KeysConfirmRequest(V2CardsRequest):
    pass
