# AfterCare — app ↔ server crypto contract (v3: matching; every message exactly one size)

The server never sees the raw card token and never decrypts STI types. Phones must hash and encrypt **exactly** as below so both sides interoperate. The contract the server speaks is §5 (v3); v1 and v2.1 are removed.

Card QR: `https://after-care.eu/connect#et=<base64url(TOKEN)>`  
`TOKEN` = 16 cryptographically random bytes. The fragment is not sent in HTTP logs.

Hex means **lowercase**, no `0x`, no colons.

---

## 1. v1 values (removed)

> Removed from the server in v3; kept for reference.

v1 sent `et_hash` (`SHA-256(TOKEN)`), `push_id_hash`, a device credential and a `campaign_id` per tap. None of these exist on the server any more. The only parts still in use are the 380-character message size and the padded plaintext in §2. The v3 values are in §5.

---

## 2. Encrypting the STI type (per contact)

> v3 keeps this plaintext, padding and size. Only the key differs: v3 uses `msg_key` from §5.1 instead of the v1 key below, and delivers payloads through `/v3/notify` and `/v3/inbox` (§5.4). The v1 key and the v1 inbox endpoints at the end of this section are removed from the server.

Each card has its **own** `TOKEN`. Encrypt separately for each `et_hash`.

**Plaintext** (UTF-8 JSON, no whitespace, keys in this order), then zero bytes (`0x00`) up to **exactly 256 bytes**:

```json
{"v":2,"id":"<22 chars>","d":"YYYY-MM-DD","sti":["<id>","<id>"]}
```

- `id`: 16 random bytes, base64url without padding (22 chars). Lets the app tell two messages apart.
- `d`: the UTC date the sender tapped Notify. It is a send date, not a clinical date (when an exposure happened or a test is due is a question for the recipient's clinic).
- `sti`: a non-empty list of the app's STI string ids (a list so one message can carry co-infections). The ids are defined by the app (`src/sti.ts` in the app repo); the server never sees or validates them.

Every message is padded to the same size, so the ciphertext length never reveals which STI it is about. With a 12-byte nonce and a 16-byte tag, every `encrypted_payload` is 12 + 256 + 16 = 284 bytes, which is **exactly 380 standard-Base64 characters** (with `=` padding). The server refuses any other value with `422` (type `value_error`, fixed message, the value is never echoed): wrong length, a character outside `A-Z a-z 0-9 + /`, `=` anywhere but the end, or a string that does not decode to 284 bytes.

**Reading:** after decrypting, strip the trailing zero bytes and parse the JSON. A v2 message must be exactly 256 bytes with only zeros after the JSON. For a transition period phones also accept legacy unpadded v1 (`{"v":1,"sti":"gonorrhoea"}`); phones only send v2. The server never sends anything but the string the sender stored.

**Key** (AES-256, 32 bytes) — must **not** be `SHA-256(TOKEN)` alone. That value is `et_hash`; the server has it and could decrypt.

```
enc_key = SHA-256(  UTF-8("aftercare-enc-v1")  ||  TOKEN  )
```

`||` is byte concatenation. `TOKEN` is the 16 raw bytes.

**Cipher:** AES-256-GCM.

- 12-byte random nonce
- No extra AAD
- `encrypted_payload` = standard Base64 (with `=` padding) of `nonce || ciphertext || 16-byte tag`

The partner decrypts with the same `TOKEN` from their scan. Lock screen stays generic; show `sti` only inside the app after biometric unlock.

### Test vector

Checked by `tests/test_payload_size.py`, which also fails if this section and the test drift apart.

- `TOKEN` = `000102030405060708090a0b0c0d0e0f`
- nonce = `a0a1a2a3a4a5a6a7a8a9aaab`
- message id bytes = `404142434445464748494a4b4c4d4e4f`
- date = `2026-11-04`, `sti` = `["gonorrhoea","hiv"]`
- JSON (81 bytes), then 175 zero bytes:

```
{"v":2,"id":"QEFCQ0RFRkdISUpLTE1OTw","d":"2026-11-04","sti":["gonorrhoea","hiv"]}
```

- `encrypted_payload`:

```
oKGio6SlpqeoqaqrHjn3jZsQ/uuY91afMvEAPlnWO9N/MIuDIrsLhRnYppG1EXjRBY0qzFXOXBs+bsaTmS1ygZCVHejLeeHeACFYQEQVf3aFyYS8k+12fP8eJUdgjxAn4qTKyF8Fa5MuFoifKTOo4WSfRXFgr1Z4FCFm8YLy/mjZbrNM/ylbR/rtJYqQXi77wwkCmkWvcDVqsF2ZohSiIS9lqUfYrcpamjR+cUw0c2c+FTDjGTD50Eo9aH5Ij26tupHIxMOo4wq/8vl6uqJVGMNHIK68YFt+zN5F4KtVLFPWpJ1vQisuEf05o7JpBrmnjwOb5aS9sARhup7mkkjg6+NqdxwPhfm8BSygs50Q3NNJK5V0124hcLHwNUk=
```

The push does **not** carry the ciphertext (no `enc`, no `more`). It only wakes the phone with the generic lock-screen text. The ciphertext waits on the server in the recipient's mailbox; the app collects it:

- `POST /inbox` with `{push_id_hash, device_credential}` returns `{"notifications": [{"id": "<uuid>", "enc": "<the Base64 string the sender put in encrypted_payload>"}]}`, oldest first, at most 200 per call. It deletes nothing.
- The app decrypts each `enc` with the key from the matching card, stores the result on the phone, and only then calls `POST /inbox/confirm` with `{push_id_hash, device_credential, ids: ["<uuid>", ...]}` (1 to 200 ids). Only confirmed messages are deleted.
- Fetch on every app open, on a tapped or foreground push, and again after confirming (there may be more than 200). A message nobody fetches is deleted after 30 days.
- If one person is reached through several of the sender's codes, they get one push but several messages. The app must try each card key on each message and show each STI once.
- `/dev/inbox` no longer exists. `/inbox` works in every mode, including stub mode.

---

## 3. v1 notify body (removed)

> Removed from the server in v3; kept for reference.

The v1 notify body, its sender credential, its limits per sender and its response are gone. v3 notify is in §5.4: it carries no sender credential and the server keeps no sender counts.

---

## 4. v2.1 routing (removed)

> Removed from the server in v3; kept for reference.

v2.1 (slots, sealed push addresses, key boxes, `/v2` routes) is gone; its tables are dropped by migration 012. The v3 matching contract in §5 replaces it. Its HKDF construction (§4.1 in earlier versions) is reused unchanged: HKDF-SHA256, IKM = `TOKEN`, salt absent, 32-byte output, one `info` label per key.

---

## 5. v3 matching

v3 is the only contract the server speaks. After both phones have received each other's contact and confirmed, the server holds nothing that links the two people, a phone to a card, or one inbox to another. The server has **no sender credential** on notify and keeps no sender counts: this is a founders' decision, and the app must carry its own sender limit.

The app sends **one delivery per notify request** (the server refuses more), and one card or inbox per write request. Rows written in one transaction share a transaction id and sit side by side on disk, so a request with five deliveries would link five inboxes as "same sender". Separate requests sent back to back still get consecutive transaction ids and adjacent rows, so the separation only helps if the app also spaces its sends out in time (README, "One delivery per request").

Hex is lowercase, no `0x`, no colons.

### 5.1 Keys

Card keys come from the card's 16-byte `TOKEN` with HKDF-SHA256 (RFC 5869): IKM = `TOKEN` (the 16 raw bytes), salt absent (32 zero bytes), output 32 bytes, one `info` label (UTF-8, no terminator) per output (the same construction v2.1 used).

| Value | `info` | Use |
|---|---|---|
| `route_id` | `aftercare/v3/route` | Sent as 64 hex. Finds the card on the second scan. |
| `match_key` | `aftercare/v3/match` | Locks the boxes. Never leaves the phones. |
| `msg_key` | `aftercare/v3/msg` | Encrypts alert payloads with §2's padded 256-byte plaintext (same size, same layout, AES-256-GCM, no AAD). Never leaves the phones. |

Recommended phone-side derivation of the pickup secret (the server only checks it):

```
pickup_secret = HKDF-SHA256(IKM = install_secret, salt = route_id bytes, info = "aftercare/v3/pickup")
```

The salt is the **32 raw bytes** of `route_id`, not its hex. `install_secret` is 32 random bytes kept in the Keychain/Keystore.

Phone-held randoms: `device_id`, `device_credential`, `inbox_id` and `inbox_secret` are each 32 random bytes sent as 64 hex. Use a new `inbox_id` and `inbox_secret` for every pairing. After "delete my data", the phone makes a new `device_id`.

What the server stores: `SHA-256` of the 32 raw bytes for `device_id`, `device_credential`, `pickup_secret` and `inbox_secret`, and for `route_id` once the card is burned. It keeps `route_id` itself only while the card waits, and `inbox_id` as `SHA-256` of its 32 raw bytes too: the phone sends the raw id with each request, so the server never needs to store it.

### 5.2 Box

A box carries a phone's address to its partner. Plaintext is UTF-8 JSON with no whitespace, keys in this order, then zero bytes (`0x00`) up to **exactly 256 bytes**:

```json
{"device_id":"<64 hex>","inbox_id":"<64 hex>"}
```

Cipher: AES-256-GCM with `match_key`, a fresh random 12-byte nonce, no AAD. The box is standard Base64 (with `=` padding) of `nonce || ciphertext || tag` = 284 bytes = always **380 characters**, like every other opaque value. A message `payload` is the same size, made as in §2 with `msg_key`.

### 5.3 Flow

1. The phone calls `POST /v3/devices` (registers or refreshes) and `POST /v3/inboxes` (a new inbox for this pairing) **before** the scan.
2. First scan: `POST /v3/cards` stores the phone's box and answers `waiting`.
3. Second scan: `POST /v3/cards` answers `paired` with the first phone's box, stores the second box and burns the card.
4. The first phone learns of the exchange with `POST /v3/cards/pickup` and gets the second box.
5. Each phone stores the box it received, then calls `POST /v3/cards/confirm`. That deletes the box it received. The card row is deleted when both have confirmed.
6. To alert a partner, the sender calls `POST /v3/notify` with the partner's `device_id` and `inbox_id` from the box. The server stores the payload under `inbox_id` and wakes `device_id`.
   If the partner has not scanned yet, the sender calls `POST /v3/cards/alert` with the same kind of payload. The server keeps it with the card and hands it over in the answer to the second scan (`alerts`). The second phone stores it, then `confirm` deletes it together with the box.
7. The recipient fetches with `POST /v3/inbox`, decrypts, stores, then calls `POST /v3/inbox/confirm`.

### 5.4 Endpoints

Bodies refuse unknown fields. Every id and secret is exactly 64 lowercase hex. Every box and payload is exactly 380 Base64 characters. Lists hold unique ids.

| Endpoint | Body | Success | Refusals |
|---|---|---|---|
| `POST /v3/devices` | `device_id, device_credential, push_token, platform, lang?` | `{"status":"ok"}` | `403 device_mismatch`, `503 busy` (new device while over the hourly limit) |
| `DELETE /v3/devices` | `device_id, device_credential, inboxes:[{inbox_id, inbox_secret}]` (0–100) | `{"status":"ok"}` | `403 device_mismatch` (unknown and wrong give one answer), `403 unknown_inbox` (nothing deleted) |
| `POST /v3/inboxes` | `inbox_id, inbox_secret` | `{"status":"ok"}` | `503 busy` |
| `DELETE /v3/inboxes` | `inboxes:[{inbox_id, inbox_secret}]` (1–100) | `{"status":"ok","deleted":n}` | none for a wrong secret or an unknown id (they count 0) |
| `POST /v3/cards` | `route_id, pickup_secret, box` | `{"status":"waiting"}` or `{"status":"paired","box":<other box or null>,"alerts":[payload,…]}` (`alerts` only for the second scanner, and only when there are any) | `409 code_in_use`, `503 busy` |
| `POST /v3/cards/pickup` | `route_id, pickup_secret` | `{"box":<other box or null>}` | `403 unknown_card` |
| `POST /v3/cards/confirm` | `route_id, pickup_secret` | `{"status":"ok"}` | `403 unknown_card` |
| `POST /v3/cards/withdraw` | `route_id, pickup_secret` | `{"status":"ok"}` | `403 unknown_card` |
| `POST /v3/cards/alert` | `route_id, pickup_secret, payload` | `{"status":"left"}` or `{"status":"scanned"}` | `403 unknown_card`, `503 busy` |
| `POST /v3/notify` | `campaign_id, deliveries:[{device_id, inbox_id, payload}]` (exactly 1) | `{"status":"ok"}` | `409 campaign_already_used`, `503 busy` |
| `POST /v3/inbox` | `inboxes:[{inbox_id, inbox_secret}]` (1–100), `first_open_today?`, `first_open_this_month?` | `{"messages":[{"id","inbox_id","enc"}]}` (at most 200, oldest first) | `403 unknown_inbox` |
| `POST /v3/inbox/confirm` | `inboxes:[…]`, `ids:[uuid]` (1–200) | `{"status":"ok","deleted":n}` | `403 unknown_inbox` |

Every endpoint can also answer `422` (validation list, values never echoed) and `413` (`body_too_large`). `detail` is fixed text and never quotes input.

Notes:

- `POST /v3/devices` registers a new device or updates the token, platform and language of an existing one when the credential matches. An omitted `lang` means `en` for a new device and keeps the stored value for an existing one. Call it at every launch (at most once a day): it refreshes the 180-day unseen timer.
- `POST /v3/cards`: a re-scan with the same `pickup_secret` replaces the stored box only while the partner has not joined. A burned card and a full card give one identical `409 code_in_use`.
- `pickup` and `confirm`: a wrong secret and an unknown card give the same `403 unknown_card`. A second confirm changes nothing. A `403 unknown_card` after both phones have confirmed means the swap is done.
- `POST /v3/cards/withdraw`: the phone takes its own box back; one card per request. If the partner has not scanned, the row is deleted and the card is not burned, so it can be used again. If the partner has scanned, only this phone's box and pickup hash are deleted and the card stays burned (the second scan burned it; a withdrawal never reopens it). The partner keeps its own box, and its `pickup` then answers `{"box":null}`. An unknown card, a wrong secret and a repeated withdrawal all give the same `403 unknown_card`.
- `POST /v3/cards/alert`: one alert per request. `left` means it waits with the card; the same payload sent again after a lost answer is stored once. `scanned` means the partner has already scanned and nothing was stored: collect the box and use `notify`. A card holds at most 10 alerts (`CARD_MAX_ALERTS`); more are dropped with the same `left`. They expire after 30 days, and either phone's withdrawal deletes them. The server sends no push for them.
- `DELETE /v3/inboxes`: deletes each listed inbox whose secret matches, with its messages. There is no device credential, because no inbox is linked to a device. Nothing is refused for a wrong secret or an unknown id: it counts 0 in `deleted`, so the same batch can be sent again after a lost answer. It is the way to erase more than 100 inboxes, which `DELETE /v3/devices` cannot take in one request.
- `POST /v3/notify`: no credential. A reused `campaign_id` answers `409`; treat it as "already sent". A delivery to an unknown inbox or device, or to an inbox that already holds 50 unread messages (the server drops it), gets the same `200` as any other. On `503 busy` nothing was stored: retry later with the same body and campaign id. A failed wake-up push is not retried; the message waits in the inbox for 30 days.
- `POST /v3/inbox` and `/v3/inbox/confirm`: any unproven inbox fails the whole request and nothing changes. Wrong secret and unknown inbox give the same answer.

### 5.5 Phone-side rules

- One delivery per notify request (the server answers `422` to more); one card or inbox per write request. Back-to-back requests still sit next to each other in the database, so spacing them out in time is what adds privacy.
- Call `POST /v3/devices` at every launch, at most once a day.
- Call `POST /v3/inboxes` before the card scan.
- Confirm only after storing the received box and any `alerts` that came with it.
- Hold alerts that came with a scan back for a random 2 to 24 hours before showing them, except HIV and mpox alerts while prevention can still help (72 hours, 14 days). For that, an alert left with a card may carry one more field, last in the JSON: `"by":"YYYY-MM-DD"`, the UTC day the sender saved the card. It is sent only for these two infections and only while the time has not run out. The padded size stays 256 bytes, so the server cannot tell.
- Use a fresh random 12-byte nonce for every box and message. Both phones on a card share `match_key` and `msg_key`, so a reused nonce breaks AES-GCM. The nonce below is for tests only.
- "Delete my data", in this order: `POST /v3/cards/withdraw` for each card still waiting (one per request); `DELETE /v3/inboxes` for every inbox in batches of at most 100; then `DELETE /v3/devices` with `inboxes: []`. Do not list inboxes in the last call that were already deleted: an unproven inbox fails that request with `403 unknown_inbox` and deletes nothing. A row whose secret the phone no longer holds cannot be removed and expires after 180 days.
- Drop alerts that no card's `msg_key` opens. Deduplicate on the message id and the STI: the server does not deduplicate.
- The app carries the only sender limit. The server counts no sender.

### 5.6 Test vectors

Checked by `tests/test_v3_contract.py`, which recomputes every value and fails if this section and the maths drift apart.

- `TOKEN` = `000102030405060708090a0b0c0d0e0f`
- `route_id` = `8f71f3e0614468976db5ec8d94a6d4f4b9434c8c6970b362e2ac6d7dd8f5aa28`
- `match_key` = `9c5c25f6766744ddb38d5771152b2240bc6cc6c3448d03e92e615e80dcd68489`
- `msg_key` = `4d32b6071507cd4c3fe9aa2012afe3f90ca66556a25145173c475f1323b1375c`
- `install_secret` = `202122232425262728292a2b2c2d2e2f303132333435363738393a3b3c3d3e3f`
- `pickup_secret` = `ef4673368ad0e09e3b8086bc54891c81cd3a5788c126f2053af054b3efdcdb44`
- `pickup_hash` = `d0fbc1ff569d56d3a639abfec948e38942ab57f6d8af381b72a9e14e8a22738c`
- `route_id_hash` = `14232990fb973e321f0e268358d2db997a3de1073202647124fed713385bbd5e`
- `device_id` = `404142434445464748494a4b4c4d4e4f505152535455565758595a5b5c5d5e5f`
- `inbox_id` = `606162636465666768696a6b6c6d6e6f707172737475767778797a7b7c7d7e7f`
- box nonce = `d0d1d2d3d4d5d6d7d8d9dadb`
- box plaintext (158 bytes), then 98 zero bytes:

```
{"device_id":"404142434445464748494a4b4c4d4e4f505152535455565758595a5b5c5d5e5f","inbox_id":"606162636465666768696a6b6c6d6e6f707172737475767778797a7b7c7d7e7f"}
```

- `box`:

```
0NHS09TV1tfY2drbZe4W/+hB+HVUm0kEYnq8+56EQVYD/z3rgr94JafokbGvzI72Pj8dyzgIbSuyB7605nBd5Npj4v3x2YnoC1nmR+2C8INbMvAOK+4fJT8qeiOWI6QTD0ZabZ1cCoHKIr82W1mzl6cOGXEJu9hAYUanMTYm375+9yzX5W/PBfVLYWSEWP9zk7DkU/9jvKJNM4dkJY83KL+TzeN/UiojZG1a1ZTUYrRQhKTxd7iw3YEFn3+4PCTwiKjXhOMwfguWHH7sC+ICh/qDEytytlAEHZg/Puc8KyfTLCrDh165JzaidRyaWoCq9oDICu96YD1G20it6G14515UWPKH202+zgiudcbneFpmnkmqiu+dvEIPp+Q=
```
