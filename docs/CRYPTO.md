# AfterCare — app ↔ server crypto contract (v2: every message exactly one size)

The server never sees the raw card token and never decrypts STI types. Phones must hash and encrypt **exactly** as below so both sides interoperate.

Card QR: `https://after-care.eu/connect#et=<base64url(TOKEN)>`  
`TOKEN` = 16 cryptographically random bytes. The fragment is not sent in HTTP logs.

Hex means **lowercase**, no `0x`, no colons.

---

## 1. Values sent to the API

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
