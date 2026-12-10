"""telegram-reader: the read-only Telegram sidecar for channel imports (plan 092).

It logs in once as the operator's Telegram user account and is the only
process that ever holds that session. Feather's app container asks it, over
the compose network and with a shared bearer token, which documents a
channel has and streams the chosen one. The app then validates and
publishes the file exactly as it does a GitHub release asset.

Why a separate process:
  * Telethon is asyncio-only; Feather's app is a threaded WSGI server.
  * Login (QR, or phone code then 2FA) spans several HTTP requests and
    needs one live client throughout.
  * Telegram invalidates a session used from two connections at once
    (AUTH_KEY_DUPLICATED), so exactly one process may hold it.
  * The session is full access to the account. It lives in this
    container's own volume, never under ./data, which the app mounts.

What this process can do is deliberately small. There is no code here that
sends a message, joins or leaves a chat, imports an invite, marks anything
read, or reads users or private chats. It only lists and downloads from
broadcast channels and supergroups the account has already joined.

Secrets (phone number, login code, 2FA password, QR token, session, the
bearer token) are never logged and never returned. The process refuses to
start when the session directory is readable by group or others.
"""

import asyncio
import hmac
import json
import logging
import os
import queue
import socketserver
import stat
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("telegram_reader")

REQUIRED_VARS = ["TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_READER_TOKEN"]
DEFAULT_SESSION_DIR = "/var/lib/feather-telegram"
DEFAULT_PORT = 8090
SCAN_LIMIT_MAX = 100
# Telethon's largest request (telethon/client/downloads.py MAX_CHUNK_SIZE).
DOWNLOAD_REQUEST_SIZE = 512 * 1024
# Telethon sleeps through shorter flood waits itself; longer ones surface.
FLOOD_SLEEP_THRESHOLD = 60

# Telethon error class names that mean the session no longer works.
SIGNED_OUT_ERRORS = {
    "AuthKeyUnregisteredError", "SessionRevokedError", "SessionExpiredError",
    "AuthKeyDuplicatedError", "AuthKeyInvalidError", "UserDeactivatedError",
    "UserDeactivatedBanError", "UnauthorizedError",
}
# Operator-facing messages for errors whose cause is clear.
KNOWN_ERRORS = {
    "ChannelPrivateError": (404, "This account is not a member of that channel", "not_member"),
    "ChannelInvalidError": (404, "This account is not a member of that channel", "not_member"),
    "UsernameNotOccupiedError": (404, "No channel has that username", "not_found"),
    "UsernameInvalidError": (404, "No channel has that username", "not_found"),
    "InviteHashExpiredError": (404, "That invite link has expired", "not_found"),
    "InviteHashInvalidError": (404, "That invite link is not valid", "not_found"),
    "PhoneCodeExpiredError": (400, "That login code expired. Ask for a new one.", "code_expired"),
    "PhoneCodeInvalidError": (400, "That login code is wrong", "code_invalid"),
    "PasswordHashInvalidError": (400, "That 2FA password is wrong", "password_invalid"),
    "PhoneNumberInvalidError": (400, "That phone number is not valid", "phone_invalid"),
    "PhoneNumberBannedError": (400, "Telegram has banned that phone number", "phone_banned"),
    "PhoneNumberFloodError": (429, "Too many login attempts. Wait before trying again.", "flood"),
}


class HttpError(Exception):
    def __init__(self, status, message, code=None, **extra):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
        self.extra = extra

    def body(self):
        out = {"success": False, "error": self.message}
        if self.code:
            out["code"] = self.code
        out.update(self.extra)
        return out


def is_channel(entity):
    """Broadcast channels and supergroups only. Users and basic groups have
    neither flag, so they can never be read through this process."""
    return bool(getattr(entity, "broadcast", False) or getattr(entity, "megagroup", False))


def channel_info(entity):
    return {
        "id": entity.id,
        "title": getattr(entity, "title", "") or "",
        "username": getattr(entity, "username", None),
        "broadcast": bool(getattr(entity, "broadcast", False)),
        "noforwards": bool(getattr(entity, "noforwards", False)),
        "forum": bool(getattr(entity, "forum", False)),
    }


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else (value or None)


class Reader:
    """All Telegram work, run on one asyncio loop. HTTP handler threads call
    `run()`, which submits a coroutine to that loop and waits for it.

    `make_client` is an async callable returning a connected client, so a
    logout can replace the client (Telethon: "The client is unusable after
    logging out and a new instance should be created"). `tl` provides the
    few Telethon types and requests this needs, so tests can pass fakes."""

    def __init__(self, loop, make_client, tl):
        self.loop = loop
        self.make_client = make_client
        self.tl = tl
        self.client = None
        self.flood_until = 0.0
        self.phone = None
        self.phone_code_hash = None
        self.login_state = None
        self.qr = None
        self.qr_state = None
        self.qr_task = None
        self.download_lock = threading.Lock()

    # -- plumbing --------------------------------------------------------

    def run(self, coro, timeout=180):
        return asyncio.run_coroutine_threadsafe(self._guard(coro), self.loop).result(timeout)

    async def _guard(self, coro):
        if time.time() < self.flood_until:
            coro.close()
            wait = int(self.flood_until - time.time()) + 1
            raise HttpError(429, f"Telegram asked us to wait {wait} s before the next request",
                            "flood", retryAfter=wait)
        try:
            return await coro
        except HttpError:
            raise
        except Exception as e:  # noqa: BLE001  # mapped to an operator-facing error
            raise self.map_error(e)

    def map_error(self, e):
        name = type(e).__name__
        if "FloodWait" in name or "FloodPremiumWait" in name:
            seconds = int(getattr(e, "seconds", 60) or 60)
            self.flood_until = time.time() + seconds
            logger.warning("Telegram flood wait of %d s", seconds)
            return HttpError(429, f"Telegram asked us to wait {seconds} s before the next request",
                             "flood", retryAfter=seconds)
        if name in SIGNED_OUT_ERRORS:
            logger.warning("Telegram session is no longer valid (%s)", name)
            if name == "AuthKeyDuplicatedError":
                logger.warning("The session was used from two places at once and Telegram revoked it")
            return HttpError(401, "The Telegram account is signed out. Sign in again from Settings.",
                             "signed_out")
        if name in KNOWN_ERRORS:
            status, message, code = KNOWN_ERRORS[name]
            return HttpError(status, message, code)
        # The class name only: an RPC error's text can echo request data.
        logger.error("Telegram request failed: %s", name)
        return HttpError(502, f"Telegram request failed ({name})", "telegram_error")

    async def _client(self):
        if self.client is None:
            self.client = await self.make_client()
        return self.client

    async def _authorized_client(self):
        client = await self._client()
        if not await client.is_user_authorized():
            raise HttpError(401, "The Telegram account is signed out. Sign in again from Settings.",
                            "signed_out")
        return client

    # -- status and login ------------------------------------------------

    async def status(self):
        client = await self._client()
        out = {"success": True, "authorized": False, "account": None,
               "loginState": self.login_state or self.qr_state,
               "floodWaitUntil": int(self.flood_until) if self.flood_until > time.time() else None}
        if await client.is_user_authorized():
            me = await client.get_me()
            name = " ".join(p for p in (getattr(me, "first_name", None), getattr(me, "last_name", None)) if p)
            out["authorized"] = True
            # Never the phone number.
            out["account"] = {"id": getattr(me, "id", None), "displayName": name or None,
                              "username": getattr(me, "username", None)}
        return out

    async def login_phone(self, phone):
        phone = (phone or "").strip()
        if not phone:
            raise HttpError(400, "Enter the phone number of the Telegram account", "phone_invalid")
        client = await self._client()
        sent = await client.send_code_request(phone)
        if type(getattr(sent, "type", None)).__name__ == "SentCodeTypeSetUpEmailRequired":
            raise HttpError(400, "Telegram wants an email set up first. Use QR login, or finish "
                                 "the email setup in the Telegram app.", "email_required")
        self.phone = phone
        self.phone_code_hash = sent.phone_code_hash
        self.login_state = "code_sent"
        return {"success": True, "state": "code_sent"}

    async def login_code(self, code):
        if not self.phone or not self.phone_code_hash:
            raise HttpError(400, "Ask for a login code first", "no_code")
        client = await self._client()
        try:
            await client.sign_in(phone=self.phone, code=(code or "").strip(),
                                 phone_code_hash=self.phone_code_hash)
        except Exception as e:  # noqa: BLE001
            if type(e).__name__ == "SessionPasswordNeededError":
                self.login_state = "password_needed"
                return {"success": True, "state": "password_needed"}
            if type(e).__name__ == "PhoneCodeExpiredError":
                self.phone_code_hash = None
            raise
        self._login_done()
        return {"success": True, "state": "done"}

    async def login_password(self, password):
        if (self.login_state or self.qr_state) != "password_needed":
            raise HttpError(400, "No sign-in is waiting for a 2FA password", "no_password_step")
        client = await self._client()
        await client.sign_in(password=password or "")
        self._login_done()
        return {"success": True, "state": "done"}

    def _login_done(self):
        self.phone = None
        self.phone_code_hash = None
        self.login_state = None
        self.qr = None
        self.qr_state = "done"
        logger.info("Signed in to Telegram")

    async def login_qr_start(self):
        client = await self._client()
        if await client.is_user_authorized():
            return {"success": True, "state": "done"}
        if self.qr is not None and self.qr_state in ("waiting", "expired"):
            await self.qr.recreate()
        else:
            self.qr = await client.qr_login()
        self.qr_state = "waiting"
        if self.qr_task is not None and not self.qr_task.done():
            self.qr_task.cancel()
        self.qr_task = asyncio.ensure_future(self._qr_wait(self.qr))
        return self._qr_body()

    async def login_qr_poll(self):
        if self.qr_state == "done":
            return {"success": True, "state": "done"}
        if self.qr is None:
            return {"success": True, "state": "idle"}
        return self._qr_body()

    def _qr_body(self):
        body = {"success": True, "state": self.qr_state}
        if self.qr_state == "waiting":
            # The tg://login URL is what the app draws as a QR code. It is
            # short-lived and only useful to whoever scans it.
            body["url"] = self.qr.url
            body["expires"] = _iso(self.qr.expires)
        return body

    async def _qr_wait(self, qr):
        try:
            # QRLogin.wait must be running while the code is scanned.
            await qr.wait()
            self._login_done()
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            self.qr_state = "expired"
        except Exception as e:  # noqa: BLE001
            if type(e).__name__ == "SessionPasswordNeededError":
                self.qr_state = "password_needed"
            else:
                logger.error("QR login failed: %s", type(e).__name__)
                self.qr_state = "error"

    async def logout(self):
        client = await self._client()
        if await client.is_user_authorized():
            await client.log_out()
        else:
            await client.disconnect()
        self.client = None
        self.qr = None
        self.qr_state = None
        self.login_state = None
        logger.info("Signed out of Telegram")
        return {"success": True}

    # -- channels --------------------------------------------------------

    async def channels(self):
        client = await self._authorized_client()
        out = []
        async for dialog in client.iter_dialogs():
            if is_channel(dialog.entity):
                out.append(channel_info(dialog.entity))
        return {"success": True, "channels": out}

    async def _channel(self, client, channel_id):
        try:
            entity = await client.get_entity(self.tl.PeerChannel(int(channel_id)))
        except ValueError:
            # Not in the session's entity cache: look through joined dialogs,
            # which also teaches the session the access hash.
            entity = None
            async for dialog in client.iter_dialogs():
                if getattr(dialog.entity, "id", None) == int(channel_id):
                    entity = dialog.entity
                    break
            if entity is None:
                raise HttpError(404, "This account is not a member of that channel", "not_member")
        if not is_channel(entity):
            raise HttpError(400, "That is not a channel or supergroup", "not_channel")
        return entity

    async def resolve(self, ref):
        kind = (ref or {}).get("kind")
        value = (ref or {}).get("value")
        client = await self._authorized_client()
        if kind == "username":
            entity = await client.get_entity(str(value))
        elif kind == "id":
            entity = await self._channel(client, value)
        elif kind == "invite":
            # Check only. This process never imports (joins) an invite.
            invite = await client(self.tl.CheckChatInviteRequest(str(value)))
            entity = getattr(invite, "chat", None)
            if entity is None or type(invite).__name__ != "ChatInviteAlready":
                raise HttpError(404, "This account has not joined that channel. Join it in Telegram first.",
                                "not_member")
        else:
            raise HttpError(400, "Unknown channel reference", "bad_ref")
        if not is_channel(entity):
            raise HttpError(400, "That is not a channel or supergroup", "not_channel")
        return {"success": True, "channel": channel_info(entity)}

    async def documents(self, channel_id, topic_id=None, limit=50):
        limit = max(1, min(int(limit or 50), SCAN_LIMIT_MAX))
        client = await self._authorized_client()
        entity = await self._channel(client, channel_id)
        kwargs = {"limit": limit}
        if topic_id:
            kwargs["reply_to"] = int(topic_id)
        messages = await client.get_messages(entity, **kwargs)
        docs = []
        for m in messages or []:
            document = getattr(m, "document", None)
            if document is None:
                continue
            file = getattr(m, "file", None)
            docs.append({
                "messageId": m.id,
                "date": _iso(getattr(m, "date", None)),
                "editDate": _iso(getattr(m, "edit_date", None)),
                "documentId": str(document.id),
                "fileName": getattr(file, "name", None) or "",
                "size": getattr(file, "size", None),
                "mimeType": getattr(file, "mime_type", None),
                "groupedId": getattr(m, "grouped_id", None),
                "caption": getattr(m, "message", "") or "",
            })
        return {"success": True, "channel": channel_info(entity), "documents": docs}

    async def open_download(self, channel_id, message_id, document_id):
        """Re-fetch the message, check the document is still the one the app
        chose, and return (size, async chunk iterator)."""
        client = await self._authorized_client()
        entity = await self._channel(client, channel_id)
        if getattr(entity, "noforwards", False):
            raise HttpError(403, "This channel has content protection on; its files are not imported",
                            "protected")
        message = await client.get_messages(entity, ids=int(message_id))
        document = getattr(message, "document", None) if message else None
        if document is None or str(document.id) != str(document_id):
            raise HttpError(409, "That post no longer has the same file. Run the import again.",
                            "changed")
        size = getattr(message.file, "size", None)
        iter_private = getattr(client, "_iter_download", None)
        if iter_private is not None:
            # The private variant takes msg_data, so Telethon re-fetches the
            # message when a file reference expires mid-download (references
            # last a few hours; a large file can outlive one). Pinned to
            # telethon==1.46.0 in Dockerfile.telegram.
            chunks = iter_private(document, request_size=DOWNLOAD_REQUEST_SIZE, file_size=size,
                                  msg_data=(message.input_chat, message.id))
        else:
            chunks = client.iter_download(document, request_size=DOWNLOAD_REQUEST_SIZE, file_size=size)
        return size, chunks

    def stream_download(self, channel_id, message_id, document_id, write):
        """Run a download, handing each chunk to `write` on the calling
        thread. One download at a time, as Telethon itself does not
        parallelise and parallel requests only reach flood waits sooner."""
        if not self.download_lock.acquire(blocking=False):
            raise HttpError(409, "Another download is running. Try again shortly.", "busy")
        try:
            size, chunks = self.run(self.open_download(channel_id, message_id, document_id))
            q = queue.Queue(maxsize=8)
            done = object()

            async def pump():
                try:
                    async for chunk in chunks:
                        await self.loop.run_in_executor(None, q.put, bytes(chunk))
                    await self.loop.run_in_executor(None, q.put, done)
                except Exception as e:  # noqa: BLE001
                    await self.loop.run_in_executor(None, q.put, self.map_error(e))

            future = asyncio.run_coroutine_threadsafe(pump(), self.loop)
            first = True
            try:
                while True:
                    item = q.get(timeout=300)
                    if item is done:
                        break
                    if isinstance(item, HttpError):
                        raise item
                    write(item, size if first else None)
                    first = False
                if first:
                    write(b"", size)
            finally:
                future.cancel()
        finally:
            self.download_lock.release()


def make_handler(reader, token):
    expected = token.encode()

    class Handler(BaseHTTPRequestHandler):
        server_version = "feather-telegram-reader"

        def log_message(self, fmt, *args):
            # The path only. Query strings carry ids, never secrets, but
            # bodies (codes, passwords) are never logged at all.
            logger.info("%s %s %s", self.command, urlparse(self.path).path, args[1] if len(args) > 1 else "")

        def _authorized(self):
            header = self.headers.get("Authorization", "")
            presented = header[7:].encode() if header.startswith("Bearer ") else b""
            return hmac.compare_digest(presented, expected)

        def _json(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length > 64 * 1024:
                raise HttpError(413, "Request too large")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                data = json.loads(raw or b"{}")
            except ValueError:
                raise HttpError(400, "Body must be JSON")
            if not isinstance(data, dict):
                raise HttpError(400, "Body must be a JSON object")
            return data

        def _dispatch(self):
            if not self._authorized():
                return self._json(401, {"success": False, "error": "Unauthorized"})
            path = urlparse(self.path).path
            try:
                if self.command == "GET" and path == "/download":
                    return self._download()
                routes = {
                    ("GET", "/status"): lambda: reader.status(),
                    ("GET", "/login/qr"): lambda: reader.login_qr_poll(),
                    ("POST", "/login/qr"): lambda: reader.login_qr_start(),
                    ("POST", "/login/phone"): lambda: reader.login_phone(self._body().get("phone")),
                    ("POST", "/login/code"): lambda: reader.login_code(self._body().get("code")),
                    ("POST", "/login/password"): lambda: reader.login_password(self._body().get("password")),
                    ("POST", "/logout"): lambda: reader.logout(),
                    ("GET", "/channels"): lambda: reader.channels(),
                    ("POST", "/resolve"): lambda: reader.resolve(self._body()),
                    ("POST", "/documents"): lambda: self._documents(self._body()),
                }
                route = routes.get((self.command, path))
                if route is None:
                    return self._json(404, {"success": False, "error": "Not found"})
                return self._json(200, reader.run(route()))
            except HttpError as e:
                return self._json(e.status, e.body())
            except Exception as e:  # noqa: BLE001
                logger.error("Request failed: %s", type(e).__name__)
                return self._json(500, {"success": False, "error": "The Telegram reader hit an internal error"})

        def _documents(self, body):
            return reader.documents(body.get("channelId"), body.get("topicId"), body.get("limit") or 50)

        def _download(self):
            q = parse_qs(urlparse(self.path).query)
            try:
                channel_id = int(q["channelId"][0])
                message_id = int(q["messageId"][0])
                document_id = q["documentId"][0]
            except (KeyError, ValueError, IndexError):
                raise HttpError(400, "channelId, messageId and documentId are required")
            started = []

            def write(chunk, size):
                if not started:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    if size is not None:
                        self.send_header("Content-Length", str(size))
                    self.end_headers()
                    started.append(True)
                if chunk:
                    self.wfile.write(chunk)

            try:
                reader.stream_download(channel_id, message_id, document_id, write)
            except HttpError as e:
                if started:
                    # Headers are gone; cut the connection so the app sees a
                    # short body and refuses it.
                    logger.error("Download failed mid-stream: %s", e.message)
                    self.close_connection = True
                    return
                raise

        def do_GET(self):
            self._dispatch()

        def do_POST(self):
            self._dispatch()

    return Handler


class _Server(ThreadingHTTPServer):
    # HTTPServer.server_bind looks up the host's FQDN, which stalls for
    # seconds when DNS is slow or broken. The name is never used here.
    daemon_threads = True

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name = "telegram-reader"
        self.server_port = self.server_address[1]


def check_session_dir(path):
    """Refuse to run with a session directory others can read."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    for p in [path] + [os.path.join(path, f) for f in os.listdir(path)]:
        mode = stat.S_IMODE(os.stat(p).st_mode)
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise SystemExit(f"{p} is readable by group or others (mode {oct(mode)}); "
                             "it holds a Telegram session. chmod it to 700/600.")


def load_config(env=None):
    env = os.environ if env is None else env
    missing = [name for name in REQUIRED_VARS if not (env.get(name) or "").strip()]
    if missing:
        raise SystemExit("Missing required environment variables: " + ", ".join(missing))
    try:
        api_id = int(env["TELEGRAM_API_ID"])
    except ValueError:
        raise SystemExit("TELEGRAM_API_ID must be a number")
    token = env["TELEGRAM_READER_TOKEN"].strip()
    if len(token) < 24:
        raise SystemExit("TELEGRAM_READER_TOKEN must be at least 24 characters")
    return {
        "api_id": api_id,
        "api_hash": env["TELEGRAM_API_HASH"].strip(),
        "token": token,
        "session_dir": env.get("TELEGRAM_SESSION_DIR") or DEFAULT_SESSION_DIR,
        "port": int(env.get("TELEGRAM_READER_PORT") or DEFAULT_PORT),
    }


def main():
    config = load_config()
    os.umask(0o077)
    check_session_dir(config["session_dir"])

    from telethon import TelegramClient
    from telethon.tl import types
    from telethon.tl.functions.messages import CheckChatInviteRequest

    class TL:
        PeerChannel = types.PeerChannel

    TL.CheckChatInviteRequest = CheckChatInviteRequest

    session_path = os.path.join(config["session_dir"], "feather")

    async def make_client():
        client = TelegramClient(session_path, config["api_id"], config["api_hash"],
                                device_model="Feather importer",
                                flood_sleep_threshold=FLOOD_SLEEP_THRESHOLD)
        await client.connect()
        return client

    loop = asyncio.new_event_loop()
    reader = Reader(loop, make_client, TL)
    server = _Server(("0.0.0.0", config["port"]), make_handler(reader, config["token"]))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    logger.info("telegram-reader listening on port %d", config["port"])
    try:
        import cryptg  # noqa: F401
        logger.info("cryptg detected: downloads use native AES")
    except ImportError:
        logger.warning("cryptg not installed: downloads will be slow")
    loop.run_forever()


if __name__ == "__main__":
    sys.exit(main())
