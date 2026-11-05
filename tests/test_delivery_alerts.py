# Delivery alert emails (F4.9). SMTP is always faked: no test touches a network.

import asyncio
import logging
import smtplib
import ssl

import pytest

from app import cron
from app.config import settings
from app.services import alerts
from tests.conftest import sql

ONE = "founder.one@example.org"
TWO = "founder.two@example.org"


class FakeSMTP:
    """Stands in for smtplib.SMTP and SMTP_SSL. Class attributes steer and record."""

    constructed: list = []
    sent: list = []
    starttls_contexts: list = []
    logins: list = []
    offers_starttls = True
    fail_with: Exception | None = None

    def __init__(self, host, port, **kwargs):
        FakeSMTP.constructed.append((host, port, kwargs))

    def ehlo(self):
        return (250, b"ok")

    def has_extn(self, name):
        return FakeSMTP.offers_starttls

    def starttls(self, context=None):
        FakeSMTP.starttls_contexts.append(context)

    def login(self, user, password):
        FakeSMTP.logins.append((user, password))
        if FakeSMTP.fail_with:
            raise FakeSMTP.fail_with

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)
        return {}

    def quit(self):
        pass


def auth_error():
    return smtplib.SMTPAuthenticationError(535, b"5.7.8 " + ONE.encode() + b" REPLYMARKER")


@pytest.fixture(autouse=True)
def clean_alert_state():
    alerts._sent_today.clear()
    FakeSMTP.constructed, FakeSMTP.sent = [], []
    FakeSMTP.starttls_contexts, FakeSMTP.logins = [], []
    FakeSMTP.offers_starttls, FakeSMTP.fail_with = True, None
    yield
    alerts._sent_today.clear()


@pytest.fixture
def alerts_on(monkeypatch):
    for name, value in dict(
        alert_emails=f" {ONE} , {TWO} ",
        alert_from="alerts@example.org",
        smtp_host="smtp.invalid",
        smtp_port=465,
        smtp_username="user",
        smtp_password="PASSWORDMARKER",
    ).items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)


def seed(day_sql, **metrics):
    for metric, value in metrics.items():
        sql(f"INSERT INTO daily_stats (day, metric, value) VALUES ({day_sql}, '{metric}', {value})")


def yesterday(**metrics):
    seed("CURRENT_DATE - 1", **metrics)


def check(client):
    client.portal.call(alerts.check_delivery)


def marker(metric="alerts_sent_push_failures"):
    return sql(f"SELECT coalesce(sum(value), 0) FROM daily_stats WHERE day = CURRENT_DATE AND metric = '{metric}'")


def body(msg):
    return msg.get_content()


# --- recipients -------------------------------------------------------------

def test_one_message_reaches_both_trimmed_recipients(client, alerts_on):
    yesterday(pushes_failed=6, pushes_ok=19)
    check(client)
    assert len(FakeSMTP.sent) == 1
    msg = FakeSMTP.sent[0]
    assert msg["To"] == f"{ONE}, {TWO}"
    assert msg["Subject"] == "AfterCare: delivery alert (push failures)"
    assert "alerts.example.org" not in msg["Message-ID"]
    assert "example.org" in msg["Message-ID"]


def test_alerts_off_never_constructs_smtp(client, monkeypatch):
    monkeypatch.setattr(settings, "alert_emails", "")
    yesterday(pushes_failed=500, pushes_ok=0, breaker_trips=3)
    check(client)
    client.portal.call(alerts.job_failed, "x", "RuntimeError")
    assert FakeSMTP.constructed == []  # the guard would have raised, and nothing was built


# --- push failure rate --------------------------------------------------------

@pytest.mark.parametrize(
    "failed, ok, dead, expect",
    [
        (6, 19, 0, 1),     # 24 % of 25: over 20 %
        (5, 20, 0, 0),     # 20 % of 25: equal does not alert
        (3, 12, 0, 0),     # 15 pushes: under the minimum of 20
        (0, 20, 500, 0),   # dead tokens are not delivery failures
    ],
)
def test_failure_rate_threshold(client, alerts_on, failed, ok, dead, expect):
    yesterday(pushes_failed=failed, pushes_ok=ok, pushes_dead=dead)
    check(client)
    assert len(FakeSMTP.sent) == expect


def test_zero_failed_with_zero_total_is_quiet(client, alerts_on):
    check(client)
    assert FakeSMTP.sent == []


def test_todays_rows_are_ignored(client, alerts_on):
    seed("CURRENT_DATE", pushes_failed=6, pushes_ok=19, breaker_trips=2)
    check(client)
    assert FakeSMTP.sent == []


def test_body_has_counts_and_nothing_identifying(client, alerts_on):
    yesterday(pushes_failed=6, pushes_ok=19)
    check(client)
    text = body(FakeSMTP.sent[0])
    assert "6 of 25" in text and "24.0 %" in text and "APNs" in text
    for forbidden in (ONE, TWO, "smtp.invalid", "PASSWORDMARKER", "alerts@example.org"):
        assert forbidden not in text


# --- breaker ------------------------------------------------------------------

def test_breaker_trip_yesterday_alerts(client, alerts_on):
    yesterday(breaker_trips=1)
    check(client)
    assert len(FakeSMTP.sent) == 1
    assert FakeSMTP.sent[0]["Subject"] == "AfterCare: delivery alert (circuit breaker)"


def test_no_breaker_trip_no_alert(client, alerts_on):
    yesterday(breaker_trips=0)
    check(client)
    assert FakeSMTP.sent == []


# --- dedupe -------------------------------------------------------------------

def test_dedupe_by_database_marker_alone(client, alerts_on):
    yesterday(pushes_failed=6, pushes_ok=19)
    check(client)
    alerts._sent_today.clear()  # as after a restart: only daily_stats remembers
    check(client)
    assert len(FakeSMTP.sent) == 1
    assert marker() == "1"


def test_concurrent_calls_send_once(client, alerts_on):
    async def both():
        await asyncio.gather(alerts.job_failed("a", "E"), alerts.job_failed("a", "E"))

    client.portal.call(both)
    assert len(FakeSMTP.sent) == 1


def test_failed_send_sets_no_marker_and_next_run_retries(client, alerts_on):
    yesterday(pushes_failed=6, pushes_ok=19)
    FakeSMTP.fail_with = auth_error()
    check(client)
    assert len(FakeSMTP.constructed) == 1  # not retried through the database-down fallback
    assert FakeSMTP.sent == []
    assert marker() == "0"
    FakeSMTP.fail_with = None
    check(client)
    assert len(FakeSMTP.sent) == 1
    assert marker() == "1"


# --- job crash ----------------------------------------------------------------

def test_job_crash_sends_type_name_only(client, alerts_on, monkeypatch):
    async def boom():
        raise RuntimeError("SECRETMSG")

    monkeypatch.setattr(cron, "cleanup_expired_subscriptions", boom)
    client.portal.call(cron.run_job_once, "cleanup_expired_subscriptions", cron.cleanup_expired_subscriptions)
    assert len(FakeSMTP.sent) == 1
    text = body(FakeSMTP.sent[0])
    assert "RuntimeError" in text and "cleanup_expired_subscriptions" in text
    assert "SECRETMSG" not in text
    assert marker("alerts_sent_job_failed") == "1"


def test_database_down_sends_once_per_process(client, alerts_on, monkeypatch, caplog):
    class DownPool:
        def acquire(self, *args, **kwargs):
            raise ConnectionRefusedError("no")

    with monkeypatch.context() as m, caplog.at_level(logging.DEBUG):
        m.setattr(alerts.database, "pool", DownPool())  # undone before the app shuts down
        client.portal.call(alerts.job_failed, "dispatch_wakeups", "ConnectionRefusedError")
        client.portal.call(alerts.job_failed, "dispatch_wakeups", "ConnectionRefusedError")
    assert len(FakeSMTP.sent) == 1
    assert "dedupe unavailable: ConnectionRefusedError" in caplog.text


# --- TLS ----------------------------------------------------------------------

def test_implicit_tls_on_465(client, alerts_on):
    client.portal.call(alerts.job_failed, "x", "E")
    host, port, kwargs = FakeSMTP.constructed[0]
    assert (host, port) == ("smtp.invalid", 465)
    assert isinstance(kwargs["context"], ssl.SSLContext) and kwargs["timeout"] == 20
    assert FakeSMTP.logins == [("user", "PASSWORDMARKER")]


def test_starttls_used_on_other_ports(client, alerts_on, monkeypatch):
    monkeypatch.setattr(settings, "smtp_port", 587)
    client.portal.call(alerts.job_failed, "x", "E")
    assert len(FakeSMTP.sent) == 1
    assert isinstance(FakeSMTP.starttls_contexts[0], ssl.SSLContext)


def test_no_starttls_means_no_send(client, alerts_on, monkeypatch, caplog):
    monkeypatch.setattr(settings, "smtp_port", 587)
    FakeSMTP.offers_starttls = False
    with caplog.at_level(logging.DEBUG):
        client.portal.call(alerts.job_failed, "x", "E")
    assert FakeSMTP.sent == [] and FakeSMTP.logins == []
    assert "SMTPNotSupportedError" in caplog.text


# --- logs ---------------------------------------------------------------------

def test_logs_hold_no_address_password_or_reply(client, alerts_on, monkeypatch, caplog):
    class DownPool:
        def acquire(self, *args, **kwargs):
            raise ConnectionRefusedError("smtp.invalid " + ONE)

    with caplog.at_level(logging.DEBUG):
        yesterday(pushes_failed=6, pushes_ok=19)
        check(client)  # success
        alerts._sent_today.clear()
        sql("DELETE FROM daily_stats WHERE day = CURRENT_DATE")
        FakeSMTP.fail_with = auth_error()
        client.portal.call(alerts.job_failed, "x", "E")  # auth failure
        monkeypatch.setattr(settings, "smtp_port", 587)
        FakeSMTP.fail_with, FakeSMTP.offers_starttls = None, False
        client.portal.call(alerts.job_failed, "x", "E")  # no STARTTLS
        FakeSMTP.offers_starttls = True
        with monkeypatch.context() as m:
            m.setattr(alerts.database, "pool", DownPool())
            client.portal.call(alerts.job_failed, "x", "E")  # database down
    for forbidden in (ONE, TWO, "PASSWORDMARKER", "REPLYMARKER", "smtp.invalid"):
        assert forbidden not in caplog.text


def test_startup_state_lines(monkeypatch, caplog):
    with caplog.at_level(logging.INFO):
        alerts.log_startup_state()
    assert "Delivery alerts are off" in caplog.text

    caplog.clear()
    monkeypatch.setattr(settings, "alert_emails", ONE)
    monkeypatch.setattr(settings, "environment", "production")
    with caplog.at_level(logging.INFO):
        alerts.log_startup_state()
    assert "Delivery alerts have fewer than 2 recipients" in caplog.text
    assert ONE not in caplog.text
