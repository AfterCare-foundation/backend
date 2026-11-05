# app/services/v2_retry.py
#
# Retries of failed v2 wake-up pushes (docs/CRYPTO.md section 4).
#
# Rules for everything in here: the same as v2_flow.py. Never log a route id,
# sealed blob, seal key or push token; log only counts and exception type names.
#
# The queue lives ONLY in memory, on purpose. The opened push token is exactly
# what v2 does not store, so it must never be written anywhere, and a restart
# loses the queue. That is acceptable: the message is safe in slot_mailbox and
# the app fetches it when opened.
#
# This module must not import v2_flow: v2_flow imports this module.

import asyncio
import logging
import time
from dataclasses import dataclass

import app.database as database
from app.services import alerts, stats
from app.services.push import PUSH_DEAD_TOKEN, PUSH_OK, send_push, wake_all

logger = logging.getLogger(__name__)

# Seconds before each retry: 1 min, 5 min, 15 min, 1 h, 3 h, 6 h, 12 h (about 22 h in all).
RETRY_DELAYS = (60, 300, 900, 3600, 10800, 21600, 43200)
MAX_ENTRIES = 10_000
TICK_SECONDS = 30
BATCH = 100  # most entries handled per tick


@dataclass(repr=False)
class Entry:
    route_id: str
    n: int
    sealed_push: str
    token: str
    platform: str
    lang: str
    attempt: int
    due_at: float

    def __repr__(self) -> str:
        # Never show the token (or anything else) in a stray repr.
        return f"Entry(attempt={self.attempt})"


class RetryQueue:
    def __init__(self, clock=time.monotonic, max_entries: int = MAX_ENTRIES):
        self.clock = clock
        self.max_entries = max_entries
        self.active = False
        self._entries: dict[tuple[str, int], Entry] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def add(self, route_id: str, n: int, sealed_push: str, token: str, platform: str, lang: str) -> bool:
        """False when inactive, or full and the slot is new (the caller counts the drop)."""
        if not self.active:
            return False
        key = (route_id, n)
        existing = self._entries.get(key)
        if existing is not None and existing.sealed_push == sealed_push:
            return True  # two failed notifies to one partner give one retry
        if existing is None and len(self._entries) >= self.max_entries:
            return False
        self._entries[key] = Entry(
            route_id, n, sealed_push, token, platform, lang, 0, self.clock() + RETRY_DELAYS[0]
        )
        return True

    def due(self, limit: int) -> list[Entry]:
        now = self.clock()
        result = []
        for entry in self._entries.values():
            if entry.due_at <= now:
                result.append(entry)
                if len(result) >= limit:
                    break
        return result

    def remove(self, entry: Entry) -> None:
        # Only this very entry: a replacement added during a tick survives.
        key = (entry.route_id, entry.n)
        if self._entries.get(key) is entry:
            del self._entries[key]

    def reschedule(self, entry: Entry) -> bool:
        """False (and the entry is removed) once the last backoff step is used."""
        entry.attempt += 1
        if entry.attempt >= len(RETRY_DELAYS):
            self.remove(entry)
            return False
        entry.due_at = self.clock() + RETRY_DELAYS[entry.attempt]
        return True

    def stop(self) -> None:
        self.active = False
        self._entries.clear()


# Always reach it as v2_retry.queue (never a from-import), so tests can swap it.
queue = RetryQueue()


async def process_due() -> None:
    q = queue
    entries = q.due(BATCH)
    if not entries:
        return

    async with database.pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT s.route_id, s.n, s.sealed_push FROM slots s
            JOIN unnest($1::text[], $2::smallint[], $3::text[]) AS p(route_id, n, sealed_push)
              ON s.route_id = p.route_id AND s.n = p.n AND s.sealed_push = p.sealed_push
            WHERE s.dead_since IS NULL
            """,
            [e.route_id for e in entries],
            [e.n for e in entries],
            [e.sealed_push for e in entries],
        )
    live = {(r["route_id"], r["n"], r["sealed_push"]) for r in rows}

    # Resealed, marked dead or forgotten: nothing to send.
    sendable = []
    for entry in entries:
        if (entry.route_id, entry.n, entry.sealed_push) in live:
            sendable.append(entry)
        else:
            q.remove(entry)
    if not sendable:
        return

    logger.info("Retrying %s v2 wake-up push(es)", len(sendable))
    # A reseal between the check above and this push still gets one push to the old
    # token; run_notify has the same window.
    results = await wake_all([(e.token, e.platform, e.lang) for e in sendable], send=send_push)

    ok = failed = given_up = 0
    dead = []
    for entry, result in zip(sendable, results, strict=True):
        if result == PUSH_OK:
            ok += 1
            q.remove(entry)
        elif result == PUSH_DEAD_TOKEN:
            q.remove(entry)
            dead.append((entry.route_id, entry.n, entry.sealed_push))
        else:
            failed += 1
            if not q.reschedule(entry):
                given_up += 1
    del results, sendable, entries

    async with database.pool.acquire() as conn:
        for route_id, n, sealed_push in dead:
            await conn.execute(
                "UPDATE slots SET dead_since = CURRENT_DATE "
                "WHERE route_id = $1 AND n = $2 AND sealed_push = $3 AND dead_since IS NULL",
                route_id, n, sealed_push,
            )
        await stats.bump(conn, stats.PUSHES_OK, ok)
        await stats.bump(conn, stats.PUSHES_DEAD, len(dead))
        await stats.bump(conn, stats.PUSHES_FAILED, failed)
        await stats.bump(conn, stats.WAKE_RETRIES_GIVEN_UP, given_up)


async def run_worker() -> None:
    while True:
        try:
            await process_due()
        except Exception as exc:
            logger.error("Job v2 wake retry failed: %s", type(exc).__name__)
            await alerts.job_failed("v2 wake retry", type(exc).__name__)
        await asyncio.sleep(TICK_SECONDS)
