# app/services/alerts.py
#
# Delivery alert emails to the founders (F4.9).
#
# Privacy invariant 3: no log line here carries an email address, a credential,
# an SMTP server reply or an exception message. SMTP errors echo addresses and
# TLS errors echo hostnames, so only counts and type(exc).__name__ are logged;
# never logger.exception, exc_info or set_debuglevel (it prints the dialogue).
#
# The mail holds counts and dates only. Sent over TLS only, never in plain text.
# At most one mail per kind per UTC day: the send is recorded as a daily_stats
# counter (the marker), read under a per-kind advisory lock so two processes
# cannot both send. The database clock is UTC (init_db sets TimeZone=UTC), so
# CURRENT_DATE matches the UTC date used for the in-memory note below.

import asyncio
import logging
import smtplib
import ssl
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

import app.database as database
from app.config import parse_alert_emails, settings
from app.services import stats

logger = logging.getLogger(__name__)

SMTP_TIMEOUT_SECONDS = 20
DB_ACQUIRE_TIMEOUT_SECONDS = 10
LOCK_WAIT = "60s"

# kind -> (subject label, marker metric, advisory lock key).
# 87001 and 87002 are cron.LOCK_DISPATCH and cron.LOCK_CLEANUP.
KINDS = {
    "push_failures": ("push failures", stats.ALERTS_SENT_PUSH_FAILURES, 87003),
    "breaker": ("circuit breaker", stats.ALERTS_SENT_BREAKER, 87004),
    "job_failed": ("job failed", stats.ALERTS_SENT_JOB_FAILED, 87005),
}

# kind -> UTC day it was last sent by this process. Covers a database outage
# (the likeliest cause of a job crash), when the marker cannot be read.
_sent_today: dict[str, date] = {}


def _recipients() -> list[str]:
    try:
        return parse_alert_emails(settings.alert_emails)
    except ValueError:
        return []


def _today() -> date:
    return datetime.now(timezone.utc).date()


def _build_message(kind: str, lines: list[str]) -> EmailMessage:
    label = KINDS[kind][0]
    msg = EmailMessage()
    msg["Subject"] = f"AfterCare: delivery alert ({label})"
    msg["From"] = settings.alert_from
    msg["To"] = ", ".join(_recipients())
    msg["Date"] = formatdate(usegmt=True)
    # Explicit domain: the default would put this machine's hostname in a header.
    msg["Message-ID"] = make_msgid(domain=settings.alert_from.rsplit("@", 1)[-1])
    msg.set_content(
        "\n".join(lines)
        + "\n\nWhat to check: the APNs key and its expiry, the FCM credentials, "
        "and the Scalingo logs.\n"
    )
    return msg


def _send_blocking(msg: EmailMessage) -> int:
    """Send over TLS. Runs in a thread. Returns how many recipients the server refused."""
    ctx = ssl.create_default_context()
    host, port = settings.smtp_host, settings.smtp_port
    if port == 465:
        smtp = smtplib.SMTP_SSL(host, port, context=ctx, timeout=SMTP_TIMEOUT_SECONDS)
    else:
        smtp = smtplib.SMTP(host, port, timeout=SMTP_TIMEOUT_SECONDS)
    try:
        if port != 465:
            smtp.ehlo()
            if not smtp.has_extn("starttls"):
                raise smtplib.SMTPNotSupportedError("STARTTLS not offered")
            smtp.starttls(context=ctx)
            smtp.ehlo()
        if settings.smtp_username:
            smtp.login(settings.smtp_username, settings.smtp_password)
        refused = smtp.send_message(msg)
        return len(refused)
    finally:
        try:
            smtp.quit()
        except Exception:
            pass


async def _attempt(msg: EmailMessage) -> bool:
    """One send. Logs the type name on failure. True when the mail went out."""
    try:
        refused = await asyncio.to_thread(_send_blocking, msg)
    except Exception as exc:
        logger.error("Delivery alert failed: %s", type(exc).__name__)
        return False
    if refused > 0:
        logger.warning("Delivery alert: %s recipient(s) refused", refused)
    return True


async def send_once(kind: str, lines: list[str]) -> None:
    """Send this kind of alert unless it already went out today. Never raises."""
    try:
        await _send_once(kind, lines)
    except Exception as exc:
        logger.error("Delivery alert failed: %s", type(exc).__name__)


async def _send_once(kind: str, lines: list[str]) -> None:
    if not _recipients():
        return
    today = _today()
    if _sent_today.get(kind) == today:
        return
    _, metric, key = KINDS[kind]
    msg = _build_message(kind, lines)

    db_answered = False
    try:
        # Phase 1, the database: acquire, lock, read the marker. Only an error
        # before the marker is read counts as "database unavailable".
        async with database.pool.acquire(timeout=DB_ACQUIRE_TIMEOUT_SECONDS) as conn:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL lock_timeout = '{LOCK_WAIT}'")
                await conn.execute("SELECT pg_advisory_xact_lock($1)", key)
                marked = await conn.fetchval(
                    "SELECT value FROM daily_stats WHERE day = CURRENT_DATE AND metric = $1",
                    metric,
                )
                db_answered = True
                if marked:
                    _sent_today[kind] = today
                    return
                # Phase 2, the send. A failed send leaves no marker, so the next run retries.
                if not await _attempt(msg):
                    return
                _sent_today[kind] = today
                await stats.bump(conn, metric)
        return
    except Exception as exc:
        if db_answered:
            # Past the marker read: the mail may already be out. Never send twice.
            logger.error("Delivery alert bookkeeping failed: %s", type(exc).__name__)
            return
        logger.warning("Delivery alert dedupe unavailable: %s", type(exc).__name__)

    # No-database fallback: the in-memory note is the only dedupe.
    if await _attempt(msg):
        _sent_today[kind] = today


async def check_delivery() -> None:
    """Look at yesterday (UTC, the last complete day) and alert. Never raises."""
    if not _recipients():
        return
    try:
        async with database.pool.acquire(timeout=DB_ACQUIRE_TIMEOUT_SECONDS) as conn:
            rows = await conn.fetch(
                "SELECT metric, value FROM daily_stats "
                "WHERE day = CURRENT_DATE - 1 AND metric = ANY($1::text[])",
                [stats.PUSHES_OK, stats.PUSHES_FAILED, stats.BREAKER_TRIPS],
            )
    except Exception as exc:
        logger.error("Delivery check failed: %s", type(exc).__name__)
        return
    counts = {r["metric"]: int(r["value"]) for r in rows}
    day = (_today() - timedelta(days=1)).isoformat()

    # pushes_dead is a token the provider says is gone, not a delivery fault: left out.
    failed = counts.get(stats.PUSHES_FAILED, 0)
    total = counts.get(stats.PUSHES_OK, 0) + failed
    if total >= settings.alert_min_pushes and failed / total > settings.alert_failure_rate:
        await send_once(
            "push_failures",
            [
                f"Date (UTC): {day}",
                f"Failed pushes: {failed} of {total} ({100 * failed / total:.1f} %)",
                f"Threshold: more than {settings.alert_failure_rate * 100:.1f} % "
                f"with at least {settings.alert_min_pushes} pushes",
            ],
        )

    trips = counts.get(stats.BREAKER_TRIPS, 0)
    if trips > 0:
        await send_once(
            "breaker",
            [f"Date (UTC): {day}", f"Circuit breaker trips: {trips}", "Threshold: any trip"],
        )


async def job_failed(name: str, type_name: str) -> None:
    """A background job crashed. The first crash of the UTC day is mailed."""
    await send_once(
        "job_failed",
        [f"Date (UTC): {_today().isoformat()}", f"Job {name} failed: {type_name}"],
    )


def log_startup_state() -> None:
    recipients = _recipients()
    if not recipients:
        logger.info("Delivery alerts are off")
        return
    logger.info("Delivery alerts are on for %s recipient(s)", len(recipients))
    if settings.environment == "production" and len(recipients) < 2:
        logger.warning("Delivery alerts have fewer than 2 recipients")
