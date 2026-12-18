# Notify pool hang (fixed in 5084ffb, 2026-12-18)

**Defect.** `POST /v3/notify` took its connection from `Depends(get_db)`.
FastAPI keeps such a connection until the background tasks have run, and the
wake-up task (`v3_flow.wake_devices`) takes a second connection from the same
pool (max 10). About ten notifies at once that each stored a message held every
connection while their wake-ups waited for one. All routes then hung until a
restart.

**Impact.** Availability only. No data was exposed and no invariant was broken.
Anyone who could create a few inboxes could have triggered it.

**Fix.** The notify route acquires its own connection and returns it before the
response, so the wake-up never waits on a connection its request holds.
Regression test: `test_more_concurrent_notifies_than_pool_connections_all_finish`
(twice the pool size, all must finish).

**Still open.** `get_db` and the other `pool.acquire()` calls have no timeout.
A timeout would turn any future starvation into a `503` instead of a hang.
