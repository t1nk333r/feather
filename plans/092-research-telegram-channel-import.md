# Plan 092 (research): Importing apps from other people's Telegram channels

> **Status**: BUILT on 2026-12-10, as sketched in §8 with the operator decisions recorded below. The rest of this note is the research as written before the build.
> **Question**: How should Feather import IPAs and APKs that appear only in Telegram channels it does not own? The operator joins these channels, which may be public or private, with their own Telegram user account. The import must be a new source type for the in-app auto-import jobs, next to GitHub and GitLab. It needs the in-app schedule, the per-app *Run import* button, import history and failure reporting.
> **Date**: 2026-12-10.
> **Method**: Primary sources only:
> - Telegram's own documentation at `core.telegram.org` and `telegram.org`.
> - Library source code. Telethon 1.46.0 and Kurigram 2.2.28 were unpacked and read from their PyPI wheels.
> - PyPI's JSON API (file lists, upload dates, `requires_dist`).
> - The GitHub and Codeberg APIs (archived flag, last push, branches).
> - `pip download --only-binary=:all:` and real installs into scratch CPython 3.11.16 and 3.14.10 venvs.
> - This repo.
>
> Every claim is cited inline. Anything I could not verify in a primary source is marked **UNVERIFIED**. All maintenance facts are as of 2026-12-10.

**Short answer.** Use **Telethon 1.46.0** (MIT, pure Python) with **cryptg 0.6.1**, and run it in a **new opt-in sidecar container**, not inside `app.py`. The sidecar logs in once as the operator's user account and owns the session file in its own volume. It exposes a small read-only HTTP API on the compose network, guarded by a shared token. The app stays the orchestrator. It owns the job, schedule, *Run import*, history and failure reporting. It asks the sidecar which matching documents a channel has, streams the chosen one into `UPLOAD_FOLDER`, and then runs the existing inspector and publish path unchanged. That keeps invariants 3 and 4, *metadata from the binary* and *validate before storing*.

The sidecar is the right home for three reasons:
- **Telethon is asyncio-only.** Its own FAQ calls Flask plus threads "a lot of headaches".
- **Login needs one live client across several HTTP requests.** Telegram binds authorization to the client's `auth_key_id`, and QR login must be *waiting* while the code is scanned.
- **Telegram kills a session that a second connection uses** (`AUTH_KEY_DUPLICATED`). So exactly one process may ever hold the key, and it should not be the web process, which already has `data/` mounted.

Log in with **QR code by default**, with phone code and 2FA as the fallback. The feature defaults off behind `TELEGRAM_CHANNEL_IMPORT`, and every login route is admin-session only.

**The biggest risk is not technical.** The session is full access to the operator's personal account. Telegram says all accounts that use unofficial clients are "automatically put under observation". Republishing other people's files on a public storefront also runs into Telegram's Content Licensing terms and the channel owners' rights, sharpest for channels with content protection on.

---

## 1. Client library choice

### 1a. Comparison

The table uses data fetched on 2026-12-10. *Wheels* means `pip download --no-deps --only-binary=:all: --python-version {311,314} --platform manylinux…x86_64`.

| Library | Last PyPI release | Repo status | Licence | Native? | cp311 / cp314 | Accelerator | Verdict |
|---|---|---|---|---|---|---|---|
| **Telethon** | **1.46.0, 2026-11-17** ([PyPI JSON](https://pypi.org/pypi/telethon/json)) | GitHub `LonamiWebs/Telethon` is **archived**. Its README now reads *"Moved to https://codeberg.org/Lonami/Telethon. The GitHub repository may be deleted in the future."* ([raw README](https://raw.githubusercontent.com/LonamiWebs/Telethon/v1/README.rst)). Codeberg `Lonami/Telethon` is active, default branch `v1`, last commit 2026-12-09 *"Update to layer 237 (#78)"*, after layers 232–236 in Oct–Dec 2026 ([Codeberg API, commits on v1](https://codeberg.org/api/v1/repos/Lonami/Telethon/commits?sha=v1)). | MIT (`license_expression`) | Pure Python, `telethon-1.46.0-py3-none-any.whl`, 0.8 MB | **Both install and import.** Verified by a real install on 3.11.16 and 3.14.10. | **cryptg 0.6.1** (CC0, 2026-11-04) has `cp311` and `cp314` `manylinux_2_28` wheels for x86_64 and aarch64 ([PyPI JSON](https://pypi.org/pypi/cryptg/json)) | **Recommended** |
| Telethon v2 | **Not on PyPI.** The release list has no `2.*` version. | Codeberg branch `v2`, last commit 2026-08-26. The tree adds `Cargo.toml` and `rust/` ([Codeberg contents?ref=v2](https://codeberg.org/api/v1/repos/Lonami/Telethon/contents?ref=v2)). Its README warns about migrating "before its 2.0 version". | MIT/Apache | Rust parts | n/a | n/a | Not usable: unreleased |
| **Kurigram** (Pyrogram fork) | **2.2.28, 2026-11-27** ([PyPI JSON](https://pypi.org/pypi/kurigram/json)), roughly monthly | GitHub `kurigram-org/kurigram`, not archived, pushed 2026-12-09 | LGPL-3.0-or-later | Pure Python wheel, 6.6 MB, `requires_python >=3.10` | Both download | `kuricrypt` 0.1.2 has cp311 and cp314 wheels | Credible runner-up |
| Pyrogram | 2.0.106, **2023-04-30** | GitHub `pyrogram/pyrogram` **archived** | LGPLv3 | Pure | (stale) | TgCrypto | Dead |
| Pyrofork | 2.3.69, 2025-12-10 | GitHub `Mayuri-Chan/pyrofork` **archived** (last push 2026-07-01) | LGPL-3.0 | Pure | n/a | `tgcrypto-pyrofork` 1.2.8 has cp311 and cp314 wheels | Abandoned |
| Hydrogram | 0.2.0, **2024-06-30** (3 releases ever) | GitHub active on `dev` (2026-10-29), but no release in 2.5 years | LGPL-3.0 | Pure | n/a | Its `fast` extra pins **TgCrypto**, which has no cp314 wheel (below) | Stale on PyPI |
| PyroTGFork | 2.2.24.1, 2026-10-04 | GitHub active (2026-12-03) | LGPL-3.0 | Pure | n/a | n/a | Possible, smaller |
| TDLib through `tdjson` | 1.8.72, 2026-12-09 | `tdlib/td` active (BSL-1.0). The `tdjson` binding is a third-party repo (`AYMENJD/tdjson`) that *"bundles prebuilt TDLib binaries"* (its README). | BSL-1.0 / MIT | **Native**, 18.8 MB wheel | cp311 and cp314 wheels exist | Built-in | Heavy; wrappers are third-party (`pytdbot` 0.10.1, `python-telegram` 2.0.0, `aiotdlib` 0.27.6 from 2025-06-08) |
| TgCrypto (accelerator) | 1.2.5, **2022-11-11** | n/a | LGPLv3+ | Native | cp311 **yes**. **cp314: `pip download` fails.** No cp312+ wheels. | n/a | **Breaks invariant 8** |

### 1b. Dependency facts that matter here

- **Telethon's dependencies** are `pyaes`, `rsa`, and `cryptg; extra == "cryptg"` ([PyPI `requires_dist`](https://pypi.org/pypi/telethon/json)). Kurigram's are `pyaes>=1.2.0` and `python-socks[asyncio]`.
- **`pyaes` 1.6.1 (MIT, 2017-09-20) ships only an sdist** (`pyaes-1.6.1.tar.gz`, [PyPI JSON](https://pypi.org/pypi/pyaes/json)). Every Pyrogram fork and Telethon depends on it. It is pure Python and built without a compiler: the scratch installs on 3.11 and 3.14 both succeeded. Taken literally, invariant 8 (*"Every pin in `requirements.txt` must have wheels for cp311 and cp314"*) applies only to `requirements.txt`. This is one more reason to keep these pins out of `requirements.txt` and inside the sidecar's Dockerfile, the way `Dockerfile.bot:8` pins its own `requests`.
- **Telethon picks its AES backend at import time**: cryptg if importable, else libssl through ctypes, else pure-Python pyaes (`telethon/crypto/aes.py:1-26`). Its FAQ: *"Encryption requires a lot of math, and doing it in pure Python is very slow. cryptg … should provide a considerable speed boost."* ([FAQ](https://docs.telethon.dev/en/stable/quick-references/faq.html), "File download is slow").

### 1c. Sync vs asyncio, and how it sits next to Waitress

- Telethon is an asyncio library. `telethon.sync` *"will rewrite all public methods … so they can run the loop on their own if it's not already running"* (`telethon/sync.py` docstring).
- The client binds to its loop. *"The library checks to make sure the loop in use is the same as the one used to initialize everything, and if not, it throws an error."* ([FAQ](https://docs.telethon.dev/en/stable/quick-references/faq.html), "The asyncio event loop must not change after connection").
- The FAQ, under *"Can I use Flask with the library?"*: *"Yes, if you know what you are doing. However, you will probably have a lot of headaches to get threads and asyncio to work together. Instead, consider using Quart."*
- Its asyncio guide: *"the loops themselves are not thread safe … If you're using the Telethon with a library that uses threads, you must be careful to use `threading.Lock` whenever you use the client"* ([Mastering asyncio](https://docs.telethon.dev/en/stable/concepts/asyncio.html), "Can I use threads?").
- Feather is the opposite shape. It is one Waitress process with `WAITRESS_THREADS` (default 8) request threads plus a scheduler thread (`app.py:8099-8113`, `app.py:5263-5273`).

### 1d. Why Telethon over Kurigram

Both have what the design needs:
- QR login: Telethon `qr_login()` (`telethon/client/auth.py:491`), Kurigram `pyrogram/qrlogin.py:32`.
- Sign-in with an explicit `phone_code_hash`: Telethon `auth.py:270-277`, Kurigram `pyrogram/methods/auth/sign_in.py:31-32`.
- Automatic flood sleep below a threshold (§5).
- A pure-Python core with a wheel-backed accelerator for both interpreters.

Telethon wins on four counts:
- **Licence.** It is MIT, against LGPL-3.0.
- **Size.** Its wheel is 0.8 MB against 6.6 MB.
- **Track record.** It has the longest one: 242 PyPI releases.
- **Maintainer statements.** Its documentation states the operational facts this plan depends on: no parallel downloads, the flood semantics, the session contents, account risk. Kurigram's documentation was not audited to the same depth.

Telethon's maintenance risk is real: a single maintainer, and a forge move in 2026. But v1 got six schema-layer updates in the last seven weeks. TDLib is the most complete client, with built-in auth states for email setup (see §2) and its own file manager. It costs an 18.8 MB native binary, a third-party Python binding, and a full message database on disk ([TDLib getting started](https://core.telegram.org/tdlib/getting-started): `database_directory`, `use_message_database`). That is too much machinery for "list recent documents in a few channels and download one".

---

## 2. Login from a web admin UI

### 2a. What Telegram requires

- *"Authorization is associated with a client's encryption key identifier: auth_key_id."* ([User Authorization](https://core.telegram.org/api/auth)). **The code request and the sign-in must therefore come from the same auth key.** In practice that means the same live client or the same session file.
- `auth.sendCode` returns `auth.sentCode` with *"`phone_code_hash` … to be stored and reused in later method calls"* and an optional `timeout` (same page).
- **Third-party apps do not get SMS by default.** *"Currently, only mobile official apps can make use of Firebase SMS authentication … Third-party apps and non-mobile official apps may log in using any of the other code delivery methods (Telegram codes, Fragment codes, email codes, future auth tokens, QR codes, and passkeys)."* For the operator, the code arrives inside their Telegram app (`auth.sentCodeTypeApp`).
- **Telegram may demand email setup.** *"if the user logs in often enough, Telegram will ask the user to verify an email"* (`auth.sentCodeTypeSetUpEmailRequired`) (same page). **Neither Telethon nor Kurigram has a high-level flow for this.** A grep of both packages' `client`/`methods` code finds no handling. Telethon only has the TL type, at `telethon/tl/types/auth.py:845`. QR login avoids `auth.sendCode` entirely.
- **2FA.** `auth.signIn` *"may return an error 400 SESSION_PASSWORD_NEEDED"*, which `auth.checkPassword` with SRP then answers (same page).
- **Errors.**
  - `auth.signIn` lists `PHONE_CODE_EXPIRED`, `PHONE_CODE_INVALID`, `PHONE_CODE_EMPTY`, `PHONE_NUMBER_UNOCCUPIED`, `AUTH_RESTART` and `SIGN_IN_FAILED` ([auth.signIn](https://core.telegram.org/method/auth.signIn)).
  - `auth.sendCode` adds `PHONE_NUMBER_FLOOD` (*"You asked for the code too many times"*), `PHONE_PASSWORD_FLOOD`, `PHONE_NUMBER_BANNED` and `API_ID_PUBLISHED_FLOOD` ([auth.sendCode](https://core.telegram.org/method/auth.sendCode)).
  - Any call may return `420 FLOOD_WAIT_X` (§5).

### 2b. Phone and code, as Telethon exposes it

Each step below is one HTTP round trip from the admin UI to the sidecar.

1. **`send_code_request(phone)`** calls `auth.SendCodeRequest(phone, api_id, api_hash, CodeSettings())`. It retries `AUTH_RESTART` up to three times and stores the hash in the client's memory, in `self._phone_code_hash[phone]` (`telethon/client/auth.py:409-489`). It returns the `SentCode`, so the UI can say where the code went.
2. **`sign_in(phone, code, phone_code_hash=…)`**. When `phone_code_hash` is omitted it falls back to the in-memory value (`auth.py:254-268`, `:330-341`). On `PhoneCodeExpiredError` it drops the cached hash and re-raises (`:358-362`), so the UI must offer "send a new code". It raises `SessionPasswordNeededError` when 2FA is on.
3. **`sign_in(password=…)`** fetches `account.GetPasswordRequest` and sends `auth.CheckPasswordRequest(compute_check(pwd, password))` (`auth.py:342-346`).

Because of §2a, the client that ran step 1 must still exist, unrestarted, for step 2. A long-lived process satisfies that trivially. A per-request client would need the half-authorized session persisted between requests, and the hash kept somewhere. **Hold the hash only in sidecar memory, never on disk**, and let a sidecar restart mean "start login again".

### 2c. QR code (recommended)

- **Telegram's flow** ([Login via QR code](https://core.telegram.org/api/qr-login)):
  - `auth.exportLoginToken` returns a token *"and an expiration date (usually 30 seconds)"*.
  - The client shows `tg://login?token=<base64url>` as a QR code and must call export again when the code expires.
  - When a logged-in app accepts the token, the waiting client *"will receive an `updateLoginToken` update, which should trigger a second call to the `auth.exportLoginToken` method"*. That call returns `auth.loginTokenSuccess`, or `auth.loginTokenMigrateTo`, which is followed by `auth.importLoginToken` on the named DC.
- **Telethon's `QRLogin`** implements exactly this:
  - `recreate()` re-exports, `url` builds the `tg://login` URI, and `expires` is the deadline (`telethon/tl/custom/qrlogin.py`).
  - `wait()` registers a raw handler for `UpdateLoginToken`, then re-exports and handles `LoginTokenMigrateTo` (`qrlogin.py:68-116`).
  - Its docstring: *"This method **must** be called before the QR code is scanned, and must be executing while the QR code is being scanned. Otherwise, the login will not complete."* (`qrlogin.py:74-75`).
  - With 2FA on, `wait` raises `SessionPasswordNeededError`, and you call `sign_in(password=…)` (docstring at `auth.py:524`).
- **Updates must be on.** With `receive_updates=False`, *"event handlers, conversations, and QR login will not work"* (`telethon/client/telegrambaseclient.py:211-218`).

So QR login **needs a client task running for the whole scan window.** A Waitress request thread cannot provide that without blocking for up to 30 seconds per QR refresh. A sidecar with its own event loop can: the UI polls a `GET …/login/qr` status endpoint.

**Why QR should be the default:**
- No phone number or code is typed into Feather.
- It sidesteps the email-setup branch.
- The operator approves on a device they already trust.

The 2FA password, if set, is still typed once.

### 2d. Logout and revocation

- `log_out()` sends `auth.LogOutRequest()`, then disconnects and deletes the session file (`auth.py:531-557`). [auth.logOut](https://core.telegram.org/method/auth.logOut): *"Logs out the user."*
- **Deleting the file is not revocation.** The key stays valid server-side until `auth.logOut` runs or the session is terminated from another device. Plan 012 recorded the same rule in its maintenance notes.
- **From the phone**, the operator lists sessions with `account.getAuthorizations` and terminates one with `account.resetAuthorization(hash)` ([auth §Confirming login](https://core.telegram.org/api/auth)). The `authorization` object carries `device_model`, `app_name`, `api_id`, `ip` and `date_active` ([QR login schema](https://core.telegram.org/api/qr-login)). The sidecar should therefore set `device_model="Feather importer"` so the operator can recognise it. Telethon defaults to `"PC 64bit"` (`telegrambaseclient.py:181-184`, `:361-372`). The official app's menu path (*Settings → Devices*) does not appear in any page I read: **UNVERIFIED** wording.
- **New sessions start unconfirmed.** Other sessions receive `updateNewAuthorization`, and an unconfirmed session *"will be automatically confirmed `authorization_autoconfirm_period` seconds after login"*. The example config shows `604800`, which is 7 days ([auth](https://core.telegram.org/api/auth), [client config](https://core.telegram.org/api/config)). The operator should confirm the session from the phone.
- **After revocation**, every call fails `401` with `AUTH_KEY_UNREGISTERED` or `SESSION_REVOKED` (*"The authorization has been invalidated, because of the user terminating all sessions"*) ([Error handling](https://core.telegram.org/api/errors)). The sidecar must report this as *signed out*, not retry it.

---

## 3. Session storage and security

### 3a. What the session holds

**Telethon's SQLite session** creates these tables (`telethon/sessions/sqlite.py:73-110`):
- `sessions (dc_id, server_address, port, auth_key blob, takeout_id, tmp_auth_key blob)`
- `entities (id, hash, username, phone, name, date)`
- `sent_files`
- `update_state`

Telethon's docs: *"These database files … contain … authorization key so that messages can be encrypted"*, and *"The library will by default too save all the entities (chats and channels with their name and username, and users with the phone too)"* ([Session Files](https://docs.telethon.dev/en/stable/concepts/sessions.html)). So the file is a full credential **and** a cache of personal data about other users. The same page also explains why the cache exists: *"Telegram will not send their access_hash … if it thinks you have already seen them."*

**`StringSession`** packs `dc_id, ip, port, auth_key` into one base64 string (`telethon/sessions/string.py`). Telethon's own warning: *"Keep this string safe! Anyone with this string can use it to login into your account and do anything they want to."* ([Session Files](https://docs.telethon.dev/en/stable/concepts/sessions.html)).

**Telethon never sets a file mode.** `grep chmod|umask` across `telethon/sessions/` finds nothing, so the file inherits the process umask (typically 0644). Kurigram's `sqlite_storage.py` is the same.

### 3b. What an attacker with it can do

The `auth_key` *is* the authorization (§2a). Holding it means acting as the account: reading every chat, sending as the user, and terminating the operator's other sessions, subject to the 24-hour fresh-session rule (`FRESH_RESET_AUTHORISATION_FORBIDDEN`, [account.resetAuthorization](https://core.telegram.org/method/account.resetAuthorization)). The 2FA password still protects changing the password itself. Plan 012 (`plans/012-telegram-ipa-ingest.md`, "The session file is the whole risk") reached the same conclusion: this credential outranks `ADMIN_PASSWORD` and the Garage keys, because it is not scoped to this service.

### 3c. Safe storage

- **Keep it out of `./data`.** `compose.yml:14` bind-mounts all of `./data` into the app container. A session stored there is readable by the web process: one shared admin password, no CSRF tokens (a grep of `app.py` finds none), and `SameSite=Lax` cookies (`app.py:208-213`). A **named volume mounted only into the sidecar** keeps an app compromise from becoming an account compromise. The `telegram-bot-api-data` volume (`compose.yml:51`) is the precedent.
- **Losing the session is cheap.** It means one re-login. Unlike `data/fdroid/keystore.p12`, it needs **no backup**, so do not back it up.
- **The sidecar runs with `umask 077`.** At startup it refuses to run if the session file or its directory is group- or world-accessible, the same rule plan 012 set.
- **Secrets stay out of logs and documents.** The phone number, login code, 2FA password, QR token and session string are **never** logged, put in an exception message, written to `import-history.json`, or put in `source.json`, `/store` or `/api/*` responses. Add `TELEGRAM_READER_TOKEN` to `_redact_secret`'s list (`app.py:55-64`, which already masks `TELEGRAM_API_HASH`).
- **Access hashes are not stored in Feather.** *"Access hashes may not be reused across different accounts or different login/auth sessions of the same account … Clients and client APIs should avoid exposing access hashes to users"* ([Peers § Access hash](https://core.telegram.org/api/peers)). The job stores the channel ID. The sidecar's session cache holds the hash, and a re-login re-learns it from the dialog list.

### 3d. Reusing `TELEGRAM_API_ID` / `TELEGRAM_API_HASH`

- **The existing values already reach the app.** The app container gets the whole `.env` through `env_file` (`compose.yml:21`). The self-hosted Bot API server gets `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` (`compose.yml:47-48`), and so does the bot worker (`scripts/telegram_bot_ingest.py:61-62`).
- **What Telegram says.** *"2.1. You must obtain your own api_id for your application."* ([API Terms](https://core.telegram.org/api/terms)). *"For the moment each number can only have one api_id connected to it."* ([Obtaining api_id](https://core.telegram.org/api/obtaining_api_id)). The operator's existing pair is their own `api_id`, so reusing it for this deployment's user client satisfies 2.1.
- **What Telethon says.** *"You can use this API ID and hash with any phone number or even for bot accounts"*, and *"Remember that your API hash is secret and Telegram won't let you revoke it"* ([Signing In](https://docs.telethon.dev/en/stable/basic/signing-in.html)). That is the library's statement. I found no Telegram page that says, in so many words, that one `api_id` may serve a bot server and a user client at once: **UNVERIFIED**, though nothing forbids it.
- **The one hard constraint.** Never use a sample or published `api_id`. *"using it for anything but testing purposes will result in the API_ID_PUBLISHED_FLOOD error"* (Obtaining api_id). The sidecar should receive only these two variables plus its own token, not the whole `.env`. That copies the F-Droid sidecar's starved environment (`compose.yml:144-149`).

---

## 4. Reading channels and downloading files

### 4a. Resolving the channel

The operator may give any of these forms:

| Input | How to resolve it | Source |
|---|---|---|
| `@name`, `t.me/name`, `t.me/name/123` | `contacts.resolveUsername`. Errors: `USERNAME_INVALID`, `USERNAME_NOT_OCCUPIED`. | [contacts.resolveUsername](https://core.telegram.org/method/contacts.resolveUsername) |
| `t.me/c/<channel>/<id>`, `t.me/c/<channel>/<thread>/<id>` | The `<channel>` is the bare MTProto channel ID. The second form carries a forum thread ID. | [Links § Message links](https://core.telegram.org/api/links) |
| `-100…` (Bot API style) | `channelId = -botApiId - 1000000000000`, valid for channel IDs `1..997852516352` | [Bot API dialog IDs](https://core.telegram.org/api/bots/ids) |
| `t.me/+hash`, `t.me/joinchat/hash` | `messages.checkChatInvite(hash)`. For a member it returns `chatInviteAlready{chat}`. **Never call `messages.importChatInvite`**: Feather must not join anything. | [Invites](https://core.telegram.org/api/invites) |

An ID alone is not enough. *"if you have only a user/channel/supergroup ID without any kind of access hash, you cannot interact with that peer"* ([Peers](https://core.telegram.org/api/peers)). For a private channel the account has joined, the hash comes from the dialog list. The sidecar should resolve by matching the ID against `get_dialogs()` once, then rely on the session's entity cache.

Errors when the account is not a member: `CHANNEL_PRIVATE` (*"You haven't joined this channel/supergroup"*) from `messages.getHistory`, `channels.getMessages` and `upload.getFile`.

### 4b. Iterating recent history

- `messages.getHistory(peer, offset_id, offset_date, add_offset, limit, max_id, min_id, hash)`, *"Only users can use this method"* ([messages.getHistory](https://core.telegram.org/method/messages.getHistory)). The limit is *"typically between 1 and 100"* ([Pagination](https://core.telegram.org/api/offsets)). `min_id` returns only IDs strictly greater than it.
- Telethon's `iter_messages` fetches in chunks of 100 (`_MAX_CHUNK_SIZE = 100`, `telethon/client/messages.py:10`). It inserts no wait between chunks for fewer than 3000 messages (`messages.py:165-166`).
- **One run therefore costs one `getHistory` call per channel** with `limit` ≤ 100.
- Each `message` may carry `media` holding a `document`. The document gives `id`, `access_hash`, `file_reference`, `date`, `mime_type`, `size:long`, `dc_id` and `attributes` ([Files § document](https://core.telegram.org/api/files)). The filename is in `documentAttributeFilename`. Albums share a `grouped_id`. Edits set `edit_date` (`message` constructor, [Channels](https://core.telegram.org/api/channel)).
- **Filter by filename only, and treat the mime type and caption as uploader claims** (§7).

### 4c. Size limits

- **Upload limits cap what a channel can contain.** The maximum file size is the part count times 512 KB: *"`upload_max_fileparts_default` … the maximum file size can be extrapolated by multiplying this value by 524288"*. The example config gives `4000` (default) and `8000` (Premium) ([client config](https://core.telegram.org/api/config)). That is **2,097,152,000 bytes (≈1.95 GiB)** for documents posted by a normal account, and **≈3.9 GiB** for documents posted by a Premium account.
- The user-facing FAQ rounds these to *"up to 2 GB each — or 4 GB each with Telegram Premium"* ([FAQ](https://telegram.org/faq)).
- Non-Premium readers can still receive files over 2 GB. The Premium terms say *"documents larger than 2 GB may be correctly viewed only by users with an up-to-date version"*, and that non-subscribers *"will not have to purchase a Telegram Premium subscription in order to view the content"* ([ToS § Premium 7.3](https://telegram.org/tos)).
- **Feather's cap applies first.** `release_ingest.DEFAULT_MAX_BYTES` is 2 GiB = 2,147,483,648 bytes (`scripts/release_source_ingest.py:103`). Uploads match it (`MAX_CONTENT_LENGTH`, `app.py:156`). A 2–4 GB Premium upload must be **refused before downloading**, by checking `document.size` against the same cap. That mirrors `stream_download`'s check of the declared size (`release_source_ingest.py:871-876`).

### 4d. Downloading

- **The wire rules** ([Files § Downloading](https://core.telegram.org/api/files)):
  - `upload.getFile(location, offset, limit)`.
  - Without `precise`, the *"offset must be divisible by 4 KB … limit must be divisible by 4 KB … 1048576 (1 MB) must be divisible by limit"*, and a part must stay inside one 1 MB chunk.
  - A download may return `FILE_MIGRATE_X`, `upload.fileCdnRedirect`, `FILE_REFERENCE_EXPIRED`, `FLOOD_WAIT_X` or `FLOOD_PREMIUM_WAIT_X`.
  - Parallelism should stay within `large_queue_max_active_operations_count` for files over 20 MB. The example config gives `2`.
  - `upload.getFileHashes` returns SHA-256 hashes per part for verification.
- **Telethon's behaviour:**
  - Part size is 128 KB up to 100 MB, 256 KB up to 750 MB, and 512 KB above that (`telethon/utils.py:1355-1364`). The maximum chunk is 512 KB (`downloads.py:25`).
  - It follows `FileMigrateError` and CDN redirects.
  - It retries one timeout (`downloads.py:100-116`).
  - **It refetches the message and continues when a document's file reference expires mid-download** (`downloads.py:118-125`). This matters because references *"will only work for a few hours before [they expire]"* ([FAQ](https://docs.telethon.dev/en/stable/quick-references/faq.html), "Can I send files by ID?").
- **No parallelism.** *"the library does not download or upload files in parallel … the limiting factor in the long run are FloodWaitError, and using parallel download or uploads only makes them occur sooner"* (FAQ). Downloads are sequential, one 512 KB request at a time on one connection.
- **Resuming.** `iter_download(file, offset=…)` exposes resumption (`downloads.py:604-680`). The first version should still not resume: Feather deletes a failed temp file, as the GitHub path does (`app.py:4958-4963`).
- **Speed.** Premium includes *"increased download speed … allowed by the removal of all relevant speed limits on Telegram's side"* ([ToS § Premium 7.5](https://telegram.org/tos)). So non-Premium downloads *are* throttled server-side. `FLOOD_PREMIUM_WAIT_X` *"can only be received when the user has uploaded tens of gigabytes or more"* (Files). **No numeric non-Premium download rate is published: UNVERIFIED.** Measure a real 300 MB IPA before you promise a run time.
- **Where bytes land.** The sidecar streams the document over its HTTP API. The app writes it to `tempfile.mkstemp(dir=UPLOAD_FOLDER)`, enforces the 2 GiB cap while streaming, and computes the SHA-256 on the fly, exactly as `stream_download` does (`release_source_ingest.py:878-902`). Nothing touches catalogue storage before the inspector runs (§8).
- **Integrity.** Each MTProto message is authenticated. Telethon does not call `upload.getFileHashes` for non-CDN files. The app checks that the streamed length equals `document.size`, the same rule as for GitHub assets (`release_source_ingest.py:896-900`).

---

## 5. Rate limits

- **What Telegram defines.** `420 FLOOD`: *"The maximum allowed number of attempts to invoke the given method with the given input parameters has been exceeded."* `FLOOD_WAIT_X` means *"A wait of X seconds is required"*. `FLOOD_PREMIUM_WAIT_X` is the same, *"the user may also purchase a Telegram Premium subscription"* ([Error handling](https://core.telegram.org/api/errors)).
- **No numbers are published.** I found no official numeric limit for `getHistory`, `resolveUsername` or `getFile`: **UNVERIFIED**, so design for any `X`.
- **Telethon** sleeps automatically when `e.seconds <= flood_sleep_threshold` and raises `FloodWaitError` otherwise (`telethon/client/users.py:105-125`). The default threshold is **60 s** (`telegrambaseclient.py:260`). Values over a day are clamped (`:488-494`). It also remembers a flood per request type and pre-emptively raises or sleeps on the next identical call (`users.py:47-57`).
- **Kurigram** defaults to `SLEEP_THRESHOLD = 10` (`pyrogram/session/session.py:98`, documented at `pyrogram/client.py:233-237`).
- **Recommendation.**
  - Keep Telethon's 60 s threshold.
  - On a larger wait, fail that job's run with *"Telegram asked us to wait N s"*, record `floodWaitUntil` in sidecar status, and make every Telegram job skip until then. Other providers continue.
  - Never auto-retry login calls. `PHONE_NUMBER_FLOOD` and `PHONE_PASSWORD_FLOOD` are user-facing.
- **Polling cost.** Per channel per run: one cached peer lookup, one `getHistory(limit≤50)`, and a download only when a new matching document appears. The in-app schedule already enforces 1–168 h (`app.py:5781-5782`, default 6). For "a handful of channels", the existing interval is appropriate and far below anything plausible. **Do not add a per-minute Telegram poll.**
- **Updates (push) are a different trade.** Receiving them needs a connected client with `receive_updates=True`, which the sidecar has anyway for QR login. Reacting within seconds would be possible later. But the operator asked for the in-app schedule, and polling keeps one code path with the GitHub jobs.
- **`resolveUsername`** is commonly said to be more tightly flood-limited than other calls: **UNVERIFIED**. The design resolves once, when the job is saved, and caches the result.

---

## 6. Terms and account risk

What Telegram states explicitly:

1. **API Terms of Service** ([core.telegram.org/api/terms](https://core.telegram.org/api/terms)):
   - 1.4 forbids *"making actions on behalf of the user without the user's knowledge and consent"*, along with interfering with read statuses (*"e.g. implementing a 'ghost mode'"*).
   - 1.5 forbids using API data for AI/ML.
   - 2.1 requires your own `api_id`.
   - **3.3: *"If your app allows accessing content from Telegram channels, you must include support for official sponsored messages in Telegram channels and may not interfere with this functionality."***
   - 4.1–4.2: on breach, Telegram notifies the responsible account, then *"discontinue[s] your access to Telegram API"* after 10 days.
2. **Obtaining api_id** ([core.telegram.org/api/obtaining_api_id](https://core.telegram.org/api/obtaining_api_id)):
   - *"all API client libraries are strictly monitored to prevent abuse. If you use the Telegram API for flooding, spamming, faking subscriber and view counters of channels, you will be banned forever."*
   - *"all accounts that log in using unofficial Telegram API clients are automatically put under observation to avoid violations of the Terms of Service."*
   - The appeal route is `recover@telegram.org`.
3. **Telegram ToS** ([telegram.org/tos](https://telegram.org/tos)):
   - It forbids spam and scams, promoting violence, illegal porn, and illegal activity.
   - *"Telegram additionally prohibits data scraping as part of its Content Licensing and AI Scraping Terms."*
   - Premium 4.1: non-compliance *"may result in a temporary or a permanent ban"*.
4. **Content Licensing** ([telegram.org/tos/content-licensing](https://telegram.org/tos/content-licensing)):
   - *"Access to user-generated content for any purpose other than ordinary, legitimate, and intended use of the Telegram platform as its user is prohibited."*
   - The exception covers data *"required to launch and operate a legitimate third-party Telegram Client"*, licensed *"solely to the extent strictly required to operate the relevant service"*.
   - **"you must adhere to any stipulated conditions or limitations in regard to copyright placed on the use of the content by its rightful owners."**
5. **Telethon's FAQ** ([FAQ](https://docs.telethon.dev/en/stable/quick-references/faq.html), "My account was deleted/limited"):
   - *"Any third-party library is prone to cause the accounts to appear banned."*
   - It recommends *"use the library only on well-established accounts (and not an account you just created)"*.
   - It notes that Telegram *"may also ban virtual (VoIP) phone numbers"*.
   - It points to `@SpamBot` for checking limits.
   - This is the library's statement, not Telegram's.

How that applies to a read-only, low-frequency importer of channels the operator joined:

- **Fits the stated rules.**
  - It runs with the operator's knowledge and consent (1.4).
  - It sends nothing, so there is no spam or flood.
  - It never touches view counters or read state.
  - It uses the operator's own `api_id` (2.1).
  - It does no AI training (1.5).
- **3.3 sponsored messages.** Feather "accesses content from Telegram channels" but never *displays* channel content to anyone. Whether 3.3 binds a headless importer is not stated: **UNVERIFIED**. The terms are written for client apps in app stores (2.2–2.4, 3.2).
- **Userbots.** Telegram has no page that explicitly permits or forbids automating a user account at low volume: **UNVERIFIED either way**. The only explicit facts are "under observation" and the ban triggers listed above.
- **Redistribution is the sharp edge.** Feather **republishes the file publicly** (`/source.json`, `/store`, and `/ipas/…` are unauthenticated by invariant 1). The Content Licensing terms make the channel owners' copyright conditions binding, and "ordinary, legitimate, and intended use … as its user" does not obviously include re-hosting for strangers. That is a judgement for the operator and the developers involved, and nothing in Telegram's documents settles it: **UNVERIFIED**.
- **Content protection.** A channel with `noforwards` set is defined as *"protected, thus does not allow forwarding messages from it"* ([channel constructor](https://core.telegram.org/constructor/channel); toggled by [messages.toggleNoForwards](https://core.telegram.org/method/messages.toggleNoForwards), *"Enable or disable content protection"*). Plan 012's table says a user account is "not blocked" by it. Whether `upload.getFile` still serves a protected document to a member is **not stated** in the docs I read: **UNVERIFIED**. Either way, the flag is the owner saying "do not redistribute". **Recommendation: refuse a job on a protected channel by default**, with the reason shown in the UI (open question 1).
- **Account risk is borne by the operator's personal account, not by Feather.** A limit or ban would also cut the operator off from Telegram itself. A dedicated, established secondary account is the lower-risk option (open question 3).

---

## 7. Detecting new releases and deduping

- **Message IDs are per channel and the same for every account.** *"Each channel/supergroup has its own sequence … Message IDs from a channel/supergroup will be the same for different accounts"* ([Updates § Message ID sequences](https://core.telegram.org/api/updates)). The same section opens with *"Monotonically increasing"*, but the sentence then says it applies to messages *"located in private chats and basic groups"*, which reads like a copy-paste slip. Strict monotonicity for channel IDs is therefore plausible but **UNVERIFIED** as worded. The design below does not depend on it.
- **Edits can swap the file.** An edit keeps the message ID and sets `edit_date`, and `messages.editMessage` can replace media. A cursor on `lastMessageId` alone misses an uploader who replaces a broken IPA in place. A replaced file is a **new `document.id`**: Telegram never edits document bytes.
- **Never trust the filename, caption, or mime type for identity or version.** Invariant 3 already forbids it (*"filenames lie"*). The binary decides, through `inspect_ipa` (`release_source_ingest.py:905-923`) or `inspect_apk` (`:926-951`). An existing version is skipped by version comparison (`app.py:4887-4892`), or by `android_repo.add_apk` reporting the versionCode as present (`app.py:5019-5025`). A lost or reset cursor therefore can never store a duplicate. It can only cost a wasted download.

**The proposed per-job state** is written by the runner, never by the UI. `upsert()` must preserve it the way it preserves `lastRunAt` and `lastResult` (`app.py:5809-5815`).

```json
"telegram": {
  "lastMessageId": 48213,
  "seen": {"5321…(document.id)": {"messageId": 48213, "outcome": "published|skipped|rejected", "at": "…"}}
}
```

`seen` is bounded to the most recent 200 entries, like `_IMPORT_HISTORY_MAX` (`app.py:4510`, value 200).

**Each run:**
1. Fetch the newest `scanLimit` messages (default 50, maximum 100). Do not filter with `min_id = lastMessageId`, so recent **edits** are visible.
2. Keep messages whose document filename matches the job pattern. Reuse `release_ingest._asset_match_state`, with glob or regex validated at save time (`app.py:4738-4757`). Map the extension to a platform with `_platform_for_asset` (`release_source_ingest.py:505-518`), which stays the only place that knows extensions.
3. Drop documents whose `document.id` is in `seen`.
4. Per platform, take the **newest** remaining document (highest message ID). That is the same "at most one candidate per platform" contract as `select_candidate` (`release_source_ingest.py:746-770`).
5. Download, inspect, then publish or skip, using the existing functions.
6. Record the document in `seen` with its outcome, and advance `lastMessageId`.

**First run:** import only the newest match and backfill nothing, which matches the GitHub "latest release" semantics. **Rejected binaries** (inspection failed) stay in `seen`, so a broken 300 MB upload is not downloaded again every six hours. The failure is reported once in history and `lastResult`.

---

## 8. Fit with Feather

### 8a. What exists, and how a third provider maps onto it

- **The job store and validation.** `auto-import.json` is mutated under `_AUTO_IMPORT_WRITE_LOCK` (`app.py:4638-4707`). `_validate_auto_import_job` hard-codes `provider in ('github','gitlab')` (`app.py:4771-4773`) and requires `project` (`:4775-4779`).
- **Two candidate runners.** `_run_auto_import_ios_candidate` downloads to `mkstemp(dir=UPLOAD_FOLDER)` through `release_ingest.stream_download`, preflights with `inspect_ipa_metadata`, asserts the job's `bundleIdentifier`, honours `catalogBundleIdentifier` (plan 090), skips an existing version, publishes through `source_manager.add_version` or `add_app_manual`, notifies, and always appends one history record (`app.py:4840-4978`). The Android twin uses `android_repo.add_apk` (`app.py:4981-5064`).
- **What is GitHub- or GitLab-specific.** Only three things:
  - the `stream_download` call (`app.py:4855-4858`, `:4998-5001`),
  - the owner-avatar icon fallback and the `_repo_owner` developer default (`app.py:4912-4939`),
  - `select_candidate` in `_run_auto_import_job` (`app.py:5139`).
- **The orchestration.** `_run_auto_import_job` builds a `release_ingest.Job`, selects, and dispatches per platform (`app.py:5107-5162`). `_run_all_enabled_jobs` runs every enabled job in isolation (`app.py:5182-5201`). The scheduler wakes at most every 300 s and runs when `intervalHours` has elapsed (`app.py:5221-5260`). `POST /api/auto-import/run` runs one job, or all, synchronously under `_auto_import_run_lock` (`app.py:5841-5863`). The per-app *Run import* button (commit `c4cc75c`) just calls that route with the job ID (`templates/index.html:2568-2580`).
- **History.** `append_import_record` normalises records to a fixed set of string fields: `provider`, `project`, `releaseId`, `releaseTag`, `assetId`, `assetName`, and the rest (`app.py:4511-4555`, `:4573-4598`). Telegram maps onto it without schema changes:
  - `provider: "telegram"`,
  - `project`: the channel label (`@name` or `c/<id>`),
  - `releaseId`: the message ID,
  - `assetId`: the document ID,
  - `assetName`: the filename.

**The smallest change: a candidate source and a downloader, injected.** Have `_run_auto_import_job` choose the pair by `job["provider"]`:
- `github` and `gitlab` keep `release_ingest.select_candidate` and `stream_download`.
- `telegram` gets a selector and a streaming downloader that talk to the sidecar and return a `ReleaseCandidate` (`release_source_ingest.py:149-164`). That dataclass already has every field needed, with `download_url`/`auth_host` unused.

Both candidate runners then take the downloader as a parameter instead of calling `stream_download` directly. Everything from "preflight" onward is untouched. That is the whole point: one validation path for every provider.

### 8b. Where the MTProto client lives: a sidecar, decided

| Concern | Inside `app.py` | Sidecar `telegram-reader` |
|---|---|---|
| asyncio vs Waitress threads | Needs a dedicated loop thread, with `run_coroutine_threadsafe` from request threads. Telethon's FAQ warns against this (§1c). | The sidecar's own loop. App code stays synchronous `requests`. |
| QR wait and code→sign-in on one auth key (§2) | Possible with a loop thread, but login state lives inside the web process | Natural: one long-lived client |
| `AUTH_KEY_DUPLICATED` | A second process, such as `docker compose run … python …` against the same `data/`, could open the session and **invalidate it** | The volume is mounted only here, so only one owner is possible |
| Blast radius | Session in `./data`, readable by the web process (§3c) | App compromise ⇒ can call the sidecar's read-only verbs, but **cannot exfiltrate the key** |
| Crash or hang isolation | A wedged MTProto connection or a leaked task lives in the one deployable process (invariant: one app process) | `restart: unless-stopped`. The app reports "Telegram reader unreachable" as a job error. |
| Image and pins | Main image gains telethon, pyaes (sdist build), rsa, pyasn1 and cryptg. `requirements.txt` gains a pin whose dependency has no wheel (invariant 8). | Main image unchanged. Pins live in `Dockerfile.telegram`, as `Dockerfile.bot` does. |
| Cost | Fewer moving parts | One more container, an internal HTTP API, a shared token, and a cross-container stream of up to 2 GiB |

The `AUTH_KEY_DUPLICATED` rule from [Error handling](https://core.telegram.org/api/errors): *"emitted if any of the non-media DC detects that an authorized session is sending requests in parallel from two separate TCP connections … If the client receives an AUTH_KEY_DUPLICATED error, the session was already invalidated by the server and the user must generate a new auth key and login again."* The rule exempts media DCs.

**Rejected alternative:** a sidecar that schedules and publishes on its own through `/api/publish` with a token, the bot and cron pattern. The operator wants the jobs, *Run import*, history and failures **in Feather**. That shape would also put job state outside `auto-import.json`, and ingest would run through the token tier instead of the in-process runner.

### 8c. Design sketch

**Environment** (`.env.example` gets names only, no values):
- `TELEGRAM_CHANNEL_IMPORT=false`. Off by default (invariant 6). While it is off, every `/api/telegram/*` route answers 404, the way `requires_backup` does when `DEVICE_BACKUPS` is off (`app.py:3737-3745`). `_validate_auto_import_job` also rejects `provider: "telegram"`.
- `TELEGRAM_READER_URL`, default `http://telegram-reader:8090`.
- `TELEGRAM_READER_TOKEN` is required when the flag is on, and added to `_redact_secret`. The app refuses to start the feature without it, and the sidecar refuses to start without it.
- `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` are reused (§3d), and passed to the sidecar explicitly, not through `env_file`.

**Compose.** Add a new service `telegram-reader`:
- `profiles: ["telegram-user"]`. This is separate from the existing `telegram` profile, so bot users are unaffected.
- `image: ghcr.io/<owner>/feather-telegram`, and `build: {dockerfile: Dockerfile.telegram}`.
- **No `ports:`**.
- The named volume `telegram-reader-session:/var/lib/feather-telegram`. **Never under `./data`.**
- `environment:` lists only the four variables above.
- `restart: unless-stopped`.
- Write it as `${VAR:-}` so `docker compose config` still renders without the profile. Plan 016 and the CI `compose` job enforce this (`.github/workflows/ci.yml`, "compose.yml + .env.example render").

**Sidecar** `scripts/telegram_reader.py`, one process:
- One `TelegramClient(session_path, api_id, api_hash, device_model="Feather importer", flood_sleep_threshold=60)`.
- `umask 077`, with the file-mode check at startup.
- A stdlib HTTP server whose handlers submit coroutines to the client's loop.
- A bearer-token check on every route.
- **No verb that sends, joins, reads-marks, or touches users or private chats exists in the code.** Peers are restricted to `broadcast` channels and megagroups.

| Sidecar route | Does |
|---|---|
| `GET /status` | `{authorized, account: {id, displayName}, floodWaitUntil, lastError}`. Never the phone number. |
| `POST /login/qr`, `GET /login/qr` | Starts or refreshes a `QRLogin`, returns `{url, expires}`, and polls `{state: waiting\|password_needed\|done\|expired}` |
| `POST /login/phone`, `POST /login/code`, `POST /login/password` | §2b. The hash is kept in memory only. |
| `POST /logout` | `client.log_out()` (sends `auth.logOut`, deletes the file) |
| `GET /channels` | Joined broadcast channels and megagroups from `get_dialogs()`: `{id, title, username, noforwards, forum}` |
| `POST /resolve` | §4a input forms → `{id, title, username, noforwards}`. Never imports an invite. |
| `POST /documents` | `{channelId, limit}` → recent messages with a document: `{messageId, date, editDate, documentId, fileName, size, mimeType, groupedId}` |
| `GET /download?channelId&messageId&documentId` | Re-fetches the message, checks that `document.id` is unchanged, and streams `iter_download` with `Content-Length: size`. One download at a time. |

**App.** The app gets these routes. All of them are `@requires_auth`, an **admin session only**, refused for publish and backup tokens alike (invariant 5):
- `GET /api/telegram/status`
- `POST|GET /api/telegram/login/qr`
- `POST /api/telegram/login/phone|code|password`
- `POST /api/telegram/logout`
- `GET /api/telegram/channels`
- `POST /api/telegram/resolve`

Login routes require `Content-Type: application/json`, so a cross-site form post cannot reach them: there are no CSRF tokens, and the cookies are `SameSite=Lax` (`app.py:208-213`). Request bodies are never logged. The QR `url` is rendered to a PNG by the app with the already-pinned `qrcode` (`requirements.txt`) and never logged.

**Job schema.** `provider: "telegram"` reuses every existing field:
- `project` holds the channel label shown in the UI and history.
- The match fields are `assetGlob`, `assetExcludeGlob` and `assetMatchMode`. They match the document filename, and the defaults stay `*.ipa`.
- `bundleIdentifier`, `package`, `catalogBundleIdentifier`, `createIfMissing`, `name`, `developerName` and `enabled` keep their meaning.

It adds:
- **`channelId`**: an integer from 1 to 997852516352, set from the UI's resolve call, because validation must stay offline.
- **`topicId`** (optional): for forum supergroups. See open question 7.
- **`scanLimit`**: 1–100, default 50.
- **Runner-owned `telegram` state** (§7).
- `allowedDownloadHosts` is ignored.
- `createIfMissing` still requires `name` and `developerName`. That is now always true, because there is no repo owner to default from (`app.py:4815-4819`, `:4912-4913`).
- The icon comes only from the IPA. There is no avatar fallback.

**UI.**
- **Import tab.** The provider select gains *Telegram channel* only when `/api/telegram/status` says the feature is on. The *Repo* field becomes *Channel*, with a picker fed by `/api/telegram/channels` and a paste box for a link that goes through `/resolve`. A protected channel shows a refusal with the reason. The jobs list shows the channel title. *Run import*, *Run all now*, the history and the *Import failed* badge work unchanged.
- **Settings tab.** A new *Telegram account* section, next to *API tokens* (`templates/index.html:759-762`), shows:
  - the status,
  - QR login (default) and phone login,
  - the 2FA prompt,
  - *Sign out*,
  - a standing warning: *"This signs Feather in as your Telegram account. Anyone who gets the session can use your account. Revoke it from another device's session list if in doubt."*

**Files touched:**
- `app.py`: validation, the provider dispatch, the injected downloader, the routes, and redaction.
- New `scripts/telegram_channel_source.py`: pure helpers with no Telethon import. It parses refs, selects candidates against `seen`, and holds the sidecar client. The main image needs both a `!` line in `.dockerignore` and a `COPY` (invariant 7).
- New `scripts/telegram_reader.py`.
- New `Dockerfile.telegram`, pinning `telethon==1.46.0` and `cryptg==0.6.1`, with its own `!` line.
- `compose.yml` and `.env.example`.
- `templates/index.html`.
- `.github/workflows/ci.yml`: build and smoke a fourth image, and render the compose file with the profile.
- `README.md`, `UPLOADING.md`, `plans/README.md` and `HANDOFF.md`.

### 8d. Tests to write

All tests run offline. No app test imports Telethon. Prove that each test discriminates by sabotaging the behaviour it guards (AGENTS.md).

1. **Ref parsing:**
   - Every form in §4a maps to the canonical form.
   - The `-100` conversion obeys the documented range.
   - `t.me/c/<id>/<thread>/<msg>` yields the topic.
   - Garbage, `importChatInvite`-only flows, user links and phone links are refused.
2. **Selection:**
   - The newest document per platform wins.
   - `seen` document IDs are skipped.
   - An edited message with a new `document.id` is reconsidered.
   - Non-`.ipa`/`.apk` files are ignored.
   - Glob and regex parity with `_asset_match_state`.
   - Albums are handled.
3. **Validation:**
   - `provider: "telegram"` is refused while the flag is off.
   - It requires `channelId`.
   - GitHub and GitLab jobs are unchanged.
   - `upsert` preserves the runner state.
4. **Runner, with a fake sidecar** (a `requests` mock):
   - The filename says `v9`, but `Info.plist` says `1.0`, so `1.0` is recorded (invariant 3).
   - A document whose version is already present stores nothing.
   - Inspection failure means storage is untouched, the document is marked `rejected`, and the next run does not re-download it.
   - `size` over 2 GiB is refused before any byte is fetched.
   - A short stream is refused.
   - Sidecar 401/`SESSION_REVOKED` → `stage: "selection"`, error *"Telegram account signed out"*.
   - Flood → error with a retry time, while a GitHub job in the same batch still runs.
   - Sidecar unreachable → a clean error, and the scheduler survives.
5. **Auth tiers:** every `/api/telegram/*` route returns 401 without a session, 401 with a publish token, 401 with a backup token, and 404 with the flag off. Extend `tests/test_publish_api.py`'s boundary tests.
6. **Secrets:** a captured log, `/api/diagnostics` and `import-history.json` never contain the phone, code, password, QR token or reader token after a full fake login.
7. **Sidecar, with a fake `TelegramClient`:**
   - It never calls any send, join, `readHistory` or invite-import method.
   - It refuses user and basic-group peers.
   - It refuses to start on a 0644 session file.
   - Every route needs the bearer token.
   - `/download` refuses a changed `document.id`.
8. **CI image smoke:** `python -c "import telethon, cryptg"`, and the log line *"cryptg detected"* at INFO (`telethon/crypto/aes.py:18-19`).

### 8e. Failure modes

| Failure | Detection | Behaviour |
|---|---|---|
| Sidecar not running or profile off | Connection error | Job `error`, stage `selection`, *"Telegram reader unreachable"*. Settings shows status *unavailable*. |
| Never logged in, or revoked from the phone | `/status`, or 401 `AUTH_KEY_UNREGISTERED`/`SESSION_REVOKED` | All Telegram jobs fail fast with *"signed out"*. Send one `notify()`, not one per job. |
| `AUTH_KEY_DUPLICATED` | 406 | Session gone. Same as signed out, and log *"session was used from two places"*. |
| `FLOOD_WAIT_X` over 60 s | `FloodWaitError` | Fail this run, set `floodWaitUntil`, skip Telegram jobs until then |
| Left the channel or banned | `CHANNEL_PRIVATE` | Job error naming the channel title |
| Channel turned protected | `noforwards` on `/documents` | Job error, nothing downloaded (open question 1) |
| Document over 2 GiB | `size` | `rejected`, not downloaded |
| File reference expired mid-download | Telethon refetches (`downloads.py:118-125`) | Transparent. A second failure is a job error and the temp file is deleted. |
| Not an IPA/APK, a zip bomb, or tvOS | Inspector | `rejected`, stage `preflight`, storage untouched (invariant 4) |
| Same version re-posted | Catalogue check | `skipped`, nothing stored |
| Login code expired or invalid | `PHONE_CODE_EXPIRED`/`INVALID` | UI asks for a new code. The hash is dropped (`auth.py:358-362`). |
| Email setup demanded | `SentCodeTypeSetUpEmailRequired` | UI says "use QR login, or finish email setup in the Telegram app" |

---

## Sources

**Telegram (primary)**
- [User Authorization](https://core.telegram.org/api/auth): `auth_key_id` binding, `phone_code_hash`, code types, Firebase SMS restricted to official apps, email setup, 2FA `SESSION_PASSWORD_NEEDED`, unconfirmed sessions and `account.resetAuthorization`
- [Login via QR code](https://core.telegram.org/api/qr-login): export, accept and import token, ~30 s expiry, `updateLoginToken`, `loginTokenMigrateTo`, and the `authorization` fields
- Method pages: [auth.sendCode](https://core.telegram.org/method/auth.sendCode), [auth.signIn](https://core.telegram.org/method/auth.signIn), [auth.logOut](https://core.telegram.org/method/auth.logOut), [account.resetAuthorization](https://core.telegram.org/method/account.resetAuthorization), [messages.getHistory](https://core.telegram.org/method/messages.getHistory), [channels.getMessages](https://core.telegram.org/method/channels.getMessages), [contacts.resolveUsername](https://core.telegram.org/method/contacts.resolveUsername), [messages.checkChatInvite](https://core.telegram.org/method/messages.checkChatInvite), [upload.getFile](https://core.telegram.org/method/upload.getFile), [messages.toggleNoForwards](https://core.telegram.org/method/messages.toggleNoForwards); constructor [channel](https://core.telegram.org/constructor/channel) (`noforwards`)
- [Error handling](https://core.telegram.org/api/errors): 401 classes, `AUTH_KEY_DUPLICATED`, 420 `FLOOD_WAIT_X` and `FLOOD_PREMIUM_WAIT_X`
- [Files](https://core.telegram.org/api/files): download offset and limit rules, file errors, parallelism, `upload.getFileHashes`, and the `document` constructor
- [Client configuration](https://core.telegram.org/api/config): `upload_max_fileparts_default/premium` (4000/8000 × 524288), `authorization_autoconfirm_period`, `large_queue_max_active_operations_count`
- [Peers](https://core.telegram.org/api/peers): access hash kinds, no interaction without one, no reuse across login sessions
- [Bot API dialog IDs](https://core.telegram.org/api/bots/ids): the channel ID range and the `-100` conversion
- [Links](https://core.telegram.org/api/links): `t.me/c/…` message links with an optional thread
- [Invites](https://core.telegram.org/api/invites): the invite regex, `checkChatInvite` vs `importChatInvite`, `chatInviteAlready`
- [Updates § Message ID sequences](https://core.telegram.org/api/updates): per-channel sequences, the same for every account
- [Pagination](https://core.telegram.org/api/offsets): `limit` typically 1–100, `min_id`/`max_id`
- [Channels](https://core.telegram.org/api/channel): the `message` constructor (`edit_date`, `grouped_id`)
- [API Terms of Service](https://core.telegram.org/api/terms): 1.4, 1.5, 2.1–2.4, 3.3, 4.1–4.2
- [Obtaining api_id](https://core.telegram.org/api/obtaining_api_id): one `api_id` per number, monitoring, "under observation", bans, `API_ID_PUBLISHED_FLOOD`
- [Telegram ToS](https://telegram.org/tos): prohibitions, the scraping clause, Premium 4.1, 7.3 (files over 2 GB) and 7.5 (download speed limits)
- [Content Licensing terms](https://telegram.org/tos/content-licensing): permitted access, owners' copyright conditions, AI ban
- [Telegram FAQ](https://telegram.org/faq): 2 GB and 4 GB file sizes
- [TDLib getting started](https://core.telegram.org/tdlib/getting-started): asynchronous API, authorization states, `database_directory`, `use_message_database`

**Libraries (source read from the PyPI wheels)**
- Telethon 1.46.0: `telethon/client/telegrambaseclient.py:125-218,244-372,488-494`; `telethon/client/auth.py:254-369,409-489,491-529,531-557`; `telethon/tl/custom/qrlogin.py:68-116`; `telethon/sessions/sqlite.py:73-110` (no chmod anywhere in `sessions/`); `telethon/sessions/string.py`; `telethon/crypto/aes.py:1-26`; `telethon/client/downloads.py:24-25,100-125,541-548,604-680`; `telethon/utils.py:1355-1364`; `telethon/client/users.py:29-57,105-125`; `telethon/client/messages.py:10,165-166`; `telethon/sync.py` (docstring); `telethon/tl/types/auth.py:845`
- Telethon docs: [FAQ](https://docs.telethon.dev/en/stable/quick-references/faq.html) (account limits, slow downloads and cryptg, no parallel transfers, Flask, event loop, file references), [Session Files](https://docs.telethon.dev/en/stable/concepts/sessions.html), [Signing In](https://docs.telethon.dev/en/stable/basic/signing-in.html), [Mastering asyncio](https://docs.telethon.dev/en/stable/concepts/asyncio.html)
- Telethon repos: [Codeberg Lonami/Telethon](https://codeberg.org/Lonami/Telethon) (branches `v1` and `v2`, commits), [GitHub LonamiWebs/Telethon](https://github.com/LonamiWebs/Telethon) (archived, "Moved to codeberg")
- Kurigram 2.2.28: `pyrogram/client.py:233-237,365,412`; `pyrogram/session/session.py:98`; `pyrogram/methods/auth/sign_in.py:31-32`; `pyrogram/qrlogin.py:32-47,109`; `pyrogram/storage/sqlite_storage.py:41-49`; `pyrogram/crypto/aes.py:31,58`
- PyPI JSON (files, dates, `requires_dist`, licence): telethon, cryptg, pyaes, rsa, pyasn1, kurigram, kuricrypt, python-socks, pyrogram, pyrofork, tgcrypto-pyrofork, hydrogram, pyrotgfork, TgCrypto, tdjson, pytdbot, python-telegram, aiotdlib
- GitHub API (`archived`, `pushed_at`, licence): pyrogram/pyrogram, kurigram-org/kurigram, Mayuri-Chan/pyrofork, hydrogram/hydrogram, TelegramPlayGround/PyroTGFork, tdlib/td, pytdbot/client, alexander-akhmetov/python-telegram, cher-nov/cryptg; [AYMENJD/tdjson README](https://github.com/AYMENJD/tdjson)
- Local checks (2026-12-10): `pip download --only-binary=:all:` for cp311 and cp314 (Telethon, rsa, pyasn1, cryptg, Kurigram, python-socks and kuricrypt succeed; pyaes has no wheel; TgCrypto has no cp314 wheel). A scratch-venv `pip install telethon==1.46.0 cryptg==0.6.1` plus import succeeded on CPython 3.11.16 and 3.14.10, with pyaes built from its sdist.

**This repo**
- `app.py:55-64` (`_redact_secret`), `:86-95` (`_env`), `:100` (`UPLOAD_FOLDER`), `:156` (`MAX_CONTENT_LENGTH`), `:195` (`DEVICE_BACKUPS`), `:208-213` (cookie flags), `:3624-3631` (`requires_auth`), `:3708-3713` (`_token_may_touch`), `:3721-3734` (`requires_publish`), `:3737-3753` (`requires_backup`), `:4510-4598` (import history), `:4638-4707` (job store), `:4738-4837` (pattern and job validation), `:4840-4978` (iOS runner), `:4981-5064` (Android runner), `:5107-5201` (job orchestration), `:5221-5273` (scheduler), `:5765-5863` (auto-import routes), `:8099-8113` (Waitress `__main__`)
- `scripts/release_source_ingest.py:101-112,122-164,476-518,746-770,787-902,905-951`
- `scripts/telegram_bot_ingest.py:1-31,59-68`
- `compose.yml:14,21,40-55,57-91,144-149`; `Dockerfile:1-55`; `Dockerfile.bot:1-18`; `.dockerignore:1-54`; `requirements.txt`; `.env.example:69-100`; `.github/workflows/ci.yml` (test matrix 3.11/3.14, pin-drift, compose render, image smoke)
- `templates/index.html:759-762` (Settings sections), `:2541-2580` (per-app *Run import*), `:3888-4135` (Import tab jobs)
- `plans/012-telegram-ipa-ingest.md` (the rejected Telethon plan: session-file handling, read-only rule, "deleting the file is not revocation"), `plans/013-telegram-bot-ingest.md` (bot vs user-account trade-off table), `plans/016-telegram-services-opt-in.md` (profile and `${VAR:-}` rules)

---

## Operator decisions (2026-12-10)

- **Account:** a dedicated, established secondary account that joins only the target channels (question 3).
- **Protected channels:** refused. A job on a `noforwards` channel fails with the reason, and nothing is downloaded (question 1).
- **First run:** import only the newest matching file. No backfill (question 6).
- **Captions:** used as the description only when Feather creates the app, never overwriting an existing one (question 5).

The remaining questions keep the defaults recommended above until the operator says otherwise.

## Open questions for the operator

1. **Redistribution.** Feather republishes these files on public, unauthenticated routes. Do the channel owners permit it? Should Feather **refuse protected (`noforwards`) channels outright**, as recommended, or allow an explicit per-job override?
2. **Login method.** Is QR as the default, with phone code as the fallback, acceptable? Is a 2FA password set on the account? It will be asked for once.
3. **Which account?** The personal main account, or a dedicated, *established* secondary account that joins only these channels? The second limits blast radius and ban fallout (§6), but VoIP numbers are reportedly banned more often (Telethon FAQ).
4. **Telegram Premium?** It lifts server-side download throttling (ToS 7.5) and allows files up to about 3.9 GiB. Feather's 2 GiB cap would still refuse those unless the cap is raised deliberately.
5. **Captions.** Use a post's caption as the description when creating an app (as GitHub release notes are used today), or ignore captions entirely?
6. **First run.** Import only the newest matching file (recommended), or backfill the last N?
7. **Forum topics.** Do any of the target groups use forum topics, so a job needs `topicId`? Plan 012's example link had one.
8. **Rejected files.** Never retry a `rejected` document (recommended), or retry once on manual *Run import*?
9. **Schedule.** Is the shared `intervalHours` (1–168 h, default 6) enough, or should Telegram jobs have their own interval?
10. **Pins.** Do you accept that the sidecar image builds `pyaes` from its sdist? It is pure Python with no compiler, and it is outside `requirements.txt`, so invariant 8 is not literally touched.

## Claims I could not verify

- Whether Telegram permits or forbids a low-volume, read-only user-account automation in so many words (§6).
- Whether API Terms 3.3 (sponsored messages) applies to a headless importer that displays nothing (§6).
- Whether `upload.getFile` serves documents from a `noforwards` channel to a member (§6).
- Any numeric flood limit for `getHistory`, `resolveUsername` or `getFile`, and the actual non-Premium download speed (§4d, §5).
- Strict monotonicity of channel message IDs, given the garbled sentence in the Updates page (§7).
- That one `api_id` may serve the Bot API server and a user client at once (§3d).
- The official app's menu wording for terminating a session ("Settings → Devices") (§2d).
