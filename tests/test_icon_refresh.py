"""An iOS app's icon follows its IPA unless the operator chose one.

Feather extracts an icon from the IPA when an app has none. Before this,
a later version with a new icon never replaced it, because Feather could
not tell an extracted icon from one the operator uploaded: both live at
/icons/<bundle>/icon.<ext>. data/icon-sources.json now records which is
which. An app from before that record counts as IPA-sourced only when its
stored icon matches the icon in the previous version's IPA.

Hosted icon URLs carry ?v=<content hash>, so a replaced icon gets a new
URL and phones that cache images by URL fetch it.
"""
import io
import json

from tests.test_routes import client, authed_client, _ipa_with_icon, _catalog_app  # noqa: F401

RED, BLUE, GREEN = (200, 30, 30), (0, 0, 255), (0, 160, 0)


def _png(color):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (120, 120), color).save(buf, format="PNG")
    buf.seek(0)
    return buf


def _add_app(client, bundle_id, color, version="1.0", **extra):
    data = {"name": "Iconic", "bundleIdentifier": bundle_id, "developerName": "x", "version": version,
            "ipaFile": (io.BytesIO(_ipa_with_icon(bundle_id, version, color)), "a.ipa")}
    data.update(extra)
    resp = client.post("/api/add-app", data=data, content_type="multipart/form-data")
    assert resp.status_code == 200, resp.get_json()


def _add_version(client, bundle_id, version, color):
    resp = client.post("/api/add-version", data={
        "bundleIdentifier": bundle_id, "version": version,
        "ipaFile": (io.BytesIO(_ipa_with_icon(bundle_id, version, color)), "b.ipa")},
        content_type="multipart/form-data")
    assert resp.status_code == 200, resp.get_json()


def _served_color(client, bundle_id):
    from PIL import Image
    url = _catalog_app(client, bundle_id)["iconURL"]
    resp = client.get(url.split("localhost", 1)[-1])
    assert resp.status_code == 200, url
    return Image.open(io.BytesIO(resp.data)).convert("RGB").getpixel((60, 60))


def _forget_sources(tmp_path):
    """Make every app look like one stored before icon-sources.json existed."""
    (tmp_path / "icon-sources.json").unlink(missing_ok=True)


def test_new_version_replaces_an_icon_taken_from_the_ipa(authed_client):
    _add_app(authed_client, "com.test.follow", RED)
    first_url = _catalog_app(authed_client, "com.test.follow")["iconURL"]
    assert _served_color(authed_client, "com.test.follow") == RED
    _add_version(authed_client, "com.test.follow", "2.0", BLUE)
    assert _served_color(authed_client, "com.test.follow") == BLUE
    # A new URL, so a phone that cached the old icon by URL fetches this one.
    assert _catalog_app(authed_client, "com.test.follow")["iconURL"] != first_url


def test_new_version_keeps_an_uploaded_icon(authed_client):
    _add_app(authed_client, "com.test.mine", RED, iconFile=(_png(GREEN), "icon.png"))
    url = _catalog_app(authed_client, "com.test.mine")["iconURL"]
    assert _served_color(authed_client, "com.test.mine") == GREEN
    _add_version(authed_client, "com.test.mine", "2.0", BLUE)
    assert _served_color(authed_client, "com.test.mine") == GREEN
    assert _catalog_app(authed_client, "com.test.mine")["iconURL"] == url


def test_icon_uploaded_later_in_the_editor_is_kept(authed_client):
    _add_app(authed_client, "com.test.edit", RED)
    resp = authed_client.post("/api/update-app", data={
        "bundleIdentifier": "com.test.edit", "iconFile": (_png(GREEN), "icon.png")},
        content_type="multipart/form-data")
    assert resp.status_code == 200, resp.get_json()
    _add_version(authed_client, "com.test.edit", "2.0", BLUE)
    assert _served_color(authed_client, "com.test.edit") == GREEN


def test_an_older_version_does_not_replace_the_icon(authed_client):
    _add_app(authed_client, "com.test.backport", RED, version="2.0")
    _add_version(authed_client, "com.test.backport", "1.0", BLUE)
    assert _served_color(authed_client, "com.test.backport") == RED


def test_legacy_icon_that_matches_the_previous_ipa_follows_the_new_version(authed_client, tmp_path):
    _add_app(authed_client, "com.test.legacy", RED)
    _forget_sources(tmp_path)
    _add_version(authed_client, "com.test.legacy", "2.0", BLUE)
    assert _served_color(authed_client, "com.test.legacy") == BLUE
    assert json.loads((tmp_path / "icon-sources.json").read_text())["com.test.legacy"] == "ipa"


def test_legacy_icon_that_differs_from_the_previous_ipa_is_kept(authed_client, tmp_path):
    _add_app(authed_client, "com.test.hand", RED)
    # An icon uploaded by hand before icon-sources.json existed.
    (tmp_path / "icons" / "com.test.hand" / "icon.png").write_bytes(_png(GREEN).getvalue())
    _forget_sources(tmp_path)
    _add_version(authed_client, "com.test.hand", "2.0", BLUE)
    assert _served_color(authed_client, "com.test.hand") == GREEN
    assert json.loads((tmp_path / "icon-sources.json").read_text())["com.test.hand"] == "operator"


def test_use_ipa_icon_replaces_an_uploaded_icon_and_follows_from_then_on(authed_client):
    _add_app(authed_client, "com.test.reset", RED, iconFile=(_png(GREEN), "icon.png"))
    resp = authed_client.post("/api/icons/from-ipa", json={"bundleIdentifier": "com.test.reset"})
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["success"] is True
    assert _served_color(authed_client, "com.test.reset") == RED
    _add_version(authed_client, "com.test.reset", "2.0", BLUE)
    assert _served_color(authed_client, "com.test.reset") == BLUE


def test_use_ipa_icon_needs_an_admin_session(client):
    resp = client.post("/api/icons/from-ipa", json={"bundleIdentifier": "com.example.app"})
    assert resp.status_code == 401


def test_use_ipa_icon_reports_an_unknown_app(authed_client):
    resp = authed_client.post("/api/icons/from-ipa", json={"bundleIdentifier": "com.test.nope"})
    assert resp.status_code == 404
    assert resp.get_json()["success"] is False


def test_deleting_an_app_forgets_its_icon_source(authed_client, tmp_path):
    _add_app(authed_client, "com.test.gone", RED, iconFile=(_png(GREEN), "icon.png"))
    assert authed_client.post("/api/delete-app", json={"bundleIdentifier": "com.test.gone"}).status_code == 200
    sources = json.loads((tmp_path / "icon-sources.json").read_text())
    assert "com.test.gone" not in sources
    # Re-adding it starts fresh: its icon comes from the IPA and follows it.
    _add_app(authed_client, "com.test.gone", RED)
    _add_version(authed_client, "com.test.gone", "2.0", BLUE)
    assert _served_color(authed_client, "com.test.gone") == BLUE
