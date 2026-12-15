# app/services/wake_hold.py
#
# The recipient hold: more than 5 wake-up pushes for one phone in a rolling 24
# hours are held for 1 hour and sent as ONE push. The messages themselves are
# stored at once either way; only the buzz waits.
#
# This is a founders' decision and it bends the letter of privacy invariant 2
# (a count per recipient) on purpose. The count lives in process memory only:
# no table, no log line, no metric, gone on restart. A database copy shows
# nothing of it. On a graceful stop the app sends every held push before it
# exits (see app/main.py lifespan), so a deploy loses no buzz.
#
# There is no logger in this module on purpose: a log line would show that a
# hold happened, and when. The push code logs only its own generic lines.
#
# With more than one app container, each counts separately.

import asyncio
import time
from collections import deque

import app.database as database
from app.services import stats
from app.services.devices import clear_dead_tokens
from app.services.push import PUSH_DEAD_TOKEN, PUSH_OK, send_push, wake_all

# Founders' numbers.
LIMIT = 5  # wake-ups per phone that go out normally ...
WINDOW = 24 * 60 * 60  # ... in this many seconds, then hold
HOLD = 60 * 60  # seconds a held push waits
WORKER_TICK_SECONDS = 30
MAX_DEVICES = 10_000


class WakeHold:
    def __init__(self, clock=time.monotonic, max_devices: int = MAX_DEVICES):
        self.clock = clock
        self.max_devices = max_devices
        self.active = False
        # Keyed by device_id_hash. Times of the last LIMIT wake-ups that went out.
        self._recent: dict[str, deque] = {}
        # device_id_hash -> time its one held push is due.
        self._held: dict[str, float] = {}

    def __repr__(self) -> str:
        return "WakeHold()"  # never the keys or counts

    def admit(self, key: str) -> bool:
        """True: send this wake-up now. False: it is held and goes out later with the rest.

        No await in here, so on one event loop the count can't be raced.
        """
        if not self.active:
            return True
        if key in self._held:
            return False
        now = self.clock()
        recent = self._recent.get(key)
        if recent is None:
            if len(self._recent) >= self.max_devices:
                self._prune(now)
                if len(self._recent) >= self.max_devices:
                    # Full: this phone goes untracked. A full map weakens the hold; it
                    # never fails a request and never evicts a held entry.
                    return True
            recent = self._recent[key] = deque(maxlen=LIMIT)
        if len(recent) == LIMIT and now - recent[0] < WINDOW:
            self._held[key] = now + HOLD
            return False
        recent.append(now)
        return True

    def _prune(self, now: float) -> None:
        stale = [
            k for k, recent in self._recent.items()
            if k not in self._held and (not recent or now - recent[-1] >= WINDOW)
        ]
        for k in stale:
            del self._recent[k]

    def due(self) -> list[str]:
        now = self.clock()
        return [k for k, at in self._held.items() if at <= now]

    def take(self, keys) -> list[str]:
        """Remove these keys from the hold and return the ones that were held.

        No await in here. Once taken, a new wake-up for the phone is judged afresh
        by admit() instead of being swallowed by a hold that is already being sent.
        """
        return [k for k in keys if self._held.pop(k, None) is not None]

    def mark_sent(self, keys) -> None:
        now = self.clock()
        for k in keys:
            self._recent.setdefault(k, deque(maxlen=LIMIT)).append(now)

    def restore(self, keys) -> None:
        """Put taken keys back as due now, so the worker retries them. A newer hold stays."""
        now = self.clock()
        for k in keys:
            self._held[k] = min(self._held.get(k, now), now)

    def drain(self) -> list[str]:
        return list(self._held)

    def clear(self) -> None:
        self._recent.clear()
        self._held.clear()


tracker = WakeHold()


async def send_held(keys: list[str]) -> None:
    """Send one push to each held phone, then forget the hold.

    A device deleted meanwhile gets nothing. Only the usual PUSHES_* counters are
    bumped: no hold metric. The keys leave the hold before the first await, so a
    wake-up that arrives mid-send starts a new hold instead of vanishing. On any
    error or cancel they go back into the hold: a retry can buzz twice, never
    lose a buzz.
    """
    keys = tracker.take(list(keys))
    if not keys:
        return
    try:
        async with database.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT device_id_hash, push_token, platform, lang FROM devices3 "
                "WHERE device_id_hash = ANY($1::char(64)[]) AND push_token <> ''",
                keys,
            )
            results = await wake_all([(r["push_token"], r["platform"], r["lang"]) for r in rows], send=send_push)
            ok = sum(1 for r in results if r == PUSH_OK)
            dead = sum(1 for r in results if r == PUSH_DEAD_TOKEN)
            await stats.bump(conn, stats.PUSHES_OK, ok)
            await stats.bump(conn, stats.PUSHES_DEAD, dead)
            await stats.bump(conn, stats.PUSHES_FAILED, len(results) - ok - dead)
            await clear_dead_tokens(
                conn, [(r["device_id_hash"], r["push_token"]) for r, res in zip(rows, results) if res == PUSH_DEAD_TOKEN]
            )
    except BaseException:
        tracker.restore(keys)
        raise
    tracker.mark_sent(keys)


async def run_worker() -> None:
    while True:
        await asyncio.sleep(WORKER_TICK_SECONDS)
        due = tracker.due()
        if due:
            try:
                await send_held(due)
            except Exception:
                pass  # kept held: the next tick tries again. Nothing is logged (see the header).
