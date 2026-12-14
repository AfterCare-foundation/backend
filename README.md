# AfterCare backend

Anonymous STI exposure notification for [AfterCare](https://after-care.eu/). People connect with a tearable paper card or via a generated QR code; later, if someone tests positive, they can warn those connections without names, numbers, or an account.

This repo is the **notification server** (Python / FastAPI / PostgreSQL). It is open source under [AGPL-3.0](LICENSE).

**Status:** club (paper card) flow only. In development. Not production-ready.

Found a security problem? See [SECURITY.md](SECURITY.md).

Sauna wristband pairing, CAPTCHA, and anomaly detection are not in this codebase yet.

---

## What the server stores

| Stored                                                                                                                                                  | Not stored                                                           |
| ------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------- |
| `SHA-256` of the card token                                                                                                                             | Raw QR token                                                         |
| `SHA-256` of the device credential                                                                                                                      | Names, email, phone, location                                        |
| Hashed push ID + the real push token (Apple/Google need it to deliver)                                                                                  | IP addresses                                                         |
| UTC **date** a card was scanned (`created_date`)                                                                                                        | Encounter time                                                       |
| Per Notify tap: `campaign_id`, sender device hash and the exact time, for rate limits (30 days)                                                         | Which contacts a campaign reached                                    |
| Each notification's encrypted bytes, filed under the **recipient device** with a date only, until the app collects it or `MAILBOX_TTL_DAYS` (30) pass   | Plaintext STI type, the card hash or the sender of a waiting message |
| Anonymous **daily counts** for reporting (`daily_stats`: a date, a metric name and a number, e.g. `pairings_completed`), kept after the 180-day cleanup | Anything that identifies a device, card, person, STI type or place   |

A subscription whose push token Apple or Google report as dead (app uninstalled, token replaced) is marked, and the **token is erased after 30 days** (`DEAD_TOKEN_GRACE_DAYS`) unless the app sends a fresh one first (`/update-push-id` or a re-scan). The subscription itself stays until its normal 180-day end, so a returning device moves back with `/update-push-id`, keeps its original date, and needs no re-join. The code stays occupied meanwhile, so nobody else can take the slot. Waiting messages do not depend on the token: they stay in the mailbox either way.

Subscriptions expire after **180 days** (`SUBSCRIPTION_TTL_DAYS`) and are deleted automatically. The clock starts at the first scan and a re-scan does not extend it. The value is a single setting, so it is easy to change; a change applies to existing rows too, because expiry is `created_date` plus this number.

**Usage statistics.** Counters are bumped as things happen (new devices, codes joined, pairings completed, Notify taps, messages sent and collected, pushes ok/failed/dead, delete requests, expiries) and the daily cleanup job also records snapshots (active codes, active devices, waiting messages). **Publish only from the `published_stats` view; the raw table is for the team.** To publish, run `SELECT * FROM published_stats ORDER BY month, metric;`. The view shows only months that have ended, sums event metrics, takes the month's `MAX` for the three snapshot metrics, and leaves out any value below 5 (left out, not shown as 0). It is monthly only: publishing weeks as well would let a left-out value be recovered by subtraction (month total minus the published weeks), so weekly numbers would need a separate decision. For internal use only, the raw monthly totals: `SELECT date_trunc('month', day) AS month, metric, SUM(value) FROM daily_stats GROUP BY 1, 2 ORDER BY 1, 2;` (use `MAX(value)` for the three snapshot metrics instead of `SUM`). A failure in counting is logged and never affects a request.

The infection name (gonorrhoea, syphilis, HIV, Mpox, HPV, …) is chosen in the **app** at notify time. The card is not tied to an STI. The phone should encrypt that choice; the lock-screen text is always generic and the push carries **no ciphertext** (the app fetches its messages itself): _You have a new message. Open the app to read it._

Each card has its own token, so the app encrypts the STI type **once per contact**. Hashing and AES-GCM details: [docs/CRYPTO.md](docs/CRYPTO.md).

---

## How a card becomes a notification

1. Both people scan their half → `POST /subscribe` (same token hash on both phones).
2. Later, one person taps Notify → `POST /notify` (must already be subscribed to that token).
3. The sender is excluded from the recipient list.
4. Every notification is stored **immediately** in the recipient's mailbox, and the recipient's phone is woken with a generic push (APNs/FCM). There is no scheduling.
5. The app opens, calls `POST /inbox`, decrypts what it finds, then calls `POST /inbox/confirm` so the server deletes those messages. Fetching alone deletes nothing, so a crash cannot lose a message. Messages nobody collects are deleted after `MAILBOX_TTL_DAYS` (30).
6. If the wake-up push fails, the message is still safe in the mailbox. The background job retries the push every 15 minutes for about a day, and never calls a token the provider reported dead. The app never retries.

### Notify rules

- A code the sender is not subscribed to is skipped and reported in `skipped`; the other deliveries go out. A malformed request, a bad credential, too many contacts or a reused campaign id still reject the whole request. Every attempt uses the campaign id and one slot of the budget (3 per 24 hours, 6 per 30 days), even one that reaches nobody, so repeated empty attempts hit the same limits.
- One person reached through several of the sender's codes gets **one** push, and every ciphertext lands in their mailbox; the app decrypts all and shows each STI once. The server never drops a delivery, because it cannot see the STI type.
- A code connects at most **2 devices**, once. A third device is refused at subscribe time.
- Response: `{"status": "ok", "pushed": n, "retrying": n, "contacts": n, "skipped": [{"et_hash": "...", "reason": "not_subscribed" | "no_recipient"}]}`. `skipped` only names the sender's own codes (`not_subscribed`: the sender is not on it; `no_recipient`: nobody else is on it yet).

### Notify limits (per device)

- At most **3 campaigns per rolling 24 hours** (for example one per infection in one sitting).
- At most **6 campaigns** in a rolling **30 days**.
- At most **100 unique card tokens** per campaign.

A _campaign_ is one tap of Notify in the app (`campaign_id`), sent in **one** request. A `campaign_id` can be used once: a second request with the same id gets `409 campaign_already_used`. If the wake-up push fails, the message is already in the mailbox and the server retries the push itself (every 15 minutes, for about a day); the response says how many contacts are `retrying`, and the app never retries. If nobody could be reached at all (no one else on the codes yet), the id and the slot are given back. The server keeps only the campaign id, the sender device and the time, never which contacts were reached.

---

## Setup (local)

You need **Python 3.11**, [**uv**](https://docs.astral.sh/uv/) and **PostgreSQL**. This project uses a dedicated database so it stays separate from other work on the same machine.

```bash
# Database (once)
createuser aftercare_dev --pwprompt   # or use the role already created
createdb aftercare_dev --owner=aftercare_dev
for f in migrations/*.sql; do psql -h localhost -U aftercare_dev -d aftercare_dev -f "$f"; done

# Separate database for the tests (once; they wipe it on every run)
createdb aftercare_test --owner=aftercare_dev
for f in migrations/*.sql; do psql -h localhost -U aftercare_dev -d aftercare_test -f "$f"; done

# App
uv sync            # creates .venv with the exact versions in uv.lock
cp .env.example .env
# Edit DATABASE_URL if needed. Leave PUSH_STUB_MODE=true until you have APNs/FCM keys.
# An older .env must no longer contain FRIENDLY_CAPTCHA_SECRET or CAPTCHA_SKIP:
# delete both lines, or startup fails (unknown settings in .env are rejected).

uv run uvicorn app.main:app --reload --no-access-log
```

- Health: [http://127.0.0.1:8000/health](http://127.0.0.1:8000/health)
- API docs (only if `ENVIRONMENT=development`): [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)

Never commit `.env`, `.venv/`, or `secrets/`.

PowerShell equivalent of the migrations loop (use `-d aftercare_test` for the test database):

```powershell
Get-ChildItem migrations\*.sql | Sort-Object Name | ForEach-Object { psql -h localhost -U aftercare_dev -d aftercare_dev -f $_.FullName }
```

```bash
uv run pytest
```

The tests use **`aftercare_test`**, never the database in `.env` or `DATABASE_URL`, because every test empties all tables. Set `TEST_DATABASE_URL` to use another one (default `postgresql://aftercare_dev:aftercare_dev_password@localhost:5432/aftercare_test`). The run refuses to start unless the URL points at `localhost`, `127.0.0.1` or `::1`, the database name ends in `_test`, and the URL has no `?query` part. Run new migrations on `aftercare_test` too.

Dependencies are listed in `pyproject.toml` and pinned, including indirect ones, in `uv.lock`. Change a dependency with `uv add <package>` or `uv lock --upgrade-package <package>`, then commit both files.

The connection pool sets PostgreSQL `TimeZone` to **UTC** for this app only.

---

## Configuration

See `.env.example`. Important flags:

| Variable                                                           | Meaning                                                                                                                                                                                                                              |
| ------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `ENVIRONMENT`                                                      | Required, no default: `development` or `production`; anything else stops startup. `development` serves `/docs` and `/openapi.json`. `production` serves neither and refuses to start without real push settings (below).             |
| `PUSH_STUB_MODE`                                                   | `true` logs pushes instead of calling Apple/Google. Messages still go to the mailbox. Must be `false` when `ENVIRONMENT=production`.                                                                                                 |
| `APNS_KEY_ID`, `APNS_TEAM_ID`, `APNS_BUNDLE_ID`, `APNS_PRODUCTION` | Apple push settings. `APNS_PRODUCTION=true` for TestFlight and App Store builds; required, with the key ID and team ID, when `ENVIRONMENT=production`.                                                                               |
| `APNS_KEY` / `APNS_KEY_FILE`                                       | The `.p8` key: its text in `APNS_KEY` (for hosts without secret files), or a file path. Never commit it.                                                                                                                             |
| `MAILBOX_TTL_DAYS`                                                 | Days a notification waits for the app to fetch it (default 30).                                                                                                                                                                      |
| `BREAKER_NEW_SLOTS_PER_HOUR`, `BREAKER_NOTIFIES_PER_HOUR`          | v2 circuit breakers: most new cards and most accepted notifies per clock hour, per process (defaults 1000 and 500). Over the limit the route answers `503 busy`. Set well above real peak; the founders tune them. |
| `RUN_BACKGROUND_JOBS`                                              | Wake-up retries (every 15 minutes) and the daily cleanup in this process. v2 wake-ups that fail are retried from memory for about a day (a restart drops the pending retries; the message stays in the mailbox). Cleanup deletes expired subscriptions, v2 slots and burned routes (`SUBSCRIPTION_TTL_DAYS`, 180 days), unfetched v1 and v2 mailbox messages (`MAILBOX_TTL_DAYS`, 30 days) and used campaigns (after the 30-day send window), and erases long-dead push tokens. Cleanup never waits on a row a live request holds: that row is skipped and expires one daily run later. |
| `SUBSCRIPTION_TTL_DAYS`                                            | Days a card scan is kept (default 180).                                                                                                                                                                                              |
| `MAX_SUBSCRIPTIONS_PER_DAY`                                        | New connections one device may add per UTC day (default 30).                                                                                                                                                                         |
| `DEAD_TOKEN_GRACE_DAYS`                                            | Days a dead push token is kept before it is erased (default 30). The subscription stays until `SUBSCRIPTION_TTL_DAYS`.                                                                                                               |
| `NOTIFY_MAX_CAMPAIGNS_PER_DAY`                                     | Campaigns per rolling 24 hours (default 3).                                                                                                                                                                                          |
| `NOTIFY_MAX_CAMPAIGNS`, `NOTIFY_RATE_LIMIT_DAYS`                   | Campaigns per rolling window (default 6 per 30 days).                                                                                                                                                                                |
| `NOTIFY_MAX_CONTACTS_PER_CAMPAIGN`                                 | Contacts per Notify tap (default 100).                                                                                                                                                                                               |
| `ALERT_EMAILS`, `ALERT_FROM`, `SMTP_*`, `ALERT_FAILURE_RATE`, `ALERT_MIN_PUSHES` | Email alerts to the founders when delivery fails; off while `ALERT_EMAILS` is empty. See [Delivery alerts](#delivery-alerts). |

With `ENVIRONMENT=production` the server refuses to start unless `PUSH_STUB_MODE=false`, `APNS_PRODUCTION=true`, `APNS_KEY_ID` and `APNS_TEAM_ID` are set, and an APNs key is given (`APNS_KEY`, or a file at `APNS_KEY_FILE`). The error names the settings, never their values.

FastAPI's built-in OpenTelemetry is switched off in code, in every environment, so no `OTEL_*` variable can turn on tracing or export.

### Delivery alerts

The server emails the founders when delivery goes wrong, because users never see a failed push. Settings (all in `.env`, see `.env.example`):

| Variable | Meaning |
| --- | --- |
| `ALERT_EMAILS` | Comma-separated recipients. Empty (default) turns alerts off. Use two or more in production (one logs a warning at startup). A bad address stops startup; the error names the setting, never the value. |
| `ALERT_FROM` | Sender: a bare address, no display name (`alerts@example.org`, not `AfterCare <alerts@example.org>`). |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD` | The mail server. Port defaults to 465. `SMTP_HOST` and `ALERT_FROM` are required when `ALERT_EMAILS` is set. |
| `ALERT_FAILURE_RATE`, `ALERT_MIN_PUSHES` | Push failure threshold (defaults 0.2 and 20): alert when more than that share of yesterday's pushes failed and there were at least that many. |

Three things send an alert:

- **Push failures:** yesterday's `pushes_failed` over `pushes_ok + pushes_failed` is above `ALERT_FAILURE_RATE`. `pushes_dead` (a token the provider says is gone) is not counted.
- **Circuit breaker:** `breaker_trips` was above 0 yesterday.
- **A background job crashed:** the mail names the job and the exception type, nothing else. It goes out at once.

The two daily checks look at yesterday (UTC) and run after the daily cleanup, so expect up to about a day of delay. At most one mail per kind per UTC day is sent, even across restarts and processes (recorded as `alerts_sent_*` in `daily_stats`). A failed send is logged by exception type only and retried at the next check.

Mail is always encrypted: port 465 uses implicit TLS; any other port must offer STARTTLS or nothing is sent. Use an **EU-run SMTP provider** (for example Scaleway Transactional Email or Brevo). The provider sees the alert text (counts only, no identifiers) and the recipient addresses. One message goes to all recipients, so they see each other's addresses.

### Test instance on Scalingo

Procfile and `.python-version` are all it needs. Set `ENVIRONMENT=development`, `RUN_BACKGROUND_JOBS=true` and `WEB_CONCURRENCY=1` (one process is enough for a test instance), add the PostgreSQL add-on, and apply every file in `migrations/` in order. `/docs` is open in this mode, so use it for test data only.

Push has two modes. With `PUSH_STUB_MODE=true` pushes are only logged and nobody's phone buzzes; messages still land in the mailbox, so an app can already fetch them. For real iOS push (TestFlight builds) set `PUSH_STUB_MODE=false`, `APNS_PRODUCTION=true`, `APNS_BUNDLE_ID`, `APNS_KEY_ID`, `APNS_TEAM_ID` and `APNS_KEY` (the `.p8` text; keep the file itself out of every repo). A failed push is logged as `APNs push failed: status=… reason=…`, with Apple's reason word and never the token.

Order matters when a migration and the code depend on each other. Migration 004 creates the mailbox and drops the old retry queue, so run it right before deploying the code that uses it. Migration 008 (v2.1 routing tables) is additive: it only creates new tables and may run before the code that uses them. Migration 010 (`published_stats` view) only creates a view the code doesn't use, so it can be applied to Scalingo at any time, before or after the code. Migration 011 (`slots.key_box`) is additive but must run **before** the code: without the column, v2 join and inbox answer 500.

Production must use **HTTPS**. The device credential is sent on each mutating request; it is a bearer secret.

Client IPs: the app ignores `X-Forwarded-For`, `X-Real-IP` and `Forwarded` (`strip_forwarded_client` in `app/main.py`), and uvicorn runs with `--no-access-log`. Scalingo's own router terminates the connections and sees client IPs. What it logs and how long it keeps that is a Scalingo setting and a data-processing-agreement question for the founders. It must be checked; this repo does not control it.

---

## HTTP API

All hashes are **64 lowercase hex characters** (SHA-256).  
`device_credential` is **32 random bytes** as 64 lowercase hex; stored as `SHA-256` of those bytes. Keep it in the OS keystore on the phone.

| Method   | Path              | Purpose                                                                                                                                                                                                                           |
| -------- | ----------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET`    | `/health`         | Liveness and database: `200 {"status":"ok"}`, or `503 {"status":"unavailable"}` when the database does not answer within 2 s                                                                                                      |
| `POST`   | `/subscribe`      | Register this device on a scanned card. A code holds at most 2 devices; a third gets `409 code_in_use`. A device can add at most 30 new codes per UTC day, then `429`                                                             |
| `DELETE` | `/subscribe`      | Erase this device (GDPR). Its codes are also closed for good (`burned_codes`, card hash only), so nobody new can take the freed slot; the other phone can still re-scan. Closed codes are forgotten after `SUBSCRIPTION_TTL_DAYS` |
| `POST`   | `/notify`         | Store notifications in the contacts' mailboxes and wake their phones, immediately                                                                                                                                                 |
| `POST`   | `/inbox`          | Messages waiting for this device: `{"notifications": [{"id", "enc"}]}`, oldest first, at most 200. Deletes nothing                                                                                                                |
| `POST`   | `/inbox/confirm`  | `{push_id_hash, device_credential, ids: [...]}`: delete the messages the app has safely stored                                                                                                                                    |
| `POST`   | `/update-push-id` | Push token changed (reinstall / permissions): moves the device's subscriptions to the new ID, keeping their expiry. Call it before `/subscribe` after a reinstall                                                                 |

`POST /notify` body (shape):

```json
{
  "sender_push_id_hash": "<sha256 hex>",
  "device_credential": "<64 hex>",
  "campaign_id": "<uuid>",
  "deliveries": [
    {
      "et_hash": "<sha256 hex>",
      "encrypted_payload": "<380 Base64 chars: ciphertext for this card>"
    },
    {
      "et_hash": "<sha256 hex>",
      "encrypted_payload": "<380 Base64 chars: ciphertext for this card>"
    }
  ]
}
```

Every `encrypted_payload` must be **exactly 380 standard-Base64 characters** (a padded 284-byte message: 12-byte nonce, 256 bytes of padded ciphertext, 16-byte tag), so ciphertext length never reveals which STI a message is about. Anything else gets a `422` with a fixed message. Layout and test vector: [docs/CRYPTO.md](docs/CRYPTO.md).

Errors: a request that fails validation gets `422` with `{"detail": [{"loc": [...], "type": "...", "msg": "..."}]}`. The submitted values are never echoed back, and a message pydantic would build from the input reads `Invalid value`. A request body over 128 KB gets `413` with `{"detail": "body_too_large"}`. An unexpected server error gets `500` with `{"detail": "internal_error"}`.

`platform` on subscribe is `ios` or `android`. `push_token` must match the platform's format: iOS is hex of even length, 64 to 200 characters; Android is letters, digits and `_ : . -`, 32 to 4096 characters. Anything else gets a 422 with a fixed message naming the field (`push_token`, or `new_push_token` on `/update-push-id`). Optional `lang` (`en` default, or `de`) on `/subscribe` and `/update-push-id` sets the language of the wake-up push text (title "AfterCare"); any other value means English. Omitting it keeps the stored language.

---

## HTTP API v2 (not used by the app yet)

All routes are under `/v2`; v1 keeps working. `route_id`, `slot_secret` and `seal_key` are 64 lowercase hex characters; `sealed_push`, `key_box` and `payload` are exactly 380 Base64 characters. Bodies refuse unknown fields, and `route_id` is unique within every card list. Keys, sealing and test vectors: [docs/CRYPTO.md](docs/CRYPTO.md) section 4. The server accepts up to 100 cards per request on `reseal`, `forget` and `keys/confirm`, but the phone should send **one card per request** (cards written in one transaction sit together in a backup).

| Route | Body | Answer |
|---|---|---|
| `POST /v2/slots` | `{route_id, slot_secret, sealed_push, key_box, new_install?}` | `200 {"status": "ok"}` for a join or a re-scan (a re-scan replaces the stored key box); `409 code_in_use` for a full or burned card |
| `POST /v2/slots/reseal` | `{cards: [{route_id, slot_secret, sealed_push, key_box?}]}` (1-100) | `200 {"status": "ok"}`; a `key_box` replaces the stored one (re-share), absent or `null` leaves it |
| `POST /v2/notify` | `{campaign_id, deliveries: [{route_id, slot_secret, seal_key, payload}]}` (1-100) | `200 {"status", "sent", "waiting"}`; `409 campaign_already_used`; `429 send_limit` (2 per day, 4 per 30 days per slot) |
| `POST /v2/inbox` | `{cards: [{route_id, slot_secret}], first_open_today?, first_open_this_month?}` | `200 {"notifications": [{"id", "enc"}], "cards": [{"route_id", "connected", "partner_key_box"}]}` (`partner_key_box` is the partner's key box, or `null`) |
| `POST /v2/inbox/confirm` | `{cards, ids}` (ids 1-200) | `200 {"status": "ok", "deleted": n}` |
| `POST /v2/keys/confirm` | `{cards}` (1-100) | `200 {"status": "ok"}`: deletes the partner's key box on each card; idempotent, no count; `403 unknown_card` changes nothing |
| `POST /v2/forget` | `{cards}` | `200 {"status": "ok"}` |

Other answers: `403 unknown_card` when any card is not proven (wrong secret and unknown route look the same; nothing changes), `422` for invalid input (values are never echoed), `413 body_too_large`, `503 busy` (the global hourly limit on new cards or notifies is reached; retry later with the same body; a re-scan of an existing card is never refused). A request that fails changes nothing.

---

## Layout

```
app/main.py              FastAPI app, logging, no access log
app/routes/              HTTP handlers
app/services/            Device proof, rate limits, notify flow, push (stub/APNs/FCM)
app/cron.py              Wake-up retries + daily cleanup (v2 wake retries: app/services/v2_retry.py, in memory only)
migrations/                SQL, applied in order (001 schema, 002 drops campaign_contacts, 003 dead_since, 004 mailbox, 005 device lang, 006 burned codes, 007 daily stats, 008 v2.1 routing tables, 009 v2 cleanup indexes, 010 published monthly stats view, 011 v2 key box)
docs/CRYPTO.md           What the app must do so both sides agree (hashing, encryption)
pyproject.toml, uv.lock  Dependencies (ranges) and the exact pinned versions
```

---

## Licence

[GNU Affero General Public License v3.0](LICENSE). Networked modifications must be shared.
