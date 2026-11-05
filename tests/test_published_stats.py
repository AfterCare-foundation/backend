"""published_stats view (migration 010, privacy invariant 6): monthly totals of ended months, 5 or more."""

import asyncio
from pathlib import Path

import asyncpg
import pytest

from app.services import stats
from tests.conftest import TEST_DATABASE_URL, sql, wipe_db

MIGRATION = Path(__file__).resolve().parent.parent / "migrations" / "010_published_stats.sql"

SNAPSHOTS = {stats.ACTIVE_CODES, stats.ACTIVE_DEVICES, stats.WAITING_MESSAGES}
EVENTS = {
    stats.FIRST_OPEN_TODAY,
    stats.FIRST_OPEN_THIS_MONTH,
    stats.NEW_INSTALLS,
    stats.SLOTS_JOINED,
    stats.DEVICES_NEW,
    stats.CODES_JOINED,
    stats.PAIRINGS_COMPLETED,
    stats.NOTIFY_TAPS,
    stats.MESSAGES_SENT,
    stats.DELIVERIES_NO_RECIPIENT,
    stats.MESSAGES_COLLECTED,
    stats.MESSAGES_EXPIRED,
    stats.PUSHES_OK,
    stats.PUSHES_FAILED,
    stats.PUSHES_DEAD,
    stats.BREAKER_TRIPS,
    stats.SLOTS_EXPIRED,
    stats.WAKE_RETRIES_DROPPED,
    stats.WAKE_RETRIES_GIVEN_UP,
    stats.DELETE_REQUESTS,
    stats.SUBSCRIPTIONS_EXPIRED,
    stats.TOKENS_WIPED,
    stats.ALERTS_SENT_PUSH_FAILURES,
    stats.ALERTS_SENT_BREAKER,
    stats.ALERTS_SENT_JOB_FAILED,
}


async def _apply_migration():
    conn = await asyncpg.connect(TEST_DATABASE_URL)
    try:
        await conn.execute(MIGRATION.read_text(encoding="utf-8"))
    finally:
        await conn.close()


@pytest.fixture(autouse=True)
def view_and_clean_table():
    asyncio.run(_apply_migration())  # through the guarded TEST_DATABASE_URL only
    wipe_db()
    yield
    wipe_db()


def last_month(k=0):
    return f"((date_trunc('month', CURRENT_DATE::timestamp) - interval '1 month')::date + {k})"


def two_months_ago(k=0):
    return f"((date_trunc('month', CURRENT_DATE::timestamp) - interval '2 months')::date + {k})"


def put(day_expr, metric, value):
    sql(f"INSERT INTO daily_stats (day, metric, value) VALUES ({day_expr}, '{metric}', {value})")


def published():
    """{metric: value} for last month only."""
    rows = sql(
        "SELECT metric, value FROM published_stats "
        f"WHERE month = {last_month(0)} ORDER BY metric"
    )
    return dict(line.split("|") for line in rows.split("\n") if line)


def all_rows():
    return sql("SELECT month, metric, value FROM published_stats ORDER BY month, metric")


def test_every_metric_is_classified():
    found = {v for k, v in vars(stats).items() if k.isupper() and isinstance(v, str)}
    assert found == EVENTS | SNAPSHOTS, (
        "classify the new metric here, and add snapshot metrics to the view in 010"
    )


@pytest.mark.parametrize("metric", sorted(EVENTS | SNAPSHOTS))
def test_events_are_summed_and_snapshots_take_the_max(metric):
    put(last_month(0), metric, 3)
    put(last_month(1), metric, 7)
    expected = "7" if metric in SNAPSHOTS else "10"
    assert published() == {metric: expected}


def test_month_total_4_is_absent_and_5_is_present():
    put(last_month(0), "notify_taps", 4)
    put(last_month(0), "delete_requests", 5)
    assert published() == {"delete_requests": "5"}


def test_threshold_applies_to_the_month_total_not_the_days():
    for k in range(5):
        put(last_month(k), "notify_taps", 1)
    assert published() == {"notify_taps": "5"}


def test_current_month_never_appears():
    put("CURRENT_DATE", "notify_taps", 1000)
    put("date_trunc('month', CURRENT_DATE::timestamp)::date", "delete_requests", 1000)
    assert all_rows() == ""


def test_metrics_in_the_same_month_are_independent():
    put(last_month(0), "pushes_ok", 50)
    put(last_month(0), "pushes_failed", 2)
    assert published() == {"pushes_ok": "50"}


def test_months_do_not_merge():
    put(two_months_ago(0), "delete_requests", 3)
    put(last_month(0), "delete_requests", 3)
    assert all_rows() == ""


def test_columns_are_exactly_month_metric_value():
    cols = sql(
        "SELECT column_name || '|' || data_type FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'published_stats' "
        "ORDER BY ordinal_position"
    ).split("\n")
    assert cols == ["month|date", "metric|text", "value|bigint"]


def test_migration_runs_twice():
    put(last_month(0), "delete_requests", 6)
    asyncio.run(_apply_migration())
    assert published() == {"delete_requests": "6"}
