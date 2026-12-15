# Anonymous daily counts: right numbers, no identifiers, never breaks the app.

import json

from app.cron import cleanup_expired_subscriptions


def _stats() -> dict:
    rows = _sql("SELECT metric || '=' || value FROM daily_stats ORDER BY metric")
    return dict(line.split("=") for line in rows.splitlines() if line)


