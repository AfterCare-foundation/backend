# app/config.py

import os
from typing import Literal

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _is_plain_address(entry: str) -> bool:
    # Exactly one "@", no whitespace, comma, angle brackets, CR or LF (header injection).
    return entry.count("@") == 1 and not any(c.isspace() or c in ",<>" for c in entry)


def parse_alert_emails(raw: str) -> list[str]:
    """Split a comma-separated recipient list. The error never contains the value."""
    entries = [e.strip() for e in raw.split(",")]
    entries = [e for e in entries if e]
    if not all(_is_plain_address(e) for e in entries):
        raise ValueError("ALERT_EMAILS has an invalid address")
    return entries


class Settings(BaseSettings):
    # hide_input_in_errors: a startup error must never echo setting values
    # (database password, APNs private key). Errors name settings only.
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", hide_input_in_errors=True
    )

    database_url: str

    # No default on purpose: a forgotten or misspelled ENVIRONMENT stops startup
    # instead of silently running as development.
    # development → /docs and /openapi.json enabled. production → off, and the
    # push settings below are enforced at startup.
    environment: Literal["development", "production"]

    # When several app processes share one database, advisory locks make sure
    # only one process runs each job at a time. Set false on extra web workers if you add a
    # dedicated clock process later.
    run_background_jobs: bool = True

    apns_key_id: str = ""
    apns_key_file: str = "secrets/apns_key.p8"
    # Alternative to the file: the .p8 text itself (for hosts without secret files).
    apns_key: str = ""
    apns_team_id: str = ""
    apns_bundle_id: str = "eu.after-care.app"
    apns_production: bool = False

    fcm_service_account_file: str = "secrets/fcm_service_account.json"
    push_stub_mode: bool = True

    # How long a card, inbox, burned card and unseen device are kept. Cleanup deletes older ones.
    # Set from the partner look-back periods in the STI guidelines (up to 6 months
    # for chlamydia). Applies to existing rows too: expiry is created_date + this.
    subscription_ttl_days: int = 180

    # How long a notification waits in the recipient's mailbox for the app to fetch it.
    mailbox_ttl_days: int = 30

    # Global circuit breakers (per process, per clock hour). A server-wide guard,
    # not a fairness control: set far above real peak, since a trip stops everyone.
    # The founders tune them. Over the limit the route answers 503 busy.
    breaker_new_slots_per_hour: int = 1000
    # Every notify counts here, also one to an unknown inbox: each one writes a
    # campaign id. This guards the database against junk.
    breaker_notifies_per_hour: int = 50_000
    # Stored messages per hour. Only a message actually stored counts, so junk sent
    # to unknown or full inboxes does not use up real users' budget.
    breaker_messages_per_hour: int = 50_000
    # Unread messages one inbox may hold. Over this a delivery is dropped silently,
    # with the same 200 as an unknown inbox: a flood can only fill the inboxes it targets.
    inbox_max_messages: int = 50
    # Alerts one waiting card may hold (one per infection, so few are ever needed).
    # Over this an alert is dropped silently, like one to a full inbox.
    card_max_alerts: int = 10

    # Delivery alert emails to the founders. ALERT_EMAILS is comma-separated and
    # parsed by parse_alert_emails (pydantic would want JSON for a list). Empty = alerts off.
    alert_emails: str = ""
    # Bare address, no display name.
    alert_from: str = ""
    smtp_host: str = ""
    # 465 = implicit TLS; any other port must offer STARTTLS.
    smtp_port: int = 465
    smtp_username: str = ""
    smtp_password: str = ""
    # Alert when more than this share of yesterday's pushes failed...
    alert_failure_rate: float = 0.2
    # ...and there were at least this many pushes.
    alert_min_pushes: int = 20

    @model_validator(mode="after")
    def _alerts_must_be_complete(self):
        problems = []
        try:
            recipients = parse_alert_emails(self.alert_emails)
        except ValueError as exc:
            problems.append(str(exc))
            recipients = []
        if recipients:
            if not self.smtp_host.strip():
                problems.append("SMTP_HOST must be set")
            if not self.alert_from.strip():
                problems.append("ALERT_FROM must be set")
            elif not _is_plain_address(self.alert_from.strip()):
                problems.append("ALERT_FROM must be a bare address")
            if not 0 < self.alert_failure_rate < 1:
                problems.append("ALERT_FAILURE_RATE must be between 0 and 1")
            if self.alert_min_pushes < 1:
                problems.append("ALERT_MIN_PUSHES must be at least 1")
        if problems:
            raise ValueError("Incomplete delivery alert configuration: " + "; ".join(problems))
        return self

    @model_validator(mode="after")
    def _production_must_be_safe(self):
        if self.environment != "production":
            return self
        problems = []
        if self.push_stub_mode:
            problems.append("PUSH_STUB_MODE must be false")
        if not self.apns_production:
            problems.append("APNS_PRODUCTION must be true")
        if not self.apns_key_id.strip():
            problems.append("APNS_KEY_ID must be set")
        if not self.apns_team_id.strip():
            problems.append("APNS_TEAM_ID must be set")
        if not self.apns_key.strip() and not os.path.isfile(self.apns_key_file):
            problems.append("APNS_KEY must be set (or APNS_KEY_FILE must exist)")
        if problems:
            raise ValueError("Unsafe production configuration: " + "; ".join(problems))
        return self


settings = Settings()
