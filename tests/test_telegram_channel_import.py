"""Telegram channels as an auto-import source (plan 092), app side.

No test touches Telegram or the network. The telegram-reader sidecar is
replaced by a fake with the same two calls the runner makes (`documents`,
`download`), and `ReaderClient` itself is tested against a fake HTTP
session. The IPA bytes are real zips, so the inspector and publish path run
for real: the binary, not the file name or the post, decides the version.
"""

import hashlib
import json
import os
import sys

import pytest

from tests.test_auto_import import client, authed_client, build_ipa_bytes  # noqa: F401
from tests.test_publish_api import _anon, _bearer, _token

# The same module objects app.py imports (it puts scripts/ on sys.path), so
# monkeypatching here reaches the app.
_SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
import telegram_channel_source as tg_source  # noqa: E402
import release_source_ingest as release_ingest  # noqa: E402


CHANNEL = {"id": 1234567, "title": "Mods", "username": "mods", "broadcast": True,
           "noforwards": False, "forum": False}


def doc(message_id, document_id, name, size=None, caption=""):
    return {"messageId": message_id, "documentId": str(document_id), "fileName": name,
            "size": size, "date": "2026-12-01T00:00:00+00:00", "editDate": None, "caption": caption}


class FakeReader:
    def __init__(self, documents=(), files=None, channel=None, error=None):
        self.docs = list(documents)
        self.files = files or {}
        self.channel = dict(CHANNEL, **(channel or {}))
        self.error = error
        self.downloads = []

    def documents(self, channel_id, topic_id=None, limit=50):
        if self.error:
            raise self.error
        return {"success": True, "channel": self.channel, "documents": self.docs}

    def download(self, channel_id, candidate, dest_path, max_bytes, timeout):
        self.downloads.append(candidate.asset_id)
        data = self.files[candidate.asset_id]
        with open(dest_path, "wb") as fh:
            fh.write(data)
        return len(data), hashlib.sha256(data).hexdigest()


@pytest.fixture
def tg(authed_client, monkeypatch):
    """An authed client with the feature on and a settable fake reader."""
    module = authed_client.app_module
    monkeypatch.setattr(module, "TELEGRAM_CHANNEL_IMPORT", True)
    monkeypatch.setattr(module, "TELEGRAM_READER_TOKEN", "t" * 32)
    holder = {"reader": FakeReader()}
    monkeypatch.setattr(module, "_telegram_reader", lambda: holder["reader"])
    authed_client.holder = holder
    return authed_client


def save_job(c, **overrides):
    body = {"id": "tg-mods", "provider": "telegram", "project": "@mods",
            "channelId": CHANNEL["id"], "assetGlob": "*.ipa",
            "createIfMissing": True, "name": "Tg App", "developerName": "Mods"}
    body.update(overrides)
    return c.post("/api/auto-import/job", json=body)


def run_job(c, job_id="tg-mods"):
    resp = c.post("/api/auto-import/run", json={"id": job_id})
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["results"][job_id]


def stored_job(c, job_id="tg-mods"):
    return next(j for j in c.app_module.load_auto_import()["jobs"] if j["id"] == job_id)


# --- parse_channel_ref ------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("@SomeChannel", {"kind": "username", "value": "somechannel", "topicId": None}),
    ("SomeChannel", {"kind": "username", "value": "somechannel", "topicId": None}),
    ("https://t.me/SomeChannel", {"kind": "username", "value": "somechannel", "topicId": None}),
    ("t.me/somechannel/123", {"kind": "username", "value": "somechannel", "topicId": None}),
    ("https://t.me/s/somechannel", {"kind": "username", "value": "somechannel", "topicId": None}),
    ("https://t.me/somegroup/77/123", {"kind": "username", "value": "somegroup", "topicId": 77}),
    ("https://t.me/c/1234567/89", {"kind": "id", "value": 1234567, "topicId": None}),
    ("https://t.me/c/1234567/5/89", {"kind": "id", "value": 1234567, "topicId": 5}),
    # Bot API form: -(10**12 + id). Channel ids are usually 10 digits.
    ("-1001234567890", {"kind": "id", "value": 1234567890, "topicId": None}),
    ("1234567", {"kind": "id", "value": 1234567, "topicId": None}),
    ("https://t.me/+AbCdEfGh123", {"kind": "invite", "value": "AbCdEfGh123", "topicId": None}),
    ("https://t.me/joinchat/AbCdEfGh123", {"kind": "invite", "value": "AbCdEfGh123", "topicId": None}),
])
def test_parse_channel_ref_accepts_every_documented_form(text, expected):
    assert tg_source.parse_channel_ref(text) == expected


@pytest.mark.parametrize("text", [
    "", "   ", "@ab", "https://example.com/channel", "https://t.me/+15551234567",
    "https://t.me/addstickers/pack", "https://t.me/share/url?url=x", "-1009999999999999",
    "0", "https://t.me/c/0/1", "not a channel at all",
])
def test_parse_channel_ref_refuses_non_channels(text):
    with pytest.raises(ValueError):
        tg_source.parse_channel_ref(text)


# --- select_candidates ------------------------------------------------------

def _job(glob="*", exclude=None, mode="glob"):
    return release_ingest.Job(id="j", provider="telegram", project="@mods", asset_glob=glob,
                              asset_exclude_glob=exclude, asset_match_mode=mode)


def test_selects_newest_match_per_platform_and_ignores_other_files():
    docs = [doc(5, 50, "App-1.ipa"), doc(9, 90, "App-2.ipa"), doc(7, 70, "App.apk"),
            doc(11, 110, "notes.txt"), doc(12, 120, "App.zip")]
    candidates, oversize = tg_source.select_candidates(_job(), docs, {}, 10**9)
    assert {(c.platform, c.asset_id) for c in candidates} == {("ios", "90"), ("android", "70")}
    assert oversize == []


def test_a_handled_newest_file_means_nothing_to_do_even_if_older_ones_are_unseen():
    docs = [doc(10, 100, "App.ipa"), doc(5, 50, "App-old.ipa")]
    candidates, _ = tg_source.select_candidates(_job("*.ipa"), docs, {"100": {}}, 10**9)
    assert candidates == []


def test_an_edited_post_with_a_new_file_is_picked_up():
    # Same message id, new document id: the uploader replaced the file.
    seen = {"100": {"messageId": 10}}
    candidates, _ = tg_source.select_candidates(_job("*.ipa"), [doc(10, 101, "App.ipa")], seen, 10**9)
    assert [c.asset_id for c in candidates] == ["101"]


def test_exclude_and_regex_match_like_github_jobs():
    docs = [doc(9, 90, "App-tvOS.ipa"), doc(8, 80, "App.ipa")]
    candidates, _ = tg_source.select_candidates(_job("*.ipa", "*tvos*"), docs, {}, 10**9)
    assert [c.asset_id for c in candidates] == ["80"]
    candidates, _ = tg_source.select_candidates(_job(r"App\.ipa", mode="regex"), docs, {}, 10**9)
    assert [c.asset_id for c in candidates] == ["80"]


def test_an_oversize_newest_file_is_reported_not_selected():
    candidates, oversize = tg_source.select_candidates(
        _job("*.ipa"), [doc(9, 90, "Big.ipa", size=101)], {}, 100)
    assert candidates == [] and [c.asset_id for c in oversize] == ["90"]


def test_seen_state_is_bounded_and_tracks_the_last_message():
    state = {}
    for i in range(tg_source.SEEN_LIMIT + 5):
        cand = tg_source._candidate(_job(), doc(i + 1, i + 1000, "a.ipa"), "ios")
        state = tg_source.record_seen(state, cand, "published")
    assert len(state["seen"]) == tg_source.SEEN_LIMIT
    assert state["lastMessageId"] == tg_source.SEEN_LIMIT + 5
    assert "1000" not in state["seen"]  # the oldest went first


# --- job validation ---------------------------------------------------------

def test_telegram_jobs_are_refused_while_the_feature_is_off(authed_client):
    resp = save_job(authed_client)
    assert resp.status_code == 400
    assert "TELEGRAM_CHANNEL_IMPORT" in resp.get_json()["error"]


def test_a_telegram_job_needs_a_channel_id(tg):
    resp = save_job(tg, channelId=None)
    assert resp.status_code == 400 and "channelId" in resp.get_json()["error"]
    for bad in ("abc", 0, tg_source.CHANNEL_ID_MAX + 1, True):
        assert save_job(tg, channelId=bad).status_code == 400, bad


def test_a_valid_telegram_job_saves_with_its_fields(tg):
    resp = save_job(tg, topicId=5, scanLimit=20, allowedDownloadHosts=["evil.example"])
    assert resp.status_code == 200, resp.get_json()
    job = resp.get_json()["job"]
    assert (job["provider"], job["channelId"], job["topicId"], job["scanLimit"]) == ("telegram", CHANNEL["id"], 5, 20)
    assert job["allowedDownloadHosts"] == []  # files never come from a URL


def test_github_jobs_are_unchanged_by_the_telegram_fields(tg):
    resp = tg.post("/api/auto-import/job", json={"id": "gh", "provider": "github", "project": "o/r"})
    assert resp.status_code == 200
    assert "channelId" not in resp.get_json()["job"]


def test_resaving_a_job_keeps_its_seen_state_only_for_the_same_channel(tg):
    save_job(tg)
    tg.app_module.mutate_auto_import(
        lambda data: data["jobs"][0].__setitem__("telegram", {"seen": {"1": {}}, "lastMessageId": 1}))
    save_job(tg, assetGlob="*.ipa")
    assert stored_job(tg)["telegram"]["lastMessageId"] == 1
    save_job(tg, channelId=999)
    assert "telegram" not in stored_job(tg)


# --- the runner -------------------------------------------------------------

def test_the_binary_decides_the_version_not_the_file_name(tg):
    tg.holder["reader"] = FakeReader([doc(9, 90, "TgApp_v9.9.ipa", caption="Fixed crashes")],
                                     {"90": build_ipa_bytes("com.tg.app", "1.0", "Tg App")})
    assert save_job(tg).status_code == 200
    result = run_job(tg)
    assert result["status"] == "published", result
    assert result["version"] == "1.0"
    app_entry = tg.app_module.source_manager.get_app("com.tg.app")
    assert [v["version"] for v in app_entry["versions"]] == ["1.0"]
    assert app_entry["localizedDescription"] == "Fixed crashes"  # caption on creation
    assert stored_job(tg)["telegram"]["seen"]["90"]["outcome"] == "published"
    # A later run with nothing new still knows which app the job feeds.
    assert run_job(tg)["platforms"] == {}
    assert stored_job(tg)["telegram"]["ids"] == {"ios": "com.tg.app"}


def test_an_already_present_version_stores_nothing_and_is_remembered(tg):
    tg.holder["reader"] = FakeReader([doc(9, 90, "App.ipa")],
                                     {"90": build_ipa_bytes("com.example.app", "1.0.0")})
    save_job(tg)
    result = run_job(tg)
    assert result["status"] == "skipped"
    versions = tg.app_module.source_manager.get_app("com.example.app")["versions"]
    assert len(versions) == 1
    assert stored_job(tg)["telegram"]["seen"]["90"]["outcome"] == "skipped"
    # The next run has nothing new and downloads nothing.
    assert run_job(tg)["status"] == "skipped"
    assert tg.holder["reader"].downloads == ["90"]


def test_a_file_the_inspector_refuses_is_never_stored_or_downloaded_again(tg, tmp_path):
    reader = FakeReader([doc(9, 90, "App.ipa")], {"90": b"this is not a zip"})
    tg.holder["reader"] = reader
    save_job(tg)
    result = run_job(tg)
    assert result["status"] == "error"
    assert result["stage"] == "preflight"
    assert not any((tmp_path / "ipas").rglob("*.ipa")) if (tmp_path / "ipas").exists() else True
    assert stored_job(tg)["telegram"]["seen"]["90"]["outcome"] == "rejected"
    run_job(tg)
    assert reader.downloads == ["90"]


def test_a_failed_download_is_retried_on_the_next_run(tg):
    class Flaky(FakeReader):
        def download(self, *a, **kw):
            self.downloads.append("x")
            raise tg_source.ReaderError("The download from Telegram was interrupted")

    reader = Flaky([doc(9, 90, "App.ipa")])
    tg.holder["reader"] = reader
    save_job(tg)
    assert run_job(tg)["status"] == "error"
    assert "90" not in (stored_job(tg).get("telegram") or {}).get("seen", {})
    run_job(tg)
    assert len(reader.downloads) == 2


def test_an_oversize_file_is_refused_before_any_byte_is_fetched(tg):
    reader = FakeReader([doc(9, 90, "Huge.ipa", size=release_ingest.DEFAULT_MAX_BYTES + 1)])
    tg.holder["reader"] = reader
    save_job(tg)
    result = run_job(tg)
    assert result["status"] == "error" and "not downloaded" in result["message"]
    assert reader.downloads == []
    assert stored_job(tg)["telegram"]["seen"]["90"]["outcome"] == "rejected"


def test_a_protected_channel_is_refused_and_nothing_is_downloaded(tg):
    reader = FakeReader([doc(9, 90, "App.ipa")], {"90": build_ipa_bytes()}, channel={"noforwards": True})
    tg.holder["reader"] = reader
    save_job(tg)
    result = run_job(tg)
    assert result["status"] == "error" and "content protection" in result["message"]
    assert reader.downloads == []


def test_a_reader_failure_is_a_clean_job_error(tg):
    tg.holder["reader"] = FakeReader(error=tg_source.ReaderError(
        "The Telegram account is signed out. Sign in again from Settings.", code="signed_out"))
    save_job(tg)
    result = run_job(tg)
    assert result["status"] == "error" and "signed out" in result["message"]
    history = tg.app_module.load_import_history()["records"]
    assert history[-1]["provider"] == "telegram" and history[-1]["stage"] == "selection"


def test_a_pattern_that_matches_nothing_says_so(tg):
    tg.holder["reader"] = FakeReader([doc(9, 90, "readme.txt")])
    save_job(tg)
    result = run_job(tg)
    assert result["status"] == "error" and "matches" in result["message"]


def test_the_runner_refuses_when_the_feature_was_turned_off_after_saving(tg, monkeypatch):
    save_job(tg)
    monkeypatch.setattr(tg.app_module, "TELEGRAM_CHANNEL_IMPORT", False)
    result = run_job(tg)
    assert result["status"] == "error" and "turned off" in result["message"]


# --- ReaderClient.download --------------------------------------------------

class _Resp:
    def __init__(self, chunks, status=200, body=None):
        self.status_code = status
        self._chunks = chunks
        self._body = body or {}

    def iter_content(self, chunk_size):
        yield from self._chunks

    def json(self):
        return self._body

    def close(self):
        pass


class _Session:
    def __init__(self, resp):
        self.resp = resp
        self.calls = 0

    def get(self, *a, **kw):
        self.calls += 1
        return self.resp


def _cand(size):
    return tg_source._candidate(_job(), doc(9, 90, "App.ipa", size=size), "ios")


def test_reader_download_refuses_an_oversize_declaration_before_requesting(tmp_path):
    session = _Session(_Resp([b"x"]))
    client = tg_source.ReaderClient("http://reader", "t", session=session)
    with pytest.raises(release_ingest.ValidationError):
        client.download(1, _cand(101), str(tmp_path / "f"), 100, 5)
    assert session.calls == 0


def test_reader_download_refuses_a_short_stream(tmp_path):
    client = tg_source.ReaderClient("http://reader", "t", session=_Session(_Resp([b"abc"])))
    with pytest.raises(release_ingest.ValidationError):
        client.download(1, _cand(10), str(tmp_path / "f"), 100, 5)


def test_reader_download_stops_past_the_cap(tmp_path):
    client = tg_source.ReaderClient("http://reader", "t", session=_Session(_Resp([b"a" * 60, b"a" * 60])))
    with pytest.raises(release_ingest.ValidationError):
        client.download(1, _cand(None), str(tmp_path / "f"), 100, 5)


def test_reader_download_returns_size_and_digest(tmp_path):
    client = tg_source.ReaderClient("http://reader", "t", session=_Session(_Resp([b"ab", b"c"])))
    size, digest = client.download(1, _cand(3), str(tmp_path / "f"), 100, 5)
    assert (size, digest) == (3, hashlib.sha256(b"abc").hexdigest())


def test_reader_errors_carry_the_sidecar_message(tmp_path):
    client = tg_source.ReaderClient("http://reader", "t", session=_Session(
        _Resp([], status=409, body={"error": "That post no longer has the same file", "code": "changed"})))
    with pytest.raises(tg_source.ReaderError) as exc:
        client.download(1, _cand(3), str(tmp_path / "f"), 100, 5)
    assert exc.value.code == "changed" and "same file" in str(exc.value)


# --- the /api/telegram routes -----------------------------------------------

TELEGRAM_ROUTES = [
    ("get", "/api/telegram/status"), ("get", "/api/telegram/login/qr"),
    ("post", "/api/telegram/login/qr"), ("post", "/api/telegram/login/phone"),
    ("post", "/api/telegram/login/code"), ("post", "/api/telegram/login/password"),
    ("post", "/api/telegram/logout"), ("get", "/api/telegram/channels"),
    ("post", "/api/telegram/resolve"),
]


@pytest.mark.parametrize("method, path", TELEGRAM_ROUTES)
def test_telegram_routes_answer_404_while_the_feature_is_off(authed_client, method, path):
    assert getattr(authed_client, method)(path, json={}).status_code == 404


@pytest.mark.parametrize("method, path", TELEGRAM_ROUTES)
def test_telegram_routes_need_an_admin_session_not_a_token(tg, method, path):
    token = _token(tg)["token"]
    anon = _anon(tg)
    assert getattr(anon, method)(path, json={}).status_code == 401
    assert getattr(anon, method)(path, json={}, headers=_bearer(token)).status_code == 401


def _capture_calls(monkeypatch, reply):
    calls = []

    def fake_call(self, method, path, body=None, params=None, timeout=None):
        calls.append((method, path, body))
        if isinstance(reply, Exception):
            raise reply
        return dict(reply)

    monkeypatch.setattr(tg_source.ReaderClient, "call", fake_call)
    return calls


@pytest.fixture
def relay(tg, monkeypatch):
    """Route the app through a real ReaderClient whose HTTP call is captured."""
    monkeypatch.setattr(tg.app_module, "_telegram_reader",
                        lambda: tg_source.ReaderClient("http://reader", "t" * 32))
    return tg


def test_login_secrets_are_relayed_but_never_logged(relay, monkeypatch, caplog):
    calls = _capture_calls(monkeypatch, {"success": True, "state": "done"})
    caplog.set_level("DEBUG")
    for step, field, value in (("phone", "phone", "+15550001111"), ("code", "code", "24680"),
                               ("password", "password", "hunter2-secret")):
        resp = relay.post(f"/api/telegram/login/{step}", json={field: value})
        assert resp.status_code == 200, resp.get_json()
        assert calls[-1] == ("POST", f"/login/{step}", {field: value})
        assert value not in caplog.text
        assert value not in json.dumps(list(relay.app_module._DIAG_BUFFER))


def test_login_routes_refuse_a_form_post(relay):
    assert relay.post("/api/telegram/login/code", data={"code": "1"}).status_code == 415


def test_a_signed_out_account_is_not_reported_as_401(relay, monkeypatch):
    # A 401 would make the admin UI ask for the Feather password.
    _capture_calls(monkeypatch, tg_source.ReaderError("signed out", code="signed_out"))
    resp = relay.get("/api/telegram/channels")
    assert resp.status_code not in (200, 401)
    assert resp.get_json()["code"] == "signed_out"


def test_qr_login_returns_a_picture_not_the_token_url(relay, monkeypatch):
    _capture_calls(monkeypatch, {"success": True, "state": "waiting", "url": "tg://login?token=abc"})
    body = relay.post("/api/telegram/login/qr", json={}).get_json()
    assert body["qrImage"].startswith("data:image/png;base64,")
    assert "url" not in body and "tg://login" not in json.dumps(body)


def test_resolve_parses_the_link_before_asking_the_reader(relay, monkeypatch):
    calls = _capture_calls(monkeypatch, {"success": True, "channel": CHANNEL})
    assert relay.post("/api/telegram/resolve", json={"ref": "https://example.com/x"}).status_code == 400
    assert calls == []
    body = relay.post("/api/telegram/resolve", json={"ref": "https://t.me/mods/7/9"}).get_json()
    assert calls[-1] == ("POST", "/resolve", {"kind": "username", "value": "mods"})
    assert body["label"] == "@mods" and body["topicId"] == 7


def test_status_reports_an_unreachable_reader_without_failing(relay, monkeypatch):
    _capture_calls(monkeypatch, tg_source.ReaderError("unreachable", code="unreachable"))
    body = relay.get("/api/telegram/status").get_json()
    assert body["enabled"] is True and body["reachable"] is False


def test_the_reader_token_is_redacted_from_diagnostics(tg, monkeypatch):
    monkeypatch.setenv("TELEGRAM_READER_TOKEN", "reader-token-value-123456")
    assert "reader-token-value-123456" not in tg.app_module._redact_secret("x reader-token-value-123456 y")
