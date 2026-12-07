"""One app on both platforms is one entry in the admin UI.

iPhones read source.json and F-Droid clients read the signed index, so the
two catalogs stay separate. The admin list pairs an iOS app with its
Android build: automatically when both use the same ID, and through an
explicit link in data/app-links.json when the IDs differ (for example
local.dev.athkar on iOS and a different package on Android).
"""
import json

from tests.test_routes import client, authed_client  # noqa: F401
from tests.test_publish_api import _anon, _bearer, _token

IOS = "com.example.app"          # seeded by tests/test_routes.py
PKG = "org.example.droid"


def _android_app(tmp_path, package=PKG):
    meta = tmp_path / "fdroid" / "metadata"
    meta.mkdir(parents=True, exist_ok=True)
    (meta / f"{package}.yml").write_text("Name: Droid\n")


def _link(client, ios=IOS, android=PKG):
    return client.post("/api/app-links", json={"ios": ios, "android": android})


def _links(client):
    resp = client.get("/api/app-links")
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["links"]


def test_link_round_trips(authed_client, tmp_path):
    _android_app(tmp_path)
    assert _links(authed_client) == []
    resp = _link(authed_client)
    assert resp.status_code == 200, resp.get_json()
    assert _links(authed_client) == [{"ios": IOS, "android": PKG}]
    assert json.loads((tmp_path / "app-links.json").read_text())["links"] == [{"ios": IOS, "android": PKG}]


def test_unlink_by_either_side(authed_client, tmp_path):
    _android_app(tmp_path)
    for side in ({"ios": IOS}, {"android": PKG}):
        _link(authed_client)
        resp = authed_client.post("/api/app-links/delete", json=side)
        assert resp.status_code == 200, resp.get_json()
        assert _links(authed_client) == []


def test_unlinking_something_not_linked_is_a_404(authed_client):
    assert authed_client.post("/api/app-links/delete", json={"ios": IOS}).status_code == 404


def test_both_apps_must_exist(authed_client, tmp_path):
    _android_app(tmp_path)
    assert _link(authed_client, ios="com.missing.app").status_code == 404
    assert _link(authed_client, android="org.missing.app").status_code == 404
    assert _links(authed_client) == []


def test_malformed_requests_are_refused(authed_client, tmp_path):
    _android_app(tmp_path)
    for payload in ({}, {"ios": IOS}, {"android": PKG}, {"ios": IOS, "android": "not a package"},
                    {"ios": ["x"], "android": PKG}):
        assert authed_client.post("/api/app-links", json=payload).status_code == 400, payload
    assert authed_client.post("/api/app-links/delete", json={}).status_code == 400


def test_an_app_has_at_most_one_partner(authed_client, tmp_path):
    _android_app(tmp_path)
    _android_app(tmp_path, "org.example.other")
    assert _link(authed_client).status_code == 200
    assert _link(authed_client, android="org.example.other").status_code == 409
    assert _links(authed_client) == [{"ios": IOS, "android": PKG}]


def test_apps_with_the_same_id_pair_without_a_link(authed_client, tmp_path):
    _android_app(tmp_path, IOS)
    resp = _link(authed_client, android=IOS)
    assert resp.status_code == 400
    assert "same ID" in resp.get_json()["error"]


def test_deleting_the_ios_app_drops_its_link(authed_client, tmp_path):
    _android_app(tmp_path)
    _link(authed_client)
    assert authed_client.post("/api/delete-app", json={"bundleIdentifier": IOS}).status_code == 200
    assert _links(authed_client) == []


def test_deleting_the_android_app_drops_its_link(authed_client, tmp_path):
    _android_app(tmp_path)
    _link(authed_client)
    assert authed_client.post("/api/android/delete-app", json={"package": PKG}).status_code == 200
    assert _links(authed_client) == []


def test_a_corrupt_store_reads_as_no_links(authed_client, tmp_path):
    (tmp_path / "app-links.json").write_text("{not json")
    assert _links(authed_client) == []


def test_links_need_an_admin_session_not_a_token(authed_client, tmp_path):
    _android_app(tmp_path)
    tok = _token(authed_client)["token"]
    anon = _anon(authed_client)
    for method, path, payload in (("get", "/api/app-links", None),
                                  ("post", "/api/app-links", {"ios": IOS, "android": PKG}),
                                  ("post", "/api/app-links/delete", {"ios": IOS})):
        for headers in ({}, _bearer(tok)):
            resp = getattr(anon, method)(path, json=payload, headers=headers)
            assert resp.status_code == 401, (method, path, headers, resp.status_code)


def test_a_link_to_an_app_removed_some_other_way_does_not_block_a_new_one(authed_client, tmp_path):
    # A source.json restore or a hand-removed APK drops an app without the
    # delete route, so its link stays in the file. The survivor must still be
    # linkable, because the list shows no pair it could unlink.
    _android_app(tmp_path)
    _android_app(tmp_path, "org.example.other")
    assert _link(authed_client).status_code == 200
    (tmp_path / "fdroid" / "metadata" / f"{PKG}.yml").unlink()
    resp = _link(authed_client, android="org.example.other")
    assert resp.status_code == 200, resp.get_json()
    assert _links(authed_client) == [{"ios": IOS, "android": "org.example.other"}]
