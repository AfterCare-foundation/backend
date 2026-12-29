# app/services/v3_flow.py
#
# v3 matching logic (docs/CRYPTO.md section 5): the card swap, inboxes, the
# sender-blind notify and the inbox fetch.
#
# Logging rule (CLAUDE.md, invariants 2 and 3): never log an id, hash, secret,
# box, payload or token. The only lines here carry counts or error type names.

import logging

import asyncpg
from fastapi import HTTPException

import app.database as database
from app.config import settings
from app.hashes import hash_hex_secret, sha256_bytes
from app.services import breakers, stats, wake_hold
from app.services.devices import busy, clear_dead_tokens, prove_inboxes, unknown_inbox
from app.services.push import PUSH_DEAD_TOKEN, PUSH_OK, send_push, wake_all

logger = logging.getLogger(__name__)

# Same cap as every fetch before it.
MAX_MESSAGES_PER_FETCH = 200


def unknown_card() -> HTTPException:
    return HTTPException(status_code=403, detail="unknown_card")


def code_in_use() -> HTTPException:
    # One answer for a full card, a burned card and a third scan.
    return HTTPException(status_code=409, detail="code_in_use")


class _Busy(Exception):
    pass


# --- inboxes ------------------------------------------------------------------


async def create_inbox(conn: asyncpg.Connection, body) -> None:
    hour = breakers.new_slots.try_acquire()
    if hour is None:
        if breakers.new_slots.trip():
            await stats.bump(conn, stats.BREAKER_TRIPS)
        raise busy()
    inserted = False
    try:
        # An existing id is never changed, and the answer is the same either way.
        inserted = (
            await conn.fetchval(
                "INSERT INTO inboxes (inbox_id_hash, secret_hash) VALUES ($1, $2) "
                "ON CONFLICT (inbox_id_hash) DO NOTHING RETURNING 1",
                hash_hex_secret(body.inbox_id),
                hash_hex_secret(body.inbox_secret),
            )
            is not None
        )
    finally:
        if not inserted:
            breakers.new_slots.release(hour)


async def _prove(conn, inboxes) -> None:
    id_hashes = [hash_hex_secret(i.inbox_id) for i in inboxes]
    proven = await prove_inboxes(conn, id_hashes, [hash_hex_secret(i.inbox_secret) for i in inboxes])
    if proven != len(id_hashes):
        raise unknown_inbox()


async def fetch_inbox(conn: asyncpg.Connection, body) -> dict:
    await _prove(conn, body.inboxes)
    # The table holds hashes only; the answer carries the id the phone sent (one-to-one: ids are unique).
    back = {hash_hex_secret(i.inbox_id): i.inbox_id for i in body.inboxes}
    # "Oldest first" is by day, then by random id: the tables store no finer time (invariant 2).
    rows = await conn.fetch(
        """
        SELECT id, inbox_id_hash, payload FROM inbox_messages
        WHERE inbox_id_hash = ANY($1::char(64)[])
        ORDER BY created_date, id
        LIMIT $2
        """,
        list(back),
        MAX_MESSAGES_PER_FETCH,
    )
    if body.first_open_today:
        await stats.bump(conn, stats.FIRST_OPEN_TODAY)
    if body.first_open_this_month:
        await stats.bump(conn, stats.FIRST_OPEN_THIS_MONTH)
    return {
        "messages": [{"id": str(r["id"]), "inbox_id": back[r["inbox_id_hash"]], "enc": r["payload"]} for r in rows]
    }


async def confirm_messages(conn: asyncpg.Connection, body) -> dict:
    await _prove(conn, body.inboxes)
    # Only rows of the proven inboxes, and only the listed ids.
    result = await conn.execute(
        "DELETE FROM inbox_messages WHERE id = ANY($1::uuid[]) AND inbox_id_hash = ANY($2::char(64)[])",
        body.ids,
        [hash_hex_secret(i.inbox_id) for i in body.inboxes],
    )
    deleted = int(result.split()[-1])
    await stats.bump(conn, stats.MESSAGES_COLLECTED, deleted)
    return {"status": "ok", "deleted": deleted}


# --- the card swap -------------------------------------------------------------


async def join_card(conn: asyncpg.Connection, body) -> dict:
    """First scan, re-scan or second scan of a card. See the plan for the order of the checks."""
    ph = hash_hex_secret(body.pickup_secret)
    reserved = None  # hour of a breaker unit, kept only when a row was written
    result = None
    exchanged = False
    joined = False
    try:
        async with conn.transaction():
            # Two scans of one card run one after the other.
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", body.route_id)
            row = await conn.fetchrow(
                "SELECT box_1, box_2, pickup_hash_1, pickup_hash_2 FROM cards_waiting WHERE route_id = $1",
                body.route_id,
            )

            if row is not None and ph in (row["pickup_hash_1"], row["pickup_hash_2"]):
                # A re-scan by one of the two holders. created_date is left alone: it does
                # not extend expiry.
                if ph == row["pickup_hash_1"] and row["pickup_hash_2"] is None:
                    await conn.execute("UPDATE cards_waiting SET box_1 = $2 WHERE route_id = $1", body.route_id, body.box)
                    return {"status": "waiting"}
                if ph == row["pickup_hash_1"]:
                    return {"status": "paired", "box": row["box_2"]}
                # The second phone may ask again after a lost answer: its alerts stay until it confirms.
                return await _with_alerts(conn, body.route_id, {"status": "paired", "box": row["box_1"]})

            route_hash = sha256_bytes(bytes.fromhex(body.route_id))
            if await conn.fetchval("SELECT 1 FROM cards_burned WHERE route_id_hash = $1", route_hash):
                raise code_in_use()
            if row is not None and row["pickup_hash_2"] is not None:
                raise code_in_use()

            reserved = breakers.new_slots.try_acquire()
            if reserved is None:
                raise _Busy
            if row is not None:
                await conn.execute(
                    "UPDATE cards_waiting SET box_2 = $2, pickup_hash_2 = $3 WHERE route_id = $1",
                    body.route_id, body.box, ph,
                )
                await conn.execute("INSERT INTO cards_burned (route_id_hash) VALUES ($1)", route_hash)
                exchanged = True
                result = await _with_alerts(conn, body.route_id, {"status": "paired", "box": row["box_1"]})
            else:
                await conn.execute(
                    "INSERT INTO cards_waiting (route_id, box_1, pickup_hash_1) VALUES ($1, $2, $3)",
                    body.route_id, body.box, ph,
                )
                joined = True
                result = {"status": "waiting"}
    except _Busy:
        if breakers.new_slots.trip():
            await stats.bump(conn, stats.BREAKER_TRIPS)
        raise busy() from None
    finally:
        if reserved is not None and not (exchanged or joined):
            breakers.new_slots.release(reserved)

    if joined or exchanged:
        await stats.bump(conn, stats.SLOTS_JOINED)
    if exchanged:
        await stats.bump(conn, stats.PAIRINGS_COMPLETED)
    return result


async def _with_alerts(conn, route_id: str, answer: dict) -> dict:
    """Adds the alerts the first phone left with the card. The key is absent when there are none."""
    rows = await conn.fetch("SELECT payload FROM card_alerts WHERE route_id = $1 ORDER BY id", route_id)
    return {**answer, "alerts": [r["payload"] for r in rows]} if rows else answer


async def leave_alert(conn: asyncpg.Connection, body) -> dict:
    """The first phone leaves a locked alert with a card its partner has not scanned yet.

    `left`: stored (or already stored by an earlier try, or dropped because the card is full).
    `scanned`: the partner was faster. Nothing is stored; the phone collects the partner's box
    and sends the alert to their inbox instead. No push here: the second scan hands it over.
    """
    hour = breakers.messages.try_acquire()
    if hour is None:
        if breakers.messages.trip():
            await stats.bump(conn, stats.BREAKER_TRIPS)
        raise busy()
    stored = False
    try:
        async with conn.transaction():
            # The lock join_card takes: an alert is either in the second scan's answer or refused.
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", body.route_id)
            row, _ = await _lock_card(conn, body)
            # A burned card with one holder left (the other withdrew) will never be scanned again.
            if row["pickup_hash_2"] is not None or await conn.fetchval(
                "SELECT 1 FROM cards_burned WHERE route_id_hash = $1", sha256_bytes(bytes.fromhex(body.route_id))
            ):
                return {"status": "scanned"}
            held = await conn.fetchval("SELECT count(*) FROM card_alerts WHERE route_id = $1", body.route_id)
            if held < settings.card_max_alerts:
                stored = await conn.fetchval(
                    "INSERT INTO card_alerts (route_id, payload) VALUES ($1, $2) ON CONFLICT DO NOTHING RETURNING true",
                    body.route_id, body.payload,
                ) is True
    finally:
        if not stored:
            breakers.messages.release(hour)
    if stored:
        await stats.bump(conn, stats.MESSAGES_SENT)
        await stats.bump(conn, stats.NOTIFY_TAPS)
    return {"status": "left"}


async def _lock_card(conn, body):
    """The card row, locked, and which slot (1 or 2) this pickup secret holds. 403 otherwise."""
    row = await conn.fetchrow(
        "SELECT box_1, box_2, pickup_hash_1, pickup_hash_2 FROM cards_waiting WHERE route_id = $1 FOR UPDATE",
        body.route_id,
    )
    ph = hash_hex_secret(body.pickup_secret)
    if row is None:
        raise unknown_card()
    if ph == row["pickup_hash_1"]:
        return row, 1
    if ph == row["pickup_hash_2"]:
        return row, 2
    raise unknown_card()


async def pickup_card(conn: asyncpg.Connection, body) -> dict:
    async with conn.transaction():
        row, k = await _lock_card(conn, body)
    return {"box": row["box_2"] if k == 1 else row["box_1"]}


async def confirm_card(conn: asyncpg.Connection, body) -> None:
    """Delete what this phone received; delete the row when both boxes are gone."""
    collected = 0
    async with conn.transaction():
        row, k = await _lock_card(conn, body)
        if k == 1 and row["pickup_hash_2"] is not None:
            await conn.execute("UPDATE cards_waiting SET box_2 = NULL WHERE route_id = $1", body.route_id)
        elif k == 2:
            await conn.execute("UPDATE cards_waiting SET box_1 = NULL WHERE route_id = $1", body.route_id)
            result = await conn.execute("DELETE FROM card_alerts WHERE route_id = $1", body.route_id)
            collected = int(result.split()[-1])
        await conn.execute(
            "DELETE FROM cards_waiting WHERE route_id = $1 "
            "AND pickup_hash_2 IS NOT NULL AND box_1 IS NULL AND box_2 IS NULL",
            body.route_id,
        )
    await stats.bump(conn, stats.MESSAGES_COLLECTED, collected)


async def withdraw_card(conn: asyncpg.Connection, body) -> None:
    """The phone takes its own box back ("Delete my data"). One card per request.

    The pickup secret is the proof; an unknown card and a wrong secret both give 403 unknown_card.
    - The partner has not scanned: the row is deleted. The card is not burned (it
      is burned only when a second phone scans), so the card can be used again.
    - The partner has scanned: only this phone's box and pickup hash go. The card
      stays burned (the second scan burned it) and is never reopened. The partner
      keeps its own box and pickup hash; a row left with no box is deleted.
    - Alerts left with the card go in every case: they are the first phone's to take
      back, and no use once the second phone is gone.
    """
    async with conn.transaction():
        # The same lock join_card takes, so a scan and a withdrawal of one card run one after the other.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", body.route_id)
        row, k = await _lock_card(conn, body)
        await conn.execute("DELETE FROM card_alerts WHERE route_id = $1", body.route_id)
        if k == 1 and row["pickup_hash_2"] is None:
            await conn.execute("DELETE FROM cards_waiting WHERE route_id = $1", body.route_id)
        elif k == 1:
            # pickup_hash_1 cannot be NULL, so the partner moves into slot 1.
            # Every right-hand side reads the old row.
            await conn.execute(
                "UPDATE cards_waiting SET box_1 = box_2, pickup_hash_1 = pickup_hash_2, "
                "box_2 = NULL, pickup_hash_2 = NULL WHERE route_id = $1",
                body.route_id,
            )
        else:
            await conn.execute(
                "UPDATE cards_waiting SET box_2 = NULL, pickup_hash_2 = NULL WHERE route_id = $1", body.route_id
            )
        await conn.execute(
            "DELETE FROM cards_waiting WHERE route_id = $1 AND box_1 IS NULL AND box_2 IS NULL", body.route_id
        )


# --- notify --------------------------------------------------------------------


class _MessagesFull(Exception):
    """Raised inside the notify transaction so the campaign claim rolls back."""


async def run_notify(conn: asyncpg.Connection, body) -> list[str]:
    """Claim the campaign, store the messages. Returns the device hashes to wake.

    No credential and no sender state: nothing here says who sent it (S2).

    Two breakers, counted differently: every notify takes a notify unit (each
    one writes a campaign id, junk included); only a message actually stored
    takes a message unit, so junk sent to unknown or full inboxes leaves real
    users' budget alone. A full inbox drops the delivery with the same 200.
    """
    n = len(body.deliveries)
    notify_hour = breakers.notifies.try_acquire()
    if notify_hour is None:
        if breakers.notifies.trip():
            await stats.bump(conn, stats.BREAKER_TRIPS)
        raise busy()

    accepted = False
    message_hours: list[int] = []
    stored = 0
    wake: dict[str, None] = {}
    try:
        async with conn.transaction():
            claimed = await conn.fetchval(
                "INSERT INTO campaigns_used (campaign_id) VALUES ($1) ON CONFLICT DO NOTHING RETURNING 1",
                body.campaign_id,
            )
            if claimed is None:
                raise HTTPException(status_code=409, detail="campaign_already_used")
            # Sorted by inbox hash, so two overlapping notifies lock in the same order.
            targets = sorted(((hash_hex_secret(d.inbox_id), d) for d in body.deliveries), key=lambda t: t[0])
            for inbox_hash, d in targets:
                # FOR NO KEY UPDATE: the inbox can't be deleted under the insert, and two
                # notifies to one inbox take turns, so the unread cap can't be raced past.
                if await conn.fetchval(
                    "SELECT 1 FROM inboxes WHERE inbox_id_hash = $1 FOR NO KEY UPDATE", inbox_hash
                ) is None:
                    continue  # silently dropped: the answer is the same
                unread = await conn.fetchval(
                    "SELECT count(*) FROM inbox_messages WHERE inbox_id_hash = $1", inbox_hash
                )
                if unread >= settings.inbox_max_messages:
                    continue  # full: silently dropped, the same answer as an unknown inbox
                hour = breakers.messages.try_acquire()
                if hour is None:
                    raise _MessagesFull()
                message_hours.append(hour)
                await conn.execute(
                    "INSERT INTO inbox_messages (inbox_id_hash, payload) VALUES ($1, $2)", inbox_hash, d.payload
                )
                stored += 1
                wake[hash_hex_secret(d.device_id)] = None
        accepted = True
    except _MessagesFull:
        if breakers.messages.trip():
            await stats.bump(conn, stats.BREAKER_TRIPS)
        raise busy() from None
    finally:
        if not accepted:
            breakers.notifies.release(notify_hour)
            for hour in message_hours:
                breakers.messages.release(hour)

    await stats.bump(conn, stats.MESSAGES_SENT, stored)
    await stats.bump(conn, stats.DELIVERIES_NO_RECIPIENT, n - stored)
    if stored > 0:
        await stats.bump(conn, stats.NOTIFY_TAPS)
    return list(wake)


async def wake_devices(device_hashes: list[str]) -> None:
    """Wake each phone once, after the response is sent (so timing shows nothing).

    A device that isn't registered, or whose push fails, is only counted: there
    is no retry queue, and the message waits in the inbox either way. A phone over
    the recipient hold is skipped (app/services/wake_hold.py).
    """
    try:
        async with database.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT device_id_hash, push_token, platform, lang FROM devices "
                "WHERE device_id_hash = ANY($1::char(64)[]) AND push_token <> ''",
                device_hashes,
            )
            # The recipient hold (in memory only): a phone over its limit is skipped here and
            # woken later with the rest of its held wake-ups. Only registered devices are counted.
            admitted = [r for r in rows if wake_hold.tracker.admit(r["device_id_hash"])]
            results = await wake_all([(r["push_token"], r["platform"], r["lang"]) for r in admitted], send=send_push)
            ok = sum(1 for r in results if r == PUSH_OK)
            dead = sum(1 for r in results if r == PUSH_DEAD_TOKEN)
            await stats.bump(conn, stats.PUSHES_OK, ok)
            await stats.bump(conn, stats.PUSHES_DEAD, dead)
            await stats.bump(conn, stats.PUSHES_FAILED, len(results) - ok - dead)
            await clear_dead_tokens(
                conn, [(r["device_id_hash"], r["push_token"]) for r, res in zip(admitted, results) if res == PUSH_DEAD_TOKEN]
            )
    except Exception as exc:
        logger.error("Wake-up failed: %s", type(exc).__name__)
