# AfterCare — app ↔ server crypto contract (v2: every message exactly one size)

The server never sees the raw card token and never decrypts STI types. Phones must hash and encrypt **exactly** as below so both sides interoperate.

Card QR: `https://after-care.eu/connect#et=<base64url(TOKEN)>`  
`TOKEN` = 16 cryptographically random bytes. The fragment is not sent in HTTP logs.

Hex means **lowercase**, no `0x`, no colons.

---

## 1. Values sent to the API

> Removed from the server in v3; kept for reference.

| Field | How to compute |
|---|---|
| `et_hash` | `SHA-256(TOKEN)` as 64 hex chars. Hash the **raw 16 bytes**, not the base64 in the URL. |
| `push_id_hash` | `SHA-256(UTF-8 bytes of the APNs/FCM token string)` as 64 hex. |
| `push_token` | The real APNs/FCM token string (needed to deliver). |
| `device_credential` | 32 random bytes as 64 hex. Create once, store in Keychain / Keystore. Send the hex secret; the server stores `SHA-256(those 32 bytes)`. |
| `platform` | `ios` or `android` |
| `lang` | Optional on `/subscribe` and `/update-push-id`: `en` (default) or `de`, the language of the push text. Anything else means `en`. Not returned by any endpoint. |
| `campaign_id` | New UUID per tap of Notify, sent in ONE request. An id can be used once (`409 campaign_already_used` if repeated). Never retry a failed push yourself: the server retries a failed wake-up push for about a day. The message itself is already safe in the recipient's mailbox for 30 days, whatever happens to the push (`retrying` in the response says how many contacts have not been woken yet). An attempt that reaches nobody (`contacts` is 0) still uses the id and one slot of the budget, so send a new id for any later attempt. |
| `encrypted_payload` | Per card. Exactly 380 Base64 characters. See §2. |

Do not send the raw `TOKEN` to the server.

---

## 2. Encrypting the STI type (per contact)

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

## 3. Notify body (reminder)

> Removed from the server in v3; kept for reference.

```json
{
  "sender_push_id_hash": "<sha256 of this device's push token>",
  "device_credential": "<64 hex>",
  "campaign_id": "<uuid>",
  "deliveries": [
    {
      "et_hash": "<sha256 of this card's TOKEN>",
      "encrypted_payload": "<380 Base64 chars: nonce||ciphertext||tag>"
    }
  ]
}
```

Every notification is sent immediately. There is no scheduling: when a test is reliable again is a clinical question that the recipient's clinic answers, so the server has no timing logic. A delivery with a `scheduled_at` (or any other unknown field) is rejected with `422`. Response: `{"status": "ok", "pushed": n, "retrying": n, "contacts": n, "skipped": [{"et_hash": "...", "reason": "not_subscribed" | "no_recipient"}]}`. Deliveries for codes the sender is not subscribed to are skipped, not rejected; the rest go out.

---

## 4. v2.1 routing (live on the server, not used by the app yet)

> Removed from the server in v3; kept for reference.

v2.1 removes every phone identity from the server. Each card has two **slots** (the two people who scanned it). A slot is proven by a per-phone `slot_secret`. The phone's push address is stored only **sealed** (encrypted with a key the server never stores) and is opened only for the moment of a `/notify`. v1 (§1–§3) keeps working until the app has switched. The endpoints below exist on the server; no app uses them yet.

Hex is lowercase, no `0x`, no colons.

### 4.1 Keys

Card keys come from the card's 16-byte `TOKEN` with HKDF-SHA256 (RFC 5869): IKM = `TOKEN` (the 16 raw bytes), salt absent, which RFC 5869 defines as 32 zero bytes (HashLen), output length 32 bytes, and one `info` label (UTF-8, no terminator) per output.

| Value | `info` | Use |
|---|---|---|
| `route_id` | `aftercare/v2/route` | Sent as 64 hex. Replaces `et_hash`. |
| `box_key` | `aftercare/v2/keybox` | Locks the key box. Never leaves the phones. |
| `msg_key` | `aftercare/v2/msg` | Never leaves the phones. Message payloads use it instead of v1's `enc_key`, with the same padded v2 message plaintext as §2. |

`slot_secret` is 32 bytes per phone per card, sent as 64 hex. The server stores only `SHA-256` of the 32 raw bytes (`slot_hash`, 64 hex). Recommended derivation (phone side):

```
slot_secret = HKDF-SHA256(IKM = install_secret, salt = route_id bytes, info = "aftercare/v2/slot")
```

`install_secret` is 32 random bytes kept in the Keychain/Keystore. The salt is the **32 raw bytes** of `route_id`, not its 64-character hex string. The secret survives a reinstall (Keychain) and two cards still can't be linked.

Each phone seals its push address with a key **of its own**, `own_seal_key`: 32 bytes per phone per card, 64 hex. Recommended derivation (phone side; the server can't tell):

```
own_seal_key = HKDF-SHA256(IKM = install_secret, salt = route_id bytes, info = "aftercare/v2/own-seal")
```

The salt is again the 32 raw bytes of `route_id`. Like `slot_secret`, it survives a reinstall (Keychain) and two cards still can't be linked. It is **fixed for a card**: a phone never picks a new one.

The card-derived seal key row is removed: nothing derives a seal key from the `TOKEN` any more. A phone hands its `own_seal_key` to its partner once, in a key box (below).

### 4.2 Sealed push address

Plaintext is UTF-8 JSON with no whitespace (`separators=(",",":")`), keys in the order `p`, `t`, `l`:

```json
{"p":"ios"|"android","t":"<push token>","l":"en"|"de"}
```

The server accepts any key order; phones must use this one so the test vector reproduces. The JSON is zero-padded (`0x00`) to **exactly 256 bytes**. Cipher: AES-256-GCM with the phone's **own** `own_seal_key`, a fresh random 12-byte nonce, no AAD. `sealed_push` = standard Base64 (with `=` padding) of `nonce || ciphertext || tag` = 12 + 256 + 16 = 284 bytes = always **380 characters**, the same size as a message, so every opaque value looks alike.

The token must pass the server's format rule (`app/push_tokens.py`). A token too long to fit 256 bytes can't be sealed: the JSON overhead is 27 bytes for `ios` and 31 for `android`, so the longest token that fits is 229 (ios) or 225 (android) characters. The ios format rule caps tokens at 200 anyway.

### Key box

A phone gives its partner `own_seal_key` through the server in a **key box**. Plaintext is UTF-8 JSON with no whitespace, `{"k":"<own_seal_key, 64 hex>"}` (72 bytes), zero-padded (`0x00`) to **exactly 256 bytes**. Cipher: AES-256-GCM with `box_key`, a fresh random 12-byte nonce, no AAD. The key box is standard Base64 of `nonce || ciphertext || tag` = 284 bytes = always **380 characters**, like every other opaque value.

Lifecycle: stored when the phone joins, handed to the partner by `/v2/inbox`, deleted by the partner's `/v2/keys/confirm`. It is sent again on reseal only to share again. The server deletes it with the slot (forget, expiry). A forget also deletes the box the partner left for the forgetting phone. On a burned card, a re-scan or reseal stores no box.

**Remaining window.** Until the partner confirms (this includes the time before the partner has joined), a database copy plus the card opens the key box, and so the push address. After the partner confirms, a database copy plus the card opens nothing. After either phone forgets the card, a database copy plus the card opens nothing.

### 4.3 Endpoints

- `POST /v2/slots {route_id, slot_secret, sealed_push, key_box}` → `200` joined or re-scanned (same secret: sealed push and key box replaced, expiry not extended; on a burned card the `key_box` is accepted but not stored); `409 code_in_use` for a full or burned card (identical answer). Optional `new_install: true` bumps a daily counter.
- `POST /v2/slots/reseal {cards:[{route_id, slot_secret, sealed_push, key_box?}]}` (≤ 100): new push token or language. Clears the slot's dead mark. A `key_box`, when present, replaces the stored one (share again); absent or `null` leaves it alone. On a burned card the `key_box` is accepted but not stored.
- `POST /v2/notify {campaign_id, deliveries:[{route_id, slot_secret, seal_key, payload}]}` (`seal_key` carries the **partner's** own seal key, taken from the key box): unique `route_id`s, ≤ 100 deliveries, exact lengths. One transaction claims the campaign id, checks each sender slot by (`route_id`, `slot_hash`), bumps its send counters (`429` when over the per-card limit: **2 per day and 4 per 30 days per slot**), and stores a mailbox row for the other slot if there is one. After commit, it opens each recipient's seal and wakes it. Response `{status, sent, waiting}`. `409 campaign_already_used` on a reused campaign id: the app treats it as "already sent".
- `POST /v2/inbox {cards:[{route_id, slot_secret}], first_open_today?, first_open_this_month?}` → `{notifications:[{id, enc}], cards:[{route_id, connected, partner_key_box}]}`. `partner_key_box` is the **other** slot's key box, or `null` when there is no partner or nothing is waiting; a phone never gets its own box back. The two optional booleans bump daily counters only.
- `POST /v2/inbox/confirm {cards:[…], ids:[…]}`: deletes only ids that belong to the proven slots.
- `POST /v2/keys/confirm {cards:[{route_id, slot_secret}]}` → `200 {"status":"ok"}`: after proving every card, deletes the **other** slot's key box. Idempotent: when nothing waits it is still `200`. There is deliberately no count, because a count would tell whether a partner exists (`/v2/inbox` already tells the card holder).
- `POST /v2/forget {cards:[…]}`: burns each route, deletes each slot (its mailbox cascades) and deletes the key box waiting for the caller on the partner's slot.

All v2 paths live under `/v2` (v1 owns `/notify` and `/inbox` until it is removed). Bodies refuse unknown fields. `route_id`, `slot_secret` and `seal_key` are exactly 64 lowercase hex; `sealed_push`, `key_box` and `payload` are exactly 380 Base64 characters; `route_id` is unique within every card list; card lists hold 1–100 entries and `ids` 1–200.

Answers (`detail` is fixed text and never quotes input):

| Status | `detail` | Meaning |
|---|---|---|
| 403 | `unknown_card` | A card is not proven: no slot with (`route_id`, `slot_hash`). A wrong secret and an unknown route give the same answer. Any unproven card fails the whole request; nothing changes. |
| 409 | `code_in_use` | Join refused: the card is full or burned (one identical answer). |
| 409 | `campaign_already_used` | The `campaign_id` was already used. |
| 429 | `send_limit` | A sender slot is over its limit. |
| 422 | (validation list) | Validation failed. Values are never echoed. |
| 413 | `body_too_large` | Request body over the size cap. |
| 503 | `busy` | The server is refusing new cards or notifies for the rest of this hour (global limit). Nothing changed; retry later. |

### 4.4 Phone-side rules

- Derive `slot_secret` as in §4.1.
- Send scans one at a time as they happen, never batched: rows written in one transaction sit together in a backup.
- For the same reason, send `/v2/slots/reseal`, `/v2/forget` and `/v2/keys/confirm` with **one card per request**, even though the server accepts up to 100. A list of a phone's cards in one request is written in one transaction.
- A `409` to a resent `campaign_id` means the earlier send went through.
- On `503 busy`, nothing was stored: retry later with the same body and the same `campaign_id`.
- Call `/v2/slots/reseal` when the push token or language changes.
- Send the usage booleans at most once per day / month.
- Use a fresh random 12-byte nonce for every seal, key box and message. Both phones on a card share `msg_key` and `box_key`, so a reused nonce breaks AES-GCM. The vector nonces below are for tests only.
- Store the partner's key (Keychain) **before** calling `/v2/keys/confirm`.
- A box can arrive again after you confirmed (the partner shared it again). Overwrite the stored key and confirm again.
- Send `key_box` on reseal only to share again; it reopens the window until the partner confirms.
- Notify with the partner's key, never your own.

### 4.5 Test vectors

Checked by `tests/test_v2_contract.py`, which recomputes every value and fails if this section and the maths drift apart.

- `TOKEN` = `000102030405060708090a0b0c0d0e0f`
- `route_id` = `7a4626761e714da82b642e9e700c6c96149003b47a360cc7a36568c0e5cedfd0`
- `box_key` = `06cea07e18e7ded32a7300b5d327c1fea87d43c6235e0b9af249f41270f7299d`
- `msg_key` = `45948aa1f2bf3af95770c57fd502e27f43e63756100406aac6862a780889f233`
- `install_secret` = `202122232425262728292a2b2c2d2e2f303132333435363738393a3b3c3d3e3f`
- `slot_secret` = `811ebc9091ea9e63aeccbcbdbb6571ca4b0af91b5e3be408073e08b4fa8eaae7`
- `own_seal_key` = `ca146799348592b6e94ef926a1fe2757cb89a5bb2e28341cb050df5ae5d92f3a`
- `slot_hash` = `22cddc42ca0f0cfa4959482778b43a7780f3c09a30eb5ed559d9a0980a01c2bc`
- key box nonce = `c0c1c2c3c4c5c6c7c8c9cacb`
- key box plaintext (72 bytes), then 184 zero bytes:

```
{"k":"ca146799348592b6e94ef926a1fe2757cb89a5bb2e28341cb050df5ae5d92f3a"}
```

- `key_box`:

```
wMHCw8TFxsfIycrL2QBa1cfyn6fIkBEj2mkBpWprUaRvTKkefCX92gVdfiebxutEgpOfriOf/tabEEdnGr51oFLRS77YnQW9rpMyHUnGM4TYpxIuB5SUeWwg0r2aBX9BlsuZM48XHqf0qyuqx6if32TUblq4s8mK/9RgqLwI6UazW+N0x4aQIEa0K8Yj0pq0KbCr65sXyfAofM4yfyT8Vs6wT9QFe07V98u2BWz2L6rmhgSHAgzhKMgstrvwVD4/lhdrvjHosXNeW4AqR3fS4luUvdTvUbPouEgzDSgSbW0fZpdKkat/uEbV5UP+AxPMWD/MJqTjP5bkJsgG+zxG9L/hyGXHoTCdaAC8Mr8gsr0EZWpoy+H6hYfRnh0=
```

- sealed push nonce = `b0b1b2b3b4b5b6b7b8b9babb`, sealed with `own_seal_key`
- sealed JSON (91 bytes), then 165 zero bytes:

```
{"p":"ios","t":"abababababababababababababababababababababababababababababababab","l":"de"}
```

- `sealed_push`:

```
sLGys7S1tre4ubq76b4pTg2MWMtWKGIsD3d3czUZBn3KaX8cMXbV2sJFyI1equ7IwbRZwLgc45PoI9srW/peiCivs1XI3Haw0g+Jmsge0146mZh7mURJerU5Dy7B4Lroh6oiBYPh+6EipAiWlCw1kx7GNVIi6EB4CW9ZN9T0XCch2nvXIGwQ+VEzA7KjX8XwTdf5jMAiObk/u9nHsTFgrXWIhjmeuy6i6Hgch5GIumjoedR+00bKRtcGf+nEv2tVzv2LXUW4h29XaCbTJ8u9wzWP5BaG8Ss8ToiF4M87NfJO2mIx3oly2QS2xJNwMefdLdifOVXajyVUgeeITQuCyL1BEUhFUp1mkTD8Mm5YKssuKnK1osZDcEtjAa8=
```

---

## 5. v3 matching

v3 is the only contract the server speaks. After both phones have received each other's contact and confirmed, the server holds nothing that links the two people, a phone to a card, or one inbox to another. The server has **no sender credential** on notify and keeps no sender counts: this is a founders' decision, and the app must carry its own sender limit.

The app sends **one delivery per notify request**, one card or inbox per write request, even though the server accepts up to 100 deliveries. Rows written in one transaction sit together in a backup, so a request with five deliveries would link five inboxes as "same sender".

Hex is lowercase, no `0x`, no colons.

### 5.1 Keys

Card keys come from the card's 16-byte `TOKEN` with HKDF-SHA256 (RFC 5869): IKM = `TOKEN` (the 16 raw bytes), salt absent (32 zero bytes), output 32 bytes, one `info` label (UTF-8, no terminator) per output, exactly as in §4.1.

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

What the server stores: `SHA-256` of the 32 raw bytes for `device_id`, `device_credential`, `pickup_secret` and `inbox_secret`, and for `route_id` once the card is burned. It keeps `route_id` itself only while the card waits, and `inbox_id` itself because it is the address messages are stored under.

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
7. The recipient fetches with `POST /v3/inbox`, decrypts, stores, then calls `POST /v3/inbox/confirm`.

### 5.4 Endpoints

Bodies refuse unknown fields. Every id and secret is exactly 64 lowercase hex. Every box and payload is exactly 380 Base64 characters. Lists hold unique ids.

| Endpoint | Body | Success | Refusals |
|---|---|---|---|
| `POST /v3/devices` | `device_id, device_credential, push_token, platform, lang?` | `{"status":"ok"}` | `403 device_mismatch`, `503 busy` (new device while over the hourly limit) |
| `DELETE /v3/devices` | `device_id, device_credential, inboxes:[{inbox_id, inbox_secret}]` (0–100) | `{"status":"ok"}` | `403 device_mismatch` (unknown and wrong give one answer), `403 unknown_inbox` (nothing deleted) |
| `POST /v3/inboxes` | `inbox_id, inbox_secret` | `{"status":"ok"}` | `503 busy` |
| `POST /v3/cards` | `route_id, pickup_secret, box` | `{"status":"waiting"}` or `{"status":"paired","box":<other box or null>}` | `409 code_in_use`, `503 busy` |
| `POST /v3/cards/pickup` | `route_id, pickup_secret` | `{"box":<other box or null>}` | `403 unknown_card` |
| `POST /v3/cards/confirm` | `route_id, pickup_secret` | `{"status":"ok"}` | `403 unknown_card` |
| `POST /v3/notify` | `campaign_id, deliveries:[{device_id, inbox_id, payload}]` (1–100) | `{"status":"ok"}` | `409 campaign_already_used`, `503 busy` |
| `POST /v3/inbox` | `inboxes:[{inbox_id, inbox_secret}]` (1–100), `first_open_today?`, `first_open_this_month?` | `{"messages":[{"id","inbox_id","enc"}]}` (at most 200, oldest first) | `403 unknown_inbox` |
| `POST /v3/inbox/confirm` | `inboxes:[…]`, `ids:[uuid]` (1–200) | `{"status":"ok","deleted":n}` | `403 unknown_inbox` |

Every endpoint can also answer `422` (validation list, values never echoed) and `413` (`body_too_large`). `detail` is fixed text and never quotes input.

Notes:

- `POST /v3/devices` registers a new device or updates the token, platform and language of an existing one when the credential matches. An omitted `lang` means `en` for a new device and keeps the stored value for an existing one. Call it at every launch (at most once a day): it refreshes the 180-day unseen timer.
- `POST /v3/cards`: a re-scan with the same `pickup_secret` replaces the stored box only while the partner has not joined. A burned card and a full card give one identical `409 code_in_use`.
- `pickup` and `confirm`: a wrong secret and an unknown card give the same `403 unknown_card`. A second confirm changes nothing. A `403 unknown_card` after both phones have confirmed means the swap is done.
- `POST /v3/notify`: no credential. A reused `campaign_id` answers `409`; treat it as "already sent". A delivery to an unknown inbox or device gets the same `200` as any other. On `503 busy` nothing was stored: retry later with the same body and campaign id. A failed wake-up push is not retried; the message waits in the inbox for 30 days.
- `POST /v3/inbox` and `/v3/inbox/confirm`: any unproven inbox fails the whole request and nothing changes. Wrong secret and unknown inbox give the same answer.

### 5.5 Phone-side rules

- One delivery per notify request; one card or inbox per write request.
- Call `POST /v3/devices` at every launch, at most once a day.
- Call `POST /v3/inboxes` before the card scan.
- Confirm only after storing the received box.
- Use a fresh random 12-byte nonce for every box and message. Both phones on a card share `match_key` and `msg_key`, so a reused nonce breaks AES-GCM. The nonce below is for tests only.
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
