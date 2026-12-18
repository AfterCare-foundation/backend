# app/services/devices.py
#
# Device registration and "delete my data" (v3, docs/CRYPTO.md section 5).
#
# A device is a random id per install plus a secret credential. The server
# stores SHA-256 of both and the push address. No column links a device to an
# inbox, a card or another device (privacy invariant 2).
#
# Logging rule: never log ids, hashes, secrets, boxes, payloads or tokens.

import asyncpg
from fastapi import HTTPException

from app.hashes import hash_hex_secret
from app.services import breakers, stats


def device_mismatch() -> HTTPException:
    # One answer for an unknown device and a wrong credential.
    return HTTPException(status_code=403, detail="device_mismatch")


def unknown_inbox() -> HTTPException:
    return HTTPException(status_code=403, detail="unknown_inbox")


def busy() -> HTTPException:
    return HTTPException(status_code=503, detail="busy")


# lang is passed twice, raw: omitted means 'en' for a new device and "keep the
# stored value" for an existing one. EXCLUDED.lang would already hold the default.
_UPSERT = """
INSERT INTO devices (device_id_hash, credential_hash, push_token, platform, lang)
VALUES ($1, $2, $3, $4, COALESCE($5::text, 'en'))
ON CONFLICT (device_id_hash) DO UPDATE
    SET push_token = EXCLUDED.push_token,
        platform = EXCLUDED.platform,
        lang = COALESCE($5::text, devices.lang),
        last_seen = CURRENT_DATE
    WHERE devices.credential_hash = EXCLUDED.credential_hash
RETURNING (xmax = 0) AS inserted
"""

# Used while the new-device breaker is full: only an existing device may update.
_UPDATE_ONLY = """
UPDATE devices
SET push_token = $3, platform = $4, lang = COALESCE($5::text, lang), last_seen = CURRENT_DATE
WHERE device_id_hash = $1 AND credential_hash = $2
RETURNING 1
"""


async def register_device(conn: asyncpg.Connection, body) -> None:
    device_hash = hash_hex_secret(body.device_id)
    args = (device_hash, hash_hex_secret(body.device_credential), body.push_token, body.platform, body.lang)

    hour = breakers.new_slots.try_acquire()
    if hour is None:
        # Over the limit: an existing device can still update. A new device, and a
        # wrong credential, both get the same 503 (no oracle on whether it exists).
        if await conn.fetchval(_UPDATE_ONLY, *args) is not None:
            return
        if breakers.new_slots.trip():
            await stats.bump(conn, stats.BREAKER_TRIPS)
        raise busy()

    inserted = False
    try:
        row = await conn.fetchrow(_UPSERT, *args)
        if row is None:
            raise device_mismatch()
        inserted = row["inserted"]
    finally:
        if not inserted:
            breakers.new_slots.release(hour)
    if inserted:
        await stats.bump(conn, stats.DEVICES_NEW)


async def delete_device(conn: asyncpg.Connection, body) -> None:
    """Delete the device, the inboxes it proves (their messages cascade) and nothing else."""
    async with conn.transaction():
        found = await conn.fetchval(
            "SELECT 1 FROM devices WHERE device_id_hash = $1 AND credential_hash = $2 FOR UPDATE",
            hash_hex_secret(body.device_id),
            hash_hex_secret(body.device_credential),
        )
        if found is None:
            raise device_mismatch()
        id_hashes = [hash_hex_secret(i.inbox_id) for i in body.inboxes]
        hashes = [hash_hex_secret(i.inbox_secret) for i in body.inboxes]
        if id_hashes:
            proven = await prove_inboxes(conn, id_hashes, hashes)
            if proven != len(id_hashes):
                raise unknown_inbox()
            await conn.execute("DELETE FROM inboxes WHERE inbox_id_hash = ANY($1::char(64)[])", id_hashes)
        await conn.execute(
            "DELETE FROM devices WHERE device_id_hash = $1", hash_hex_secret(body.device_id)
        )
    await stats.bump(conn, stats.DELETE_REQUESTS)


async def delete_inboxes(conn: asyncpg.Connection, body) -> int:
    """Delete every listed inbox whose secret matches (its messages cascade). Returns how many went.

    No device credential: an inbox is linked to no device (invariant 2), and the
    inbox secret is the proof. A wrong secret and an unknown id both count 0 and
    give the same answer. A repeat after a lost response finds nothing left and
    answers 200 with 0, so "Delete my data" can be resumed.
    """
    result = await conn.execute(
        """
        DELETE FROM inboxes i
        USING unnest($1::char(64)[], $2::char(64)[]) AS t(id, h)
        WHERE i.inbox_id_hash = t.id AND i.secret_hash = t.h
        """,
        [hash_hex_secret(i.inbox_id) for i in body.inboxes],
        [hash_hex_secret(i.inbox_secret) for i in body.inboxes],
    )
    return int(result.split()[-1])


async def prove_inboxes(conn: asyncpg.Connection, id_hashes: list[str], secret_hashes: list[str]) -> int:
    """How many of these (inbox_id_hash, secret_hash) pairs exist. The comparison is in SQL."""
    return await conn.fetchval(
        """
        SELECT count(*) FROM inboxes i
        JOIN unnest($1::char(64)[], $2::char(64)[]) AS t(id, h)
          ON i.inbox_id_hash = t.id AND i.secret_hash = t.h
        """,
        id_hashes,
        secret_hashes,
    )


async def clear_dead_tokens(conn: asyncpg.Connection, pairs: list[tuple[str, str]]) -> None:
    """Blank the push token of each (device_id_hash, push_token) the provider reported dead.

    Compare-and-clear: a re-registration that stored a new token during the send is kept.
    A device with an empty token is skipped by every wake-up select until it registers again.
    """
    if not pairs:
        return
    await conn.executemany("UPDATE devices SET push_token = '' WHERE device_id_hash = $1 AND push_token = $2", pairs)
