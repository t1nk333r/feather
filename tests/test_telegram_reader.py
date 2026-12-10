"""The telegram-reader sidecar (plan 092), tested without Telethon.

`Reader` takes a client factory and a tiny `tl` namespace, so a fake
client stands in for Telethon. Errors are recognised by class name, the
way Telethon's error classes are named, so fakes with those names behave
like the real ones. The HTTP layer runs on a real local socket.
"""

import asyncio
import json
import os
import stat
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

_SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
import telegram_reader as tr  # noqa: E402

TOKEN = "r" * 32


def _err(name, **attrs):
    cls = type(name, (Exception,), {})
    e = cls(name)
    for k, v in attrs.items():
        setattr(e, k, v)
    return e


def channel(id=100, **kw):
    base = dict(id=id, title="Mods", username="mods", broadcast=True, megagroup=False,
                noforwards=False, forum=False)
    base.update(kw)
    return SimpleNamespace(**base)


def message(id, doc_id, name, size, data=b""):
    return SimpleNamespace(
        id=id, date=None, edit_date=None, grouped_id=None, message="notes",
        document=SimpleNamespace(id=doc_id), input_chat="peer",
        file=SimpleNamespace(name=name, size=size, mime_type="application/octet-stream"),
        _data=data)


class FakeClient:
    """Only the methods telegram_reader may call. Anything else (sending,
    joining, marking read) does not exist here and would raise."""

    def __init__(self, entities=(), messages=(), authorized=True):
        self.entities = {e.id: e for e in entities}
        self.messages = {m.id: m for m in messages}
        self.authorized = authorized
        self.raise_next = None
        self.calls = []
        self.sign_in_error = None

    async def is_user_authorized(self):
        return self.authorized

    async def get_me(self):
        return SimpleNamespace(id=7, first_name="Op", last_name=None, username="op", phone="+15550001111")

    def iter_dialogs(self):
        async def gen():
            for e in self.entities.values():
                yield SimpleNamespace(entity=e)
        return gen()

    async def get_entity(self, ref):
        self.calls.append(("get_entity", ref))
        if self.raise_next:
            e, self.raise_next = self.raise_next, None
            raise e
        key = getattr(ref, "channel_id", ref)
        for e in self.entities.values():
            if e.id == key or getattr(e, "username", None) == key:
                return e
        raise ValueError("not cached")

    async def get_messages(self, entity, limit=None, ids=None, reply_to=None):
        self.calls.append(("get_messages", entity.id, limit, ids, reply_to))
        if ids is not None:
            return self.messages.get(ids)
        return sorted(self.messages.values(), key=lambda m: -m.id)[:limit]

    def _iter_download(self, document, request_size, file_size, msg_data):
        data = next(m._data for m in self.messages.values() if m.document is document)

        async def gen():
            for i in range(0, len(data), 3):
                yield data[i:i + 3]
        return gen()

    async def send_code_request(self, phone):
        self.calls.append(("send_code_request",))
        return SimpleNamespace(phone_code_hash="hash123", type=SimpleNamespace())

    async def sign_in(self, phone=None, code=None, phone_code_hash=None, password=None):
        self.calls.append(("sign_in", bool(code), bool(password)))
        if self.sign_in_error:
            e, self.sign_in_error = self.sign_in_error, None
            raise e
        self.authorized = True

    async def log_out(self):
        self.calls.append(("log_out",))
        self.authorized = False
        return True

    async def disconnect(self):
        pass

    async def __call__(self, request):
        self.calls.append(("invoke", type(request).__name__))
        return request.result


class TL:
    PeerChannel = staticmethod(lambda cid: SimpleNamespace(channel_id=cid))

    class CheckChatInviteRequest:
        result = None

        def __init__(self, code):
            self.result = TL.invite_result


@pytest.fixture
def loop():
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    t.join(2)


def make_reader(loop, client):
    async def factory():
        return client
    return tr.Reader(loop, factory, TL)


# --- reading ----------------------------------------------------------------

def test_documents_lists_files_with_ids_and_the_channel(loop):
    client = FakeClient([channel()], [message(5, 50, "App.ipa", 9), SimpleNamespace(id=6, document=None)])
    reader = make_reader(loop, client)
    body = reader.run(reader.documents(100, None, 10))
    assert body["channel"]["username"] == "mods"
    assert body["documents"] == [{
        "messageId": 5, "date": None, "editDate": None, "documentId": "50", "fileName": "App.ipa",
        "size": 9, "mimeType": "application/octet-stream", "groupedId": None, "caption": "notes"}]


def test_users_and_basic_groups_are_refused(loop):
    user = SimpleNamespace(id=100, first_name="Someone")  # neither broadcast nor megagroup
    reader = make_reader(loop, FakeClient([user]))
    with pytest.raises(tr.HttpError) as exc:
        reader.run(reader.documents(100))
    assert exc.value.code == "not_channel"


def test_an_uncached_channel_is_found_through_joined_dialogs(loop):
    client = FakeClient([channel(id=200)], [])
    reader = make_reader(loop, client)
    client.raise_next = ValueError("not cached")
    assert reader.run(reader.documents(200))["channel"]["id"] == 200


def test_a_channel_the_account_has_not_joined_is_not_found(loop):
    reader = make_reader(loop, FakeClient([channel(id=200)]))
    with pytest.raises(tr.HttpError) as exc:
        reader.run(reader.documents(999))
    assert exc.value.code == "not_member"


def test_the_scan_limit_is_capped(loop):
    client = FakeClient([channel()], [])
    reader = make_reader(loop, client)
    reader.run(reader.documents(100, 7, 5000))
    assert ("get_messages", 100, tr.SCAN_LIMIT_MAX, None, 7) in client.calls


def test_a_signed_out_account_is_reported_as_such(loop):
    reader = make_reader(loop, FakeClient([channel()], authorized=False))
    with pytest.raises(tr.HttpError) as exc:
        reader.run(reader.documents(100))
    assert (exc.value.status, exc.value.code) == (401, "signed_out")


def test_a_revoked_session_maps_to_signed_out(loop):
    client = FakeClient([channel()])
    client.raise_next = _err("AuthKeyUnregisteredError")
    reader = make_reader(loop, client)
    with pytest.raises(tr.HttpError) as exc:
        reader.run(reader.documents(100))
    assert exc.value.code == "signed_out"


def test_a_long_flood_wait_pauses_every_later_request(loop):
    client = FakeClient([channel()])
    client.raise_next = _err("FloodWaitError", seconds=300)
    reader = make_reader(loop, client)
    with pytest.raises(tr.HttpError) as exc:
        reader.run(reader.documents(100))
    assert exc.value.status == 429 and exc.value.extra["retryAfter"] == 300
    calls_before = len(client.calls)
    with pytest.raises(tr.HttpError) as exc:
        reader.run(reader.documents(100))
    assert exc.value.code == "flood"
    assert len(client.calls) == calls_before  # Telegram was not asked again


# --- downloading ------------------------------------------------------------

def test_download_streams_the_file_with_its_size(loop):
    client = FakeClient([channel()], [message(5, 50, "App.ipa", 7, b"abcdefg")])
    reader = make_reader(loop, client)
    out, sizes = [], []
    reader.stream_download(100, 5, "50", lambda chunk, size: (out.append(chunk), sizes.append(size)))
    assert b"".join(out) == b"abcdefg" and sizes[0] == 7


def test_download_refuses_a_post_whose_file_changed(loop):
    client = FakeClient([channel()], [message(5, 51, "App.ipa", 3, b"abc")])
    reader = make_reader(loop, client)
    with pytest.raises(tr.HttpError) as exc:
        reader.stream_download(100, 5, "50", lambda c, s: None)
    assert exc.value.code == "changed"


def test_download_refuses_a_protected_channel(loop):
    client = FakeClient([channel(noforwards=True)], [message(5, 50, "App.ipa", 3, b"abc")])
    reader = make_reader(loop, client)
    with pytest.raises(tr.HttpError) as exc:
        reader.stream_download(100, 5, "50", lambda c, s: None)
    assert exc.value.code == "protected"


def test_only_one_download_runs_at_a_time(loop):
    reader = make_reader(loop, FakeClient([channel()]))
    reader.download_lock.acquire()
    try:
        with pytest.raises(tr.HttpError) as exc:
            reader.stream_download(100, 5, "50", lambda c, s: None)
        assert exc.value.code == "busy"
    finally:
        reader.download_lock.release()


# --- resolving --------------------------------------------------------------

def test_an_invite_is_checked_never_joined(loop):
    client = FakeClient([channel()])
    reader = make_reader(loop, client)
    TL.invite_result = type("ChatInviteAlready", (), {"chat": channel(id=300)})()
    assert reader.run(reader.resolve({"kind": "invite", "value": "abcdefgh"}))["channel"]["id"] == 300
    # chatInvitePeek carries the chat for a channel the account has NOT
    # joined, so having a chat is not membership; only ChatInviteAlready is.
    for not_member in (type("ChatInvitePeek", (), {"chat": channel(id=301)})(),
                       type("ChatInvite", (), {"chat": None})()):
        TL.invite_result = not_member
        with pytest.raises(tr.HttpError) as exc:
            reader.run(reader.resolve({"kind": "invite", "value": "abcdefgh"}))
        assert exc.value.code == "not_member"
    assert all(name == "CheckChatInviteRequest" for kind, *rest in client.calls if kind == "invoke"
               for name in rest)


def test_resolve_by_username(loop):
    reader = make_reader(loop, FakeClient([channel()]))
    assert reader.run(reader.resolve({"kind": "username", "value": "mods"}))["channel"]["title"] == "Mods"


def test_the_source_has_no_way_to_send_join_or_mark_read():
    source = open(os.path.join(_SCRIPTS, "telegram_reader.py")).read()
    for forbidden in ("send_message", "send_file", "ImportChatInvite", "JoinChannel", "LeaveChannel",
                      "send_read_acknowledge", "ReadHistory", "forward_messages", "delete_messages",
                      "edit_message", "DeleteHistory"):
        assert forbidden not in source, forbidden


# --- login ------------------------------------------------------------------

def test_phone_login_with_2fa(loop):
    client = FakeClient(authorized=False)
    reader = make_reader(loop, client)
    assert reader.run(reader.login_phone("+15550001111"))["state"] == "code_sent"
    client.sign_in_error = _err("SessionPasswordNeededError")
    assert reader.run(reader.login_code("12345"))["state"] == "password_needed"
    assert reader.run(reader.login_password("pw"))["state"] == "done"
    assert client.authorized and reader.phone is None and reader.phone_code_hash is None


def test_a_code_without_a_pending_login_is_refused(loop):
    reader = make_reader(loop, FakeClient(authorized=False))
    with pytest.raises(tr.HttpError) as exc:
        reader.run(reader.login_code("12345"))
    assert exc.value.code == "no_code"


def test_a_wrong_code_is_an_operator_message(loop):
    client = FakeClient(authorized=False)
    reader = make_reader(loop, client)
    reader.run(reader.login_phone("+15550001111"))
    client.sign_in_error = _err("PhoneCodeInvalidError")
    with pytest.raises(tr.HttpError) as exc:
        reader.run(reader.login_code("00000"))
    assert exc.value.code == "code_invalid"


def test_status_never_carries_the_phone_number(loop):
    reader = make_reader(loop, FakeClient())
    body = reader.run(reader.status())
    assert body["authorized"] is True and body["account"]["displayName"] == "Op"
    assert "15550001111" not in json.dumps(body)


def test_logout_drops_the_client_so_a_new_one_is_made(loop):
    client = FakeClient()
    reader = make_reader(loop, client)
    reader.run(reader.status())
    reader.run(reader.logout())
    assert ("log_out",) in client.calls and reader.client is None


# --- HTTP layer -------------------------------------------------------------

@pytest.fixture
def server(loop):
    reader = make_reader(loop, FakeClient([channel()], [message(5, 50, "App.ipa", 4, b"wxyz")]))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), tr.make_handler(reader, TOKEN))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def _req(url, token=TOKEN, body=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


@pytest.mark.parametrize("path", ["/status", "/channels", "/login/qr", "/download?channelId=100&messageId=5&documentId=50"])
def test_every_route_needs_the_token(server, path):
    assert _req(server + path, token=None)[0] == 401
    assert _req(server + path, token="wrong" * 8)[0] == 401


def test_routes_answer_with_the_token(server):
    status, body = _req(server + "/documents", body={"channelId": 100, "limit": 5})
    assert status == 200 and json.loads(body)["documents"][0]["documentId"] == "50"
    status, body = _req(server + "/download?channelId=100&messageId=5&documentId=50")
    assert (status, body) == (200, b"wxyz")
    status, body = _req(server + "/download?channelId=100&messageId=5&documentId=51")
    assert status == 409 and json.loads(body)["code"] == "changed"


# --- startup ----------------------------------------------------------------

def test_startup_refuses_a_session_directory_others_can_read(tmp_path):
    d = tmp_path / "s"
    d.mkdir(mode=0o755)
    os.chmod(d, 0o755)
    with pytest.raises(SystemExit):
        tr.check_session_dir(str(d))
    os.chmod(d, 0o700)
    tr.check_session_dir(str(d))
    f = d / "feather.session"
    f.write_text("x")
    os.chmod(f, 0o644)
    with pytest.raises(SystemExit):
        tr.check_session_dir(str(d))
    os.chmod(f, 0o600)
    tr.check_session_dir(str(d))
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700


def test_startup_names_missing_settings_and_refuses_a_weak_token():
    with pytest.raises(SystemExit) as exc:
        tr.load_config({})
    assert "TELEGRAM_READER_TOKEN" in str(exc.value) and "TELEGRAM_API_ID" in str(exc.value)
    with pytest.raises(SystemExit):
        tr.load_config({"TELEGRAM_API_ID": "1", "TELEGRAM_API_HASH": "h", "TELEGRAM_READER_TOKEN": "short"})
    config = tr.load_config({"TELEGRAM_API_ID": "1", "TELEGRAM_API_HASH": "h", "TELEGRAM_READER_TOKEN": TOKEN})
    assert config["api_id"] == 1 and config["port"] == tr.DEFAULT_PORT
