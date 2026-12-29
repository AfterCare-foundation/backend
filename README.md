# AfterCare backend

Anonymous STI exposure notification for [AfterCare](https://after-care.eu/). People connect with a tearable paper card or via a generated QR code; later, if someone tests positive, they can warn those connections without names, numbers, or an account.

This repo is the **notification server** (Python / FastAPI / PostgreSQL). It is open source under [AGPL-3.0](LICENSE).

**Status:** v3 matching contract (`/v3`). In development. Not production-ready.

Found a security problem? See [SECURITY.md](SECURITY.md).

Sauna wristband pairing, CAPTCHA, and anomaly detection are not in this codebase yet.

---

## What the server stores

After the two people on a card have swapped contacts and confirmed, the server holds **nothing that links two people, a phone to a card, or one inbox to another**. No column in any table does (privacy invariant 2), and a test checks every row of the database after a full cycle.

| Table | What it holds, and why | Deleted by |
|---|---|---|
| `devices` | `SHA-256` of the random device id (to address the phone) and of the device credential (to prove updates and "delete my data"), the real push token and platform (Apple/Google need it; the token is emptied once Apple or Google report it dead, and comes back when the app registers again), the push language, the UTC date created and last seen | "Delete my data"; **180 days** unseen (`SUBSCRIPTION_TTL_DAYS`) |
| `cards_waiting` | The card's `route_id` while it waits, two locked contact boxes (`box_1`, `box_2`), and a hash of each scanner's pickup secret | Each box when the phone it is for confirms; the whole row when both have; a phone's own box and pickup hash when it withdraws (`POST /v3/cards/withdraw`); **180 days** |
| `card_alerts` | A 380-char locked alert left with a card its second person has not scanned yet, under the card's `route_id`, with a date only. It shows that *an alert waits on this card*, not from which phone | The second phone's confirm; a withdrawal by either phone; with its card row; **30 days** (`MAILBOX_TTL_DAYS`) |
| `cards_burned` | `SHA-256` of the `route_id` of a used card, so a third scan is refused. Nothing about who | **180 days** |
| `inboxes` | `SHA-256` of the inbox id (to find it; a database copy can't be used to post into it) and a hash of its secret | "Delete my data" (the phone lists its inboxes, `DELETE /v3/inboxes` in batches of 100, then `DELETE /v3/devices`); **180 days after creation** |
| `inbox_messages` | A 380-char locked alert under the inbox id's hash, with a date only | The app's confirm after fetching; with its inbox; **30 days** (`MAILBOX_TTL_DAYS`) |
| `campaigns_used` | A campaign id, so a repeated send is refused (`409 campaign_already_used`). No device id | **30 days** |
| `daily_stats` | Anonymous **daily counts** for reporting: a date, a metric name and a number. Kept after the cleanup | never |

Not stored: the raw card token, names, email, phone numbers, location, IP addresses, the plaintext STI type, the sender of a message, any sender count, and the recipient hold (below).

Cleanup runs daily. It never waits on a row a live request holds: that row is skipped and expires one daily run later (`FOR UPDATE SKIP LOCKED`).

**Usage statistics.** Counters are bumped as things happen (new devices, cards joined, pairings completed, Notify taps, messages sent and collected, pushes ok/failed/dead, delete requests, expiries) and the daily cleanup job also records snapshots (active codes, active devices, waiting messages). **Publish only from the `published_stats` view; the raw table is for the team.** To publish, run `SELECT * FROM published_stats ORDER BY month, metric;`. The view shows only months that have ended, sums event metrics, takes the month's `MAX` for the three snapshot metrics, and leaves out any value below 5 (left out, not shown as 0). It is monthly only: publishing weeks as well would let a left-out value be recovered by subtraction, so weekly numbers would need a separate decision. For internal use only, the raw monthly totals: `SELECT date_trunc('month', day) AS month, metric, SUM(value) FROM daily_stats GROUP BY 1, 2 ORDER BY 1, 2;` (use `MAX(value)` for the three snapshot metrics instead of `SUM`). A failure in counting is logged and never affects a request.

The infection name is chosen in the **app** at notify time and encrypted on the phone. The lock-screen text is always generic and the push carries **no ciphertext** (the app fetches its messages itself): _You have a new message. Open the app to read it._ Hashing and AES-GCM details: [docs/CRYPTO.md](docs/CRYPTO.md).

---

## How a card becomes a notification

1. **Before the scan** the phone registers (`POST /v3/devices`) and creates a fresh inbox for this pairing (`POST /v3/inboxes`).
2. **First scan:** `POST /v3/cards` stores the phone's box (its device id and inbox id, locked with a key only the two card holders can derive). Answer: `waiting`.
3. **Second scan:** the server returns the first box, stores the second and burns the card. Answer: `paired`. The first phone fetches the second box with `POST /v3/cards/pickup`.
4. **Each phone stores the box it received, then confirms** (`POST /v3/cards/confirm`). That deletes the box it received. The card row goes when both have confirmed.
5. **Notify:** the sender sends `{device_id, inbox_id, payload}`. The server stores the payload under `inbox_id` and wakes `device_id`. There is no scheduling and no sender credential.
   **If the partner has not scanned yet**, there is no inbox to address: the sender leaves the locked alert with the card (`POST /v3/cards/alert`) and the second scan hands it over (see below).
6. The recipient opens the app, calls `POST /v3/inbox`, decrypts, then calls `POST /v3/inbox/confirm`. Fetching alone deletes nothing, so a crash cannot lose a message.

**Alerts left with a card.** The first phone does not learn when its partner scans, so an alert kept on the phone would go out only when the sender opened the app again. Instead the alert waits with the card:

- Only the first scanner can leave one, proved by its pickup secret, and only until the second scan. After that the answer is `scanned`: the phone collects the partner's box and uses `notify`. One lock covers both, so an alert is either in the second scan's answer or refused, never lost in between.
- The second scan's answer carries the alerts (`alerts`). They stay until that phone confirms, so a lost answer loses nothing. **No push is sent**: that phone has the app open.
- **The receiving app holds the alert back for a random 2 to 24 hours** and then shows it with its own local notification, so it does not appear at the moment of the scan. HIV and mpox alerts are shown at once while prevention can still help (PEP 72 hours, vaccine 14 days, counted from the day the sender saved the card). This is a founders' decision, and the server plays no part in it.
- What the server newly learns: that an alert waits on a certain card. It cannot read it, and no column says which phone left it. While the card waits, a database copy plus that card's token opens the alert, as it opens the box.
- "Delete my data" on the sender's phone withdraws its waiting cards, and alerts left with them go too.

**Withdrawing a waiting card.** `POST /v3/cards/withdraw` lets a phone take its own box back (it is part of "Delete my data"; one card per request, proved by the pickup secret):

- **The partner has not scanned:** the row is deleted and the card is **not burned** (only a second scan burns a card), so the card can be used again.
- **The partner has scanned:** only this phone's box and pickup hash go; nothing of the withdrawing phone stays in the row. The card **stays burned**: the second scan burned it, and a withdrawal never reopens it, so nobody new can take the freed slot. The partner keeps its own box and pickup hash (when the withdrawing phone was the first scanner, the partner's data moves into slot 1, because `pickup_hash_1` cannot be empty). The partner's `pickup` then answers `{"box": null}`. A row left with no box is deleted.
- An unknown card and a wrong pickup secret give the same `403 unknown_card`. A second withdrawal gets `403 unknown_card` too.

**"Delete my data", in this order** (the app builds it against these routes):

1. `POST /v3/cards/withdraw` for each card whose pickup secret the phone still holds (one card per request).
2. `DELETE /v3/inboxes` for all its inboxes, in batches of at most 100. A repeated batch is harmless (`deleted` is 0).
3. `DELETE /v3/devices` last, with `inboxes: []`. It removes the device row. Send inboxes there only if you did not delete them in step 2: an inbox that is already gone makes that request fail with `403 unknown_inbox` and delete nothing.

What no route can remove: a row whose proof the phone no longer holds (it lost the pickup secret or an inbox secret). Those rows expire after 180 days.

**Exposure window.** From the first scan until both phones confirm, a database copy plus that card's token opens the boxes and shows who met whom. It is normally minutes; it lasts until the 180-day expiry if one person scans and the other never opens the app. This is the one place the link exists, and no swap design avoids it.

**One delivery per request.** A notify request carries exactly **one** delivery; the server refuses more with `422`. Rows written in one transaction share a transaction id (`xmin`) and sit side by side on disk, so a batch would mark its inboxes as "same sender" in any database copy.

Splitting alone does not hide that. Requests sent back to back get consecutive transaction ids and adjacent rows, which a database copy still shows (a `pg_dump` drops `xmin` but usually keeps the row order). The separation only helps if the app also **spaces the sends out in time**, so that other people's traffic lands in between; with few users there is little to land in between. Whether the app adds random delays (slower alerts for a bit more privacy) is a founders' decision. Whoever watches live traffic (the server process, Scalingo's router) sees the sends close together either way. What leaks is limited: "these inboxes got a message at about the same time". No table links an inbox to a device or a person, and messages are deleted once collected.

### The recipient hold

A phone that would be woken more than **5 times in a rolling 24 hours** gets its further wake-ups held for **1 hour** and then sent as **one** push. The messages are stored at once either way; only the buzz waits.

- It is counted **per recipient device**, in **process memory only**: no table, no log line, no metric. A restart forgets it.
- This **bends invariant 2's wording on purpose** (a count per recipient). It is a founders' decision. Nothing is stored, so a database copy shows nothing of it.
- On a **graceful stop** (SIGTERM on a Scalingo deploy or restart) the server sends every held push at once before exiting, bounded by the 10-second push timeouts. Only a hard crash loses held pushes; their messages still arrive when the app opens.
- With more than one app container, each counts separately.
- The server does not deduplicate messages (every payload has a fresh nonce). The app deduplicates when it opens them.
- The map is capped at 10,000 phones. A full map weakens the hold; it never fails a request.

### No sender limit on the server (the trade-off)

Notify carries **no sender credential**, and the server keeps no sender counts. This is the founders' choice, so the server cannot know from whom a notification comes. The cost: the server has **no per-sender limit**. Its only brakes are:

- a cap per inbox: an inbox holds at most `INBOX_MAX_MESSAGES` (default 50) unread messages; past that a delivery is dropped with the same `200` as an unknown inbox, so a flood fills only the inboxes it targets and wakes their phone no more;
- the global hourly circuit breakers (defaults 50,000 notifies and 50,000 stored messages per hour). Only a message actually stored counts toward the messages breaker, so junk sent to unknown or full inboxes does not use up real users' budget. Every notify still counts toward the notifies breaker, since each writes a campaign id: a flood of junk large enough to trip it stops notify for everyone for the rest of the hour. A breaker is a server-wide guard, not a fairness control;
- the recipient hold above;
- the 30-day message expiry;
- the app's own limits: at most 3 alerts per card per rolling 24 hours on the receiving side, and dropping alerts no card key opens.

Anyone who learns an inbox id can store messages in it until it is full or a breaker trips. **The app's sender limit (3 campaigns per rolling 24 hours per device) must exist before release.**

### Residuals

- Anyone who learns a phone's `device_id` (for example by digging it out of the app) can wake that phone, up to the hold. Notify answers the same for known and unknown devices, so the server's answer does not show whether a `device_id` is registered, but the phone's buzz does.
- A failed wake-up push is only counted, not retried. The message waits in the inbox for 30 days and the app collects it when opened.
- Inboxes expire **180 days after creation**. An alert to an older pairing is dropped silently after that.
- A re-scan of your own card before the partner joins replaces your stored box.

---

## Setup (local)

You need **Python 3.11**, [**uv**](https://docs.astral.sh/uv/) and **PostgreSQL**. The tests pass on PostgreSQL 16, 17 and 18 (a new Scalingo add-on is 18). This project uses a dedicated database so it stays separate from other work on the same machine.

On macOS without Homebrew: `uv python install 3.11` gets Python, and [Postgres.app](https://postgresapp.com/) gets PostgreSQL (add `/Applications/Postgres.app/Contents/Versions/17/bin` to your `PATH` for `psql`).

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

The loops above are for a **new** database. On one that already has data, apply only the files it has not had: 012 drops tables and **refuses to run again** once 014 has run (it would otherwise drop the live `devices` table), so the whole loop stops there by design.

PowerShell equivalent of the migrations loop (use `-d aftercare_test` for the test database):

```powershell
Get-ChildItem migrations\*.sql | Sort-Object Name | ForEach-Object { psql -h localhost -U aftercare_dev -d aftercare_dev -f $_.FullName }
```

```bash
uv run pytest
```

The tests use **`aftercare_test`**, never the database in `.env` or `DATABASE_URL`, because every test empties all tables. Set `TEST_DATABASE_URL` to use another one (default `postgresql://aftercare_dev:aftercare_dev_password@localhost:5432/aftercare_test`). The run refuses to start unless the URL points at `localhost`, `127.0.0.1` or `::1`, the database name ends in `_test`, and the URL has no `?query` part. Run new migrations on `aftercare_test` too. Migration 012 drops the old tables and 013 hashes the stored inbox ids, so apply 012 and then 013 to every database you use before running the new code (never 012 again after 013).

Dependencies are listed in `pyproject.toml` and pinned, including indirect ones, in `uv.lock`. Change a dependency with `uv add <package>` or `uv lock --upgrade-package <package>`, then commit both files.

The connection pool sets PostgreSQL `TimeZone` to **UTC** for this app only.

---

## Configuration

See `.env.example`. Important flags:

| Variable                                                           | Meaning                                                                                                                                                                                                                              |
| ------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `ENVIRONMENT`                                                      | Required, no default: `development` or `production`; anything else stops startup. `development` serves `/docs` and `/openapi.json`. `production` serves neither and refuses to start without real push settings (below).             |
| `PUSH_STUB_MODE`                                                   | `true` logs pushes instead of calling Apple/Google. Messages still go to the inbox. Must be `false` when `ENVIRONMENT=production`.                                                                                                 |
| `APNS_KEY_ID`, `APNS_TEAM_ID`, `APNS_BUNDLE_ID`, `APNS_PRODUCTION` | Apple push settings. `APNS_PRODUCTION=true` for TestFlight and App Store builds; required, with the key ID and team ID, when `ENVIRONMENT=production`.                                                                               |
| `APNS_KEY` / `APNS_KEY_FILE`                                       | The `.p8` key: its text in `APNS_KEY` (for hosts without secret files), or a file path. Never commit it.                                                                                                                             |
| `MAILBOX_TTL_DAYS`                                                 | Days an alert waits in an inbox for the app to fetch it, and a used campaign id is kept (default 30).                                                                                                                                |
| `BREAKER_NEW_SLOTS_PER_HOUR`, `BREAKER_NOTIFIES_PER_HOUR`, `BREAKER_MESSAGES_PER_HOUR` | Circuit breakers per clock hour, per process: most new devices, inboxes and cards; most notifies (every one, also to an unknown inbox); most stored messages (only those actually stored). Defaults 1000, 50,000 and 50,000. Over the limit the route answers `503 busy` for everyone, so set them far above real peak; the founders tune them. |
| `CARD_MAX_ALERTS` | Alerts one card may hold while it waits for its second scan (default 10). Past it an alert is dropped with the same answer. |
| `INBOX_MAX_MESSAGES` | Unread messages one inbox may hold (default 50). Past it a delivery is dropped with the same `200` as an unknown inbox; confirming messages makes room again. |
| `RUN_BACKGROUND_JOBS`                                              | The daily cleanup and the recipient hold in this process. With `false` no wake-up is ever held. Cleanup deletes expired devices, cards, burned cards and inboxes (`SUBSCRIPTION_TTL_DAYS`, 180 days), unfetched messages and used campaigns (`MAILBOX_TTL_DAYS`, 30 days). It never waits on a row a live request holds: that row is skipped and expires one daily run later. |
| `SUBSCRIPTION_TTL_DAYS`                                            | Days a card, inbox, burned card or unseen device is kept (default 180).                                                                                                                                                              |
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

`aftercare-backend-dev` (Paris region) is the test instance. Things that are easy to get wrong there:

- **One PostgreSQL add-on per app.** Scalingo refuses a second one (`422 app → has already this addon`). To replace the database (for example after a credential exposure, when the only database user is protected and its password cannot be changed), remove the add-on, add a new one (`scalingo --app aftercare-backend-dev addons-add postgresql postgresql-starter-512`), apply every file in `migrations/` to it, point `DATABASE_URL` at the new add-on's `SCALINGO_POSTGRESQL_URL`, and deploy. The data is gone with the old add-on.
- **`DATABASE_URL` is a copy.** The add-on sets `SCALINGO_POSTGRESQL_URL`; the app reads `DATABASE_URL`. After a database change set it without printing it: `scalingo --app aftercare-backend-dev env-set "DATABASE_URL=$(scalingo --app aftercare-backend-dev env-get SCALINGO_POSTGRESQL_URL)"`. Do not paste variable values into chat or logs, and mind that `APNS_KEY` spans several lines.
- **Migrations without `psql` or an SSH key.** `scalingo --app <app> run --file <script.py> --file migrations/0NN_name.sql python /tmp/uploads/<script.py>` runs a script inside a one-off container (uploads land in `/tmp/uploads/`), where the app's own `asyncpg` can apply the files. The container sees the app's variables, so the script reads the URL from the environment and prints nothing secret.
- **Deploying without `git push`.** `git push scalingo main` needs your SSH key registered in Scalingo. Without one: stage the files into a folder, `tar` that folder, then `scalingo --app <app> deploy <archive.tar.gz> <label>`. The archive must hold **directory entries** (use `tar` on a folder, not a bare file list) and no macOS `._*` files (`COPYFILE_DISABLE=1 tar --no-xattrs --no-mac-metadata`), or the build fails with `invalid err file`.
- **Timeline.** `scalingo --app <app> timeline` shows who changed which variable names and when, without values.

Procfile and `.python-version` are all it needs. Set `ENVIRONMENT=development`, `RUN_BACKGROUND_JOBS=true` and `WEB_CONCURRENCY=1` (one process is enough for a test instance), and add the PostgreSQL add-on. `/docs` is open in this mode, so use it for test data only.

Push has two modes. With `PUSH_STUB_MODE=true` pushes are only logged and nobody's phone buzzes; messages still land in the inbox, so an app can already fetch them. For real iOS push (TestFlight builds) set `PUSH_STUB_MODE=false`, `APNS_PRODUCTION=true`, `APNS_BUNDLE_ID`, `APNS_KEY_ID`, `APNS_TEAM_ID` and `APNS_KEY` (the `.p8` text; keep the file itself out of every repo). A failed push is logged as `APNs push failed: status=… reason=…`, with Apple's reason word and never the token.

**Moving a Scalingo database to v3 (one step, in this order):**

1. **Back up** the PostgreSQL add-on (Scalingo dashboard, or the Scalingo CLI's `backups-create`). Migration 012 drops tables and cannot be undone.
2. **Apply 012.** Open a database tunnel (`scalingo --app <app> db-tunnel SCALINGO_POSTGRESQL_URL`), then run this against the tunnel URL (the same line works in PowerShell and zsh; keep the quotes):

   ```
   psql -v ON_ERROR_STOP=1 "<tunnel URL>" -f migrations/012_matching.sql
   ```

   It drops every v1 and v2.1 table (`IF EXISTS`, so it does not matter that Scalingo may never have had 008-011), creates the v3 tables and keeps `daily_stats`. It runs in one transaction: on any error nothing changes. Running it twice is harmless. If the `published_stats` view is missing (migration 010 never ran), apply `migrations/010_published_stats.sql` the same way; it is safe to repeat.
3. **Apply 013** the same way (`psql -v ON_ERROR_STOP=1 "<tunnel URL>" -f migrations/013_inbox_id_hash.sql`). It replaces each stored inbox id by its `SHA-256` in place, keeps the foreign key and indexes, and runs in one transaction. Running it twice is harmless. **Do not re-run 012 after 013**: 012 fails on the renamed column (checked on a scratch schema) and changes nothing. Run 013, then 014 and the deploy, back to back: the old code fails on the inbox routes once 013 has run, and the new code fails without it. There is no down-migration. If the deploy fails, fix forward or restore the backup.
4. **Apply 014** (`psql -v ON_ERROR_STOP=1 "<tunnel URL>" -f migrations/014_table_names.sql`). It renames `devices3` to `devices`, `waiting_cards` to `cards_waiting`, `burned_cards` to `cards_burned` and `used_campaigns3` to `campaigns_used`, with their primary keys, CHECK constraints and indexes. Nothing is copied or dropped, so every row stays. One transaction; running it twice is harmless; it raises an error, and changes nothing, if a new name is already taken or the end state is not reached. **Run it directly before the deploy, back to back:** the code and this file do not work with each other's names (the old code fails on every v3 route once 014 has run, and the new code fails without it), so the app answers `500` between the two steps. There is no down-migration. **Do not re-run 012 after 014**: 012 drops a table called `devices` (the v1 one), which is now the live device table; 012 now refuses to run once `cards_waiting` exists.
5. **Apply 015** (`psql -v ON_ERROR_STOP=1 "<tunnel URL>" -f migrations/015_card_alerts.sql`). It adds the `card_alerts` table and changes nothing else. The running code ignores it, so it can go in before the deploy at any time; the new code needs it (scans and withdrawals fail without it). Running it twice is harmless.
6. **Deploy** the code.
7. **Alerts stop working** between this deploy and the moment both founders have installed the `/v3` app and re-scanned, because old app builds get `404` on every old path. Only the two founders use the app, so there is no side-by-side period.

An older `.env` may still hold settings that no longer exist; unknown settings in `.env` stop startup. Delete these lines: `MAX_SUBSCRIPTIONS_PER_DAY`, `DEAD_TOKEN_GRACE_DAYS`, `NOTIFY_RATE_LIMIT_DAYS`, `NOTIFY_MAX_CAMPAIGNS`, `NOTIFY_MAX_CAMPAIGNS_PER_DAY`, `NOTIFY_MAX_CONTACTS_PER_CAMPAIGN`. On Scalingo, remove the same variables from the app's environment. Optionally add `BREAKER_MESSAGES_PER_HOUR`.

Production must use **HTTPS**. The device credential is sent on registration, updates and "delete my data"; it is a bearer secret.

Client IPs: the app ignores `X-Forwarded-For`, `X-Real-IP` and `Forwarded` (`strip_forwarded_client` in `app/main.py`), and uvicorn runs with `--no-access-log`. Scalingo's own router terminates the connections and sees client IPs. What it logs and how long it keeps that is a Scalingo setting and a data-processing-agreement question for the founders. It must be checked; this repo does not control it.

---

## HTTP API

Everything is under `/v3`. The old v1 paths (`/subscribe`, `/notify`, `/update-push-id`, `/inbox`, `/inbox/confirm`) and the v2.1 `/v2` paths are **removed**: an old app build gets a plain `404 {"detail": "Not Found"}`. Only `GET /health` lives outside `/v3`.

All ids and secrets are **64 lowercase hex characters** (32 random bytes). Every box and payload is **exactly 380 standard-Base64 characters** (a padded 284-byte message), so length never reveals what a value is. Bodies refuse unknown fields; lists must hold unique ids. Keys, box format and test vectors: [docs/CRYPTO.md](docs/CRYPTO.md) section 5.

| Route | Body | Answer |
|---|---|---|
| `GET /health` | | `200 {"status":"ok"}`, or `503 {"status":"unavailable"}` when the database does not answer within 2 s |
| `POST /v3/devices` | `{device_id, device_credential, push_token, platform, lang?}` | `200 {"status":"ok"}`; `403 device_mismatch`; `503 busy` for a new device while over the hourly limit |
| `DELETE /v3/devices` | `{device_id, device_credential, inboxes: [{inbox_id, inbox_secret}]}` (0-100) | `200 {"status":"ok"}` and the device, those inboxes and their messages are gone; `403 device_mismatch` (unknown and wrong are the same); `403 unknown_inbox` deletes nothing |
| `POST /v3/inboxes` | `{inbox_id, inbox_secret}` | `200 {"status":"ok"}` (an existing id is never changed); `503 busy` |
| `DELETE /v3/inboxes` | `{inboxes: [{inbox_id, inbox_secret}]}` (1-100) | `200 {"status":"ok","deleted":n}`: every listed inbox whose secret matches, and its messages, are gone. No device credential. A wrong secret or an unknown id is not an error: it counts 0, so a repeat after a lost answer is safe |
| `POST /v3/cards` | `{route_id, pickup_secret, box}` | `200 {"status":"waiting"}` or `200 {"status":"paired","box":<other box or null>,"alerts":[payload, ...]}` (`alerts` only for the second scanner, and only if there are any); `409 code_in_use` for a full or burned card (one identical answer); `503 busy` |
| `POST /v3/cards/pickup` | `{route_id, pickup_secret}` | `200 {"box":<other box or null>}`; `403 unknown_card` |
| `POST /v3/cards/confirm` | `{route_id, pickup_secret}` | `200 {"status":"ok"}` (a second confirm changes nothing); `403 unknown_card` |
| `POST /v3/cards/withdraw` | `{route_id, pickup_secret}` | `200 {"status":"ok"}`: this phone's box and pickup hash are gone (see "Withdrawing a waiting card"); `403 unknown_card` for an unknown card, a wrong secret and a repeat |
| `POST /v3/cards/alert` | `{route_id, pickup_secret, payload}` | `200 {"status":"left"}`: the alert waits with the card; `200 {"status":"scanned"}`: the partner has scanned, nothing was stored; `403 unknown_card`; `503 busy` |
| `POST /v3/notify` | `{campaign_id, deliveries: [{device_id, inbox_id, payload}]}` (exactly 1) | `200 {"status":"ok"}` (the same for known and unknown inboxes and devices); `409 campaign_already_used`; `503 busy` |
| `POST /v3/inbox` | `{inboxes: [{inbox_id, inbox_secret}], first_open_today?, first_open_this_month?}` (1-100) | `200 {"messages": [{"id", "inbox_id", "enc"}]}`, oldest first, at most 200, deletes nothing; `403 unknown_inbox` |
| `POST /v3/inbox/confirm` | `{inboxes, ids}` (ids 1-200) | `200 {"status":"ok","deleted":n}`; `403 unknown_inbox` |

Other answers: `422` for invalid input (`{"detail": [{"loc", "type", "msg"}]}`; submitted values are never echoed, and a message pydantic would build from the input reads `Invalid value`), `413 {"detail": "body_too_large"}` for a body over 128 KB, and `500 {"detail": "internal_error"}` for an unexpected server error. A request that fails changes nothing. `503 busy` means the global hourly limit is reached: nothing was stored, retry later with the same body.

`platform` is `ios` or `android`. `push_token` must match the platform's format: iOS is hex of even length, 64 to 200 characters; Android is letters, digits and `_ : . -`, 32 to 4096 characters. Anything else gets a 422 with a fixed message. Optional `lang` (`en` default, or `de`) sets the language of the wake-up push text (title "AfterCare"); any other value means English. Omitting it keeps the stored language.

Notify has **no credential**. A reused `campaign_id` is refused with `409`; the server keeps used campaign ids for 30 days, with no device id.

---

## Layout

```
app/main.py              FastAPI app, logging, no access log, shutdown flush of held pushes
app/routes/v3.py         HTTP handlers (thin)
app/services/            v3 flow, devices, circuit breakers, recipient hold (in memory), push (stub/APNs/FCM)
app/cron.py              Daily cleanup of every table at its expiry
migrations/              SQL, applied in order (001-011 are history; 012 drops the v1 and v2.1 tables and creates the v3 tables; 013 stores inbox ids hashed; 014 renames the v3 tables without numbers; 015 adds alerts left with a card)
docs/CRYPTO.md           What the app must do so both sides agree (keys, boxes, hashing, encryption, test vectors)
pyproject.toml, uv.lock  Dependencies (ranges) and the exact pinned versions
```

---

## Licence

[GNU Affero General Public License v3.0](LICENSE). Networked modifications must be shared.
