# app/services/v2_flow.py
#
# v2.1 logic behind app/routes/v2.py (docs/CRYPTO.md section 4).
#
# Rules for everything in here: never log a route id, slot secret or hash, seal
# key, sealed blob, payload or push token. Errors are fixed words, and a wrong
# secret and an unknown route take the same query and the same branch.
#
# Lock order: any path that locks several slot rows takes them in sorted
# route_id order (prove_cards does), so two v2 requests cannot deadlock.

import asyncpg
from fastapi import HTTPException

from app.services import stats
from app.services.sealing import slot_hash

MAX_SLOTS_PER_CARD = 2


def unknown_card() -> HTTPException:
    return HTTPException(status_code=403, detail="unknown_card")


def code_in_use() -> HTTPException:
    return HTTPException(status_code=409, detail="code_in_use")


async def prove_cards(conn: asyncpg.Connection, cards, *, lock: bool = False) -> list[int]:
    """The slot number n of each card, in input order, or 403 unknown_card.

    One query per card: WHERE route_id AND slot_hash. With lock=True the row is
    locked (so a concurrent forget cannot delete it mid-request) and the cards are
    walked in sorted route_id order.
    """
    query = "SELECT n FROM slots WHERE route_id = $1 AND slot_hash = $2"
    if lock:
        query += " FOR NO KEY UPDATE"
    order = sorted(range(len(cards)), key=lambda i: cards[i].route_id) if lock else range(len(cards))
    result = [0] * len(cards)
    for i in order:
        n = await conn.fetchval(query, cards[i].route_id, slot_hash(cards[i].slot_secret))
        if n is None:
            raise unknown_card()
        result[i] = n
    return result


async def join_slot(conn: asyncpg.Connection, body) -> None:
    """Join or re-scan a card. Raises 409 code_in_use; returns normally on 200."""
    joined = False
    pairing = False
    hashed = slot_hash(body.slot_secret)
    async with conn.transaction():
        # Two scans of one card run one after the other.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", body.route_id)

        # Re-scan of your own slot comes first, even on a burned card (as in v1).
        # created_date is left alone: a re-scan does not extend expiry.
        rescanned = await conn.fetchval(
            """
            UPDATE slots SET sealed_push = $3, dead_since = NULL
            WHERE route_id = $1 AND slot_hash = $2
            RETURNING n
            """,
            body.route_id, hashed, body.sealed_push,
        )
        if rescanned is None:
            if await conn.fetchval("SELECT 1 FROM burned_routes WHERE route_id = $1", body.route_id):
                raise code_in_use()
            if await conn.fetchval("SELECT 1 FROM slots WHERE slot_hash = $1", hashed):
                raise code_in_use()  # the hash is on another route
            taken = {r["n"] for r in await conn.fetch("SELECT n FROM slots WHERE route_id = $1", body.route_id)}
            if len(taken) >= MAX_SLOTS_PER_CARD:
                raise code_in_use()
            free_n = 1 if 1 not in taken else 2
            try:
                async with conn.transaction():
                    await conn.execute(
                        "INSERT INTO slots (route_id, n, slot_hash, sealed_push) VALUES ($1, $2, $3, $4)",
                        body.route_id, free_n, hashed, body.sealed_push,
                    )
            except asyncpg.UniqueViolationError:
                # Two different routes with one hash hold different advisory locks.
                raise code_in_use() from None
            joined = True
            pairing = len(taken) == 1

    if joined:
        await stats.bump(conn, stats.SLOTS_JOINED)
    if pairing:
        await stats.bump(conn, stats.PAIRINGS_COMPLETED)
    if body.new_install:
        await stats.bump(conn, stats.NEW_INSTALLS)


async def reseal_cards(conn: asyncpg.Connection, cards) -> None:
    async with conn.transaction():
        ns = await prove_cards(conn, cards, lock=True)
        for card, n in zip(cards, ns):
            await conn.execute(
                "UPDATE slots SET sealed_push = $3, dead_since = NULL WHERE route_id = $1 AND n = $2",
                card.route_id, n, card.sealed_push,
            )
