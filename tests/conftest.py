# Shared fixtures for HTTP tests.
#
# Tests run against their own database (TEST_DATABASE_URL, default
# aftercare_test on localhost), never the one in .env or DATABASE_URL, because
# every test wipes all tables. check_test_database_url() refuses anything that
# is not a local database named *_test, and the whole run stops before any
# connection if it fails.

import asyncio
import base64
import json
import hashlib
import os
from urllib.parse import unquote, urlsplit

import asyncpg
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

DEFAULT_TEST_DATABASE_URL = "postgresql://aftercare_dev:aftercare_dev_password@localhost:5432/aftercare_test"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def check_test_database_url(url: str) -> None:
    """Raise ValueError unless url is a plain local PostgreSQL URL for a *_test database."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # raises ValueError if malformed
    except ValueError as exc:
        raise ValueError("cannot parse the URL") from exc
    if parts.scheme not in ("postgresql", "postgres"):
        raise ValueError("scheme must be postgresql:// or postgres://")
    # A comma means several hosts; libpq would try them in turn. A second "@"
    # makes urlsplit (host after the last "@") and asyncpg (after the first)
    # disagree about which host this is.
    if "," in parts.netloc or parts.netloc.count("@") > 1 or host not in LOCAL_HOSTS:
        raise ValueError("host must be exactly one of localhost, 127.0.0.1 or ::1")
    # ?host=... or ?dbname=... would override the parts checked here.
    if "?" in url or "#" in url or parts.query or parts.fragment:
        raise ValueError("no query string or fragment allowed")
    name = unquote(parts.path.removeprefix("/"))
    if "/" in name or not name.endswith("_test"):
        raise ValueError("database name must end in _test")


TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", DEFAULT_TEST_DATABASE_URL)
try:
    check_test_database_url(TEST_DATABASE_URL)
except ValueError as exc:
    pytest.exit(
        f"Refusing to run: TEST_DATABASE_URL is not a safe test database ({exc}). "
        "Tests wipe every table, so it must be local and named *_test.",
        returncode=2,
    )

# Order matters: app.config reads DATABASE_URL when app.main is imported, and
# environment variables beat .env. Set it first, import the app second.
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
# ENVIRONMENT has no default. Tests must not run as production: it would demand
# real APNs settings and switch /docs off. Forced, not setdefault, so a stray
# ENVIRONMENT=production in the shell or .env can't change what the tests cover.
os.environ["ENVIRONMENT"] = "development"
# A developer's .env must not turn on real alert mail in tests. Environment
# variables beat .env, so an empty value here switches alerts off.
os.environ["ALERT_EMAILS"] = ""
# Hold and cleanup jobs start only when a test asks for them: a developer's .env
# must not decide what the tests cover.
os.environ["RUN_BACKGROUND_JOBS"] = "false"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


def sha256_hex(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


def push_token_for(device: str) -> str:
    """A push token that passes the format check for both platforms (64 lowercase hex)."""
    return sha256_hex(f"push-token:{device}")


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


async def _wipe() -> None:
    conn = await asyncpg.connect(TEST_DATABASE_URL)
    try:
        names = await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        if names:
            tables = ", ".join(_quote_ident(r["tablename"]) for r in names)
            await conn.execute(f"TRUNCATE {tables} CASCADE")
    finally:
        await conn.close()


def wipe_db():
    asyncio.run(_wipe())


def _psql_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "t" if value else "f"
    return str(value)


async def _sql(statement: str) -> str:
    conn = await asyncpg.connect(TEST_DATABASE_URL)
    try:
        prepared = await conn.prepare(statement)
        if not prepared.get_attributes():
            await conn.execute(statement)
            return ""
        rows = await prepared.fetch()
        return "\n".join("|".join(_psql_text(v) for v in row.values()) for row in rows)
    finally:
        await conn.close()


def sql(statement: str) -> str:
    """Run one statement on the test database; rows come back like `psql -t -A`."""
    return asyncio.run(_sql(statement)).strip()


@pytest.fixture(scope="session", autouse=True)
def migration_012():
    """Migrations 012 (v3 matching), 013 (hashed inbox ids), 014 (table names) and 015 (card alerts) on the guarded test
    database before any test.

    012 drops the old tables and names the old inbox_id column, so it runs only
    while inboxes has no inbox_id_hash column (and it refuses to run after 014).
    013, 014 and 015 are safe to run again.
    """
    from pathlib import Path

    folder = Path(__file__).resolve().parent.parent / "migrations"
    s012 = (folder / "012_matching.sql").read_text(encoding="utf-8")
    s013 = (folder / "013_inbox_id_hash.sql").read_text(encoding="utf-8")
    s014 = (folder / "014_table_names.sql").read_text(encoding="utf-8")
    s015 = (folder / "015_card_alerts.sql").read_text(encoding="utf-8")

    async def apply():
        conn = await asyncpg.connect(TEST_DATABASE_URL)
        try:
            hashed = await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('public.inboxes') "
                "AND attname = 'inbox_id_hash' AND attnum > 0 AND NOT attisdropped)"
            )
            if not hashed:
                await conn.execute(s012)
            await conn.execute(s013)
            await conn.execute(s014)
            await conn.execute(s015)
        finally:
            await conn.close()

    asyncio.run(apply())


@pytest.fixture(autouse=True)
def no_real_smtp(monkeypatch):
    """No test may open an SMTP connection. Tests that need mail install their own fake."""

    class Guard:
        def __init__(self, *args, **kwargs):
            raise AssertionError("tests must not open SMTP")

    monkeypatch.setattr("smtplib.SMTP", Guard)
    monkeypatch.setattr("smtplib.SMTP_SSL", Guard)


@pytest.fixture
def client():
    wipe_db()
    with TestClient(app) as test_client:
        yield test_client
    wipe_db()


@pytest.fixture
def sent(monkeypatch):
    """Capture wake-up pushes instead of calling APNs/FCM."""
    from app.services.push import PUSH_OK

    calls = []

    async def fake(push_token, platform, lang="en"):
        calls.append({"push_token": push_token, "platform": platform, "lang": lang})
        return PUSH_OK

    monkeypatch.setattr("app.services.v3_flow.send_push", fake)
    monkeypatch.setattr("app.services.wake_hold.send_push", fake)
    return calls


# --- v3 helpers: real HKDF and AES-GCM, deterministic ids from labels -----------


def hkdf(ikm: bytes, info: str, salt: bytes | None = None) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info.encode()).derive(ikm)


def raw_hash(hex_value: str) -> str:
    """What the server stores for a 64-hex secret: SHA-256 of the 32 raw bytes."""
    return hashlib.sha256(bytes.fromhex(hex_value)).hexdigest()


def device(name: str, platform: str = "ios", **extra) -> dict:
    return {
        "device_id": sha256_hex(f"device:{name}"),
        "device_credential": sha256_hex(f"credential:{name}"),
        "push_token": push_token_for(name),
        "platform": platform,
        **extra,
    }


def register(client, name: str, **extra) -> dict:
    body = device(name, **extra)
    response = client.post("/v3/devices", json=body)
    assert response.status_code == 200, response.text
    return body


def inbox_of(name: str) -> dict:
    return {"inbox_id": sha256_hex(f"inbox:{name}"), "inbox_secret": sha256_hex(f"inbox-secret:{name}")}


def create_inbox(client, name: str) -> dict:
    body = inbox_of(name)
    response = client.post("/v3/inboxes", json=body)
    assert response.status_code == 200, response.text
    return body


def card(label: str) -> dict:
    token = hashlib.sha256(f"card:{label}".encode()).digest()[:16]
    route = hkdf(token, "aftercare/v3/route")
    return {
        "token": token,
        "route_id": route.hex(),
        "match_key": hkdf(token, "aftercare/v3/match"),
        "msg_key": hkdf(token, "aftercare/v3/msg"),
        "route_bytes": route,
    }


def pickup_secret(c: dict, who: str) -> str:
    install = hashlib.sha256(f"install:{who}".encode()).digest()
    return hkdf(install, "aftercare/v3/pickup", c["route_bytes"]).hex()


def make_box(c: dict, device_id: str, inbox_id: str) -> str:
    plaintext = json.dumps({"device_id": device_id, "inbox_id": inbox_id}, separators=(",", ":")).encode()
    nonce = os.urandom(12)
    return base64.b64encode(nonce + AESGCM(c["match_key"]).encrypt(nonce, plaintext.ljust(256, b"\x00"), None)).decode()


def open_box(c: dict, box: str) -> dict:
    raw = base64.b64decode(box)
    return json.loads(AESGCM(c["match_key"]).decrypt(raw[:12], raw[12:], None).rstrip(b"\x00"))


def scan(client, c: dict, who: str, box: str | None = None):
    """POST /v3/cards for one phone. The default box is its own device and inbox."""
    box = box or make_box(c, device(who)["device_id"], inbox_of(who)["inbox_id"])
    return client.post("/v3/cards", json={"route_id": c["route_id"], "pickup_secret": pickup_secret(c, who), "box": box})


def card_call(client, path: str, c: dict, who: str, secret: str | None = None):
    return client.post(
        f"/v3/cards/{path}",
        json={"route_id": c["route_id"], "pickup_secret": secret or pickup_secret(c, who)},
    )


def pair(client, label: str, a: str = "alice", b: str = "bob", confirm: bool = True) -> dict:
    """Two phones register, scan one card, swap boxes and (by default) both confirm."""
    for who in (a, b):
        register(client, who)
        create_inbox(client, f"{who}:{label}")
    c = card(label)
    boxes = {w: make_box(c, device(w)["device_id"], inbox_of(f"{w}:{label}")["inbox_id"]) for w in (a, b)}
    assert scan(client, c, a, boxes[a]).json() == {"status": "waiting"}
    second = scan(client, c, b, boxes[b])
    assert second.json() == {"status": "paired", "box": boxes[a]}
    got = card_call(client, "pickup", c, a).json()
    assert got == {"box": boxes[b]}
    if confirm:
        assert card_call(client, "confirm", c, a).status_code == 200
        assert card_call(client, "confirm", c, b).status_code == 200
    return {"card": c, "boxes": boxes, "label": label, "a": a, "b": b}


def notify_body(deliveries: list[dict], campaign_id: str | None = None) -> dict:
    from uuid import uuid4

    return {"campaign_id": campaign_id or str(uuid4()), "deliveries": deliveries}


def delivery(device_name: str, inbox_name: str, label: str = "msg") -> dict:
    return {
        "device_id": device(device_name)["device_id"],
        "inbox_id": inbox_of(inbox_name)["inbox_id"],
        "payload": payload_for(label),
    }


def fetch(client, *inbox_names: str, **extra):
    return client.post("/v3/inbox", json={"inboxes": [inbox_of(n) for n in inbox_names], **extra})


def post_concurrently(client, path: str, bodies: list[dict]) -> list:
    """POST all bodies at the same time through the app's own event loop."""
    import httpx

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
            return await asyncio.gather(*(ac.post(path, json=b) for b in bodies))

    return client.portal.call(run)


def payload_for(label: str) -> str:
    """A valid 380-char Base64 value (284 bytes), unique and fixed per label."""
    import base64

    seed = hashlib.sha256(f"payload:{label}".encode()).digest()
    return base64.b64encode((seed * 9)[:284]).decode()


async def swap_token_async(name: str, new_token: str) -> None:
    """What a re-registration does to the row, from inside a running event loop (a fake push)."""
    conn = await asyncpg.connect(TEST_DATABASE_URL)
    try:
        await conn.execute(
            "UPDATE devices SET push_token = $2 WHERE device_id_hash = $1",
            raw_hash(device(name)["device_id"]), new_token,
        )
    finally:
        await conn.close()


def token_of(name: str) -> str:
    return sql(f"SELECT push_token FROM devices WHERE device_id_hash = '{raw_hash(device(name)['device_id'])}'")
