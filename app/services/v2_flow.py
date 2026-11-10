# app/services/v2_flow.py
#
# v2.1 logic behind app/routes/v2.py (docs/CRYPTO.md section 4).
#
# Rules for everything in here: never log a route id, slot secret or hash, seal
# key, sealed blob, payload or push token. Errors are fixed words, and a wrong
# secret and an unknown route take the same query and the same branch.
#
# Lock order: any path that locks several slot rows takes them in sorted
# route_id order (prove_cards does).
# Kinds: prove_cards(lock=True) and every UPDATE take FOR NO KEY UPDATE (NKU);
# notify's partner read takes FOR KEY SHARE (KS); DELETE takes FOR UPDATE (FU).
# NKU and KS do not conflict. FU conflicts with both.
# Forget: advisory locks (sorted) -> own rows NKU (sorted) -> per route, sorted:
# partner row NKU (clear its key_box), then own row FU (delete).
# Why no cycle:
# - Partner's notify holds the partner row and wants KS on ours. Our only lock that
#   conflicts with KS is the FU, taken only after we hold that route's partner row,
#   so the notify never holds something we wait for while waiting for us. Across
#   routes both sides go in sorted order.
# - Partner's confirm locks only our rows (sorted) and holds nothing else.
# - Our own confirm or reseal locks one side's rows (sorted), none of our other rows.
# - Another forget: the advisory locks serialize forgets sharing a route; forgets on
#   disjoint routes share no rows.
# - The TTL cleanup (app/cron.py) skips locked rows (SKIP LOCKED), so it never waits
#   on a slot a request holds.
# Clear before delete: deleting first would hold FU on our row while waiting for the
# partner row a notify holds, and that notify waits for KS on ours.
# Known exception (Postgres aborts one side after deadlock_timeout): one request set
# holding both slots of one card (a self-race).

import logging

import asyncpg
from fastapi import HTTPException

from app.services import breakers, stats, v2_retry
from app.services.push import PUSH_DEAD_TOKEN, PUSH_FAILED, PUSH_OK, send_push, wake_all
from app.services.sealing import SealError, open_sealed, slot_hash

logger = logging.getLogger(__name__)

MAX_SLOTS_PER_CARD = 2

# Send limits per sender slot. These numbers are a founders' decision, not a
# technical one: change them only after the founders have agreed.
SEND_LIMIT_PER_DAY = 2
SEND_LIMIT_PER_WINDOW = 4
SEND_WINDOW_DAYS = 30

# Reads the counters, resets the day or the window when it has rolled over, and
# refuses (no row) when a limit would be passed - all in one statement, so
# parallel requests on one slot cannot both slip under a limit.
_BUMP_SEND_COUNTERS = """
UPDATE slots SET
  sends_day = CURRENT_DATE,
  sends_day_count = CASE WHEN sends_day = CURRENT_DATE THEN sends_day_count + 1 ELSE 1 END,
  sends_window_start = CASE WHEN sends_window_start IS NULL OR sends_window_start <= CURRENT_DATE - $5::int
                            THEN CURRENT_DATE ELSE sends_window_start END,
  sends_window_count = CASE WHEN sends_window_start IS NULL OR sends_window_start <= CURRENT_DATE - $5::int
                            THEN 1 ELSE sends_window_count + 1 END
WHERE route_id = $1 AND n = $2
  AND (sends_day IS DISTINCT FROM CURRENT_DATE OR sends_day_count < $3::int)
  AND (sends_window_start IS NULL OR sends_window_start <= CURRENT_DATE - $5::int OR sends_window_count < $4::int)
RETURNING n
"""


class _Busy(Exception):
    """The global new-slot limit is reached."""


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
    try:
        async with conn.transaction():
            # Two scans of one card run one after the other.
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", body.route_id)

            # Re-scan of your own slot comes first, even on a burned card (as in v1).
            # created_date is left alone: a re-scan does not extend expiry.
            rescanned = await conn.fetchval(
                """
                UPDATE slots SET sealed_push = $3, dead_since = NULL,
                    key_box = CASE WHEN EXISTS (SELECT 1 FROM burned_routes WHERE route_id = $1)
                                   THEN NULL ELSE $4 END
                WHERE route_id = $1 AND slot_hash = $2
                RETURNING n
                """,
                body.route_id, hashed, body.sealed_push, body.key_box,
            )
            if rescanned is None:
                # A re-scan is not a new slot, so only a real join is counted. The unit is
                # reserved here and given back unless the INSERT succeeds.
                hour = breakers.new_slots.try_acquire()
                if hour is None:
                    raise _Busy
                try:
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
                                "INSERT INTO slots (route_id, n, slot_hash, sealed_push, key_box) "
                                "VALUES ($1, $2, $3, $4, $5)",
                                body.route_id, free_n, hashed, body.sealed_push, body.key_box,
                            )
                    except asyncpg.UniqueViolationError:
                        # Two different routes with one hash hold different advisory locks.
                        raise code_in_use() from None
                    joined = True
                    pairing = len(taken) == 1
                finally:
                    if not joined:
                        breakers.new_slots.release(hour)

    except _Busy:
        if breakers.new_slots.trip():
            await stats.bump(conn, stats.BREAKER_TRIPS)
        raise HTTPException(status_code=503, detail="busy") from None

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
            # A burned card's box could never be collected, so none is kept: a forget
            # either ran before this UPDATE (burn visible) or clears the box after we commit.
            await conn.execute(
                "UPDATE slots SET sealed_push = $3, dead_since = NULL, "
                "key_box = CASE WHEN EXISTS (SELECT 1 FROM burned_routes WHERE route_id = $1) "
                "THEN NULL ELSE COALESCE($4, key_box) END "
                "WHERE route_id = $1 AND n = $2",
                card.route_id, n, card.sealed_push, card.key_box,
            )


async def run_notify(conn: asyncpg.Connection, body) -> dict:
    sent = 0
    waiting = 0
    targets = []  # (route_id, partner n, sealed_push, seal_key) for partners not marked dead

    async with conn.transaction():
        claimed = await conn.fetchval(
            "INSERT INTO used_campaigns (campaign_id) VALUES ($1) ON CONFLICT DO NOTHING RETURNING campaign_id",
            body.campaign_id,
        )
        if claimed is None:
            raise HTTPException(status_code=409, detail="campaign_already_used")

        # Same order as prove_cards(lock=True): slot locks are taken by sorted route_id.
        for delivery in sorted(body.deliveries, key=lambda d: d.route_id):
            (n,) = await prove_cards(conn, [delivery], lock=True)
            allowed = await conn.fetchval(
                _BUMP_SEND_COUNTERS,
                delivery.route_id, n, SEND_LIMIT_PER_DAY, SEND_LIMIT_PER_WINDOW, SEND_WINDOW_DAYS,
            )
            if allowed is None:
                raise HTTPException(status_code=429, detail="send_limit")
            # KEY SHARE only blocks a delete: if the partner's forget is pending we wait
            # for it, and then see no partner instead of failing the insert below.
            partner = await conn.fetchrow(
                "SELECT n, sealed_push, dead_since FROM slots WHERE route_id = $1 AND n <> $2 FOR KEY SHARE",
                delivery.route_id, n,
            )
            if partner is None:
                waiting += 1
                continue
            await conn.execute(
                "INSERT INTO slot_mailbox (route_id, n, payload) VALUES ($1, $2, $3)",
                delivery.route_id, partner["n"], delivery.payload,
            )
            sent += 1
            if partner["dead_since"] is None:
                targets.append((delivery.route_id, partner["n"], partner["sealed_push"], delivery.seal_key))

    # Committed: every message is safe in its mailbox. Now wake the partners.
    # Keys and tokens live only in these local variables.
    openable = []  # (route_id, n, sealed_push)
    wake_targets = []
    failed = 0
    for route_id, n, sealed_push, seal_key in targets:
        try:
            platform, token, lang = open_sealed(seal_key, sealed_push)
        except SealError as exc:
            logger.warning("Seal failed: %s", type(exc).__name__)
            failed += 1
            continue
        openable.append((route_id, n, sealed_push))
        wake_targets.append((token, platform, lang))
    results = await wake_all(wake_targets, send=send_push)
    # A failed wake is retried from memory only (v2_retry): the token is never stored.
    dropped = 0
    for (route_id, n, sealed_push), (token, platform, lang), r in zip(
        openable, wake_targets, results, strict=True
    ):
        if r == PUSH_FAILED and not v2_retry.queue.add(route_id, n, sealed_push, token, platform, lang):
            # An inactive queue (no background jobs here) is not a drop worth counting.
            dropped += v2_retry.queue.active
    del wake_targets, targets

    ok = sum(1 for r in results if r == PUSH_OK)
    dead = [slot for slot, r in zip(openable, results, strict=True) if r == PUSH_DEAD_TOKEN]
    failed += len(results) - ok - len(dead)

    await stats.bump(conn, stats.PUSHES_OK, ok)
    await stats.bump(conn, stats.WAKE_RETRIES_DROPPED, dropped)
    await stats.bump(conn, stats.PUSHES_DEAD, len(dead))
    await stats.bump(conn, stats.PUSHES_FAILED, failed)
    for route_id, n, sealed_push in dead:
        # The sealed_push match keeps a concurrent reseal's fresh address from being marked dead.
        await conn.execute(
            "UPDATE slots SET dead_since = CURRENT_DATE "
            "WHERE route_id = $1 AND n = $2 AND sealed_push = $3 AND dead_since IS NULL",
            route_id, n, sealed_push,
        )
    await stats.bump(conn, stats.MESSAGES_SENT, sent)
    await stats.bump(conn, stats.DELIVERIES_NO_RECIPIENT, waiting)
    if sent > 0:
        await stats.bump(conn, stats.NOTIFY_TAPS)

    return {"status": "ok", "sent": sent, "waiting": waiting}


# Same cap as v1's inbox.
MAX_MESSAGES_PER_FETCH = 200


def _slot_arrays(cards, ns):
    return [c.route_id for c in cards], ns


async def fetch_inbox(conn: asyncpg.Connection, body) -> dict:
    ns = await prove_cards(conn, body.cards)
    routes, ns = _slot_arrays(body.cards, ns)
    # "Oldest first" is by day, then by random id: the tables store no finer time (invariant 2).
    rows = await conn.fetch(
        """
        SELECT m.id, m.payload FROM slot_mailbox m
        JOIN unnest($1::text[], $2::smallint[]) AS p(route_id, n)
          ON m.route_id = p.route_id AND m.n = p.n
        ORDER BY m.created_date, m.id
        LIMIT $3
        """,
        routes, ns, MAX_MESSAGES_PER_FETCH,
    )
    cards = []
    for card, n in zip(body.cards, ns):
        # The partner's box only: never the caller's own.
        partner = await conn.fetchrow(
            "SELECT key_box FROM slots WHERE route_id = $1 AND n <> $2", card.route_id, n
        )
        cards.append({
            "route_id": card.route_id,
            "connected": partner is not None,
            "partner_key_box": partner["key_box"] if partner is not None else None,
        })
    if body.first_open_today:
        await stats.bump(conn, stats.FIRST_OPEN_TODAY)
    if body.first_open_this_month:
        await stats.bump(conn, stats.FIRST_OPEN_THIS_MONTH)
    return {"notifications": [{"id": str(r["id"]), "enc": r["payload"]} for r in rows], "cards": cards}


async def confirm_messages(conn: asyncpg.Connection, body) -> dict:
    ns = await prove_cards(conn, body.cards)
    routes, ns = _slot_arrays(body.cards, ns)
    # Only rows of the proven slots, and only the listed ids.
    result = await conn.execute(
        """
        DELETE FROM slot_mailbox m USING unnest($1::text[], $2::smallint[]) AS p(route_id, n)
        WHERE m.route_id = p.route_id AND m.n = p.n AND m.id = ANY($3::uuid[])
        """,
        routes, ns, body.ids,
    )
    deleted = int(result.split()[-1])
    await stats.bump(conn, stats.MESSAGES_COLLECTED, deleted)
    return {"status": "ok", "deleted": deleted}


async def confirm_keys(conn: asyncpg.Connection, cards) -> None:
    """Delete the partner's key box on each proven card. Idempotent; returns no count.

    The caller's own rows are proved but not locked: the only rows locked here are
    the partners', in sorted route_id order. Locking the caller's row too would let
    two phones confirming one card each hold their own row and wait for the other's.
    """
    async with conn.transaction():
        ns = await prove_cards(conn, cards)
        for i in sorted(range(len(cards)), key=lambda i: cards[i].route_id):
            await conn.execute(
                "UPDATE slots SET key_box = NULL WHERE route_id = $1 AND n <> $2 AND key_box IS NOT NULL",
                cards[i].route_id, ns[i],
            )


async def forget_cards(conn: asyncpg.Connection, cards) -> None:
    async with conn.transaction():
        # Serialize with a concurrent join of the same card, which would otherwise
        # not see the burn yet and fill the freed slot. Sorted, like every lock here.
        for route_id in sorted(c.route_id for c in cards):
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", route_id)
        ns = await prove_cards(conn, cards, lock=True)
        for i in sorted(range(len(cards)), key=lambda i: cards[i].route_id):
            card, n = cards[i], ns[i]
            await conn.execute(
                "INSERT INTO burned_routes (route_id) VALUES ($1) ON CONFLICT DO NOTHING", card.route_id
            )
            # The box waiting for this phone can never be collected now. Clear it BEFORE the
            # delete (see Lock order). No "key_box IS NOT NULL" filter on purpose: the
            # statement must always lock the partner row, so it waits for a reseal in flight.
            await conn.execute(
                "UPDATE slots SET key_box = NULL WHERE route_id = $1 AND n <> $2", card.route_id, n
            )
            # The slot's mailbox goes with it (foreign key cascade). The partner's slot stays.
            await conn.execute("DELETE FROM slots WHERE route_id = $1 AND n = $2", card.route_id, n)
    await stats.bump(conn, stats.DELETE_REQUESTS)
