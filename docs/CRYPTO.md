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
- JSON (80 bytes), then 176 zero bytes:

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
