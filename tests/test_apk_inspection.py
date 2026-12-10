"""Tests for scripts/apk_inspection.py.

A real binary AndroidManifest.xml cannot be authored by hand in a test (that
is why tests/test_android.py monkeypatches ``_inspect_apk`` wholesale). Here
we exercise the module directly: the "not a readable APK" path needs no
fixture at all (any non-zip file trips pyaxmlparser), and the metadata
validation paths are exercised by monkeypatching ``pyaxmlparser.APK`` with a
fake that returns fixed field values, modelled on tests/test_android.py's
``fake_inspect`` pattern.
"""

import pytest

from scripts.apk_inspection import ApkInspection, ApkInspectionError, inspect_apk


class _FakeApk:
    """Stand-in for pyaxmlparser.APK returning fixed metadata."""

    def __init__(self, package="com.example.app", version_code="42",
                 version_name="4.2", min_sdk=21, target_sdk=34,
                 app_name="Demo", valid=True, signed=True, debuggable=None):
        self.package = package
        self.version_code = version_code
        self.version_name = version_name
        self._min_sdk = min_sdk
        self._target_sdk = target_sdk
        self._app_name = app_name
        self._valid = valid
        self._signed = signed
        self._debuggable = debuggable

    def get_attribute_value(self, tag, attribute):
        assert (tag, attribute) == ("application", "debuggable")
        return self._debuggable

    def is_valid_APK(self):
        return self._valid

    def is_signed(self):
        return self._signed

    def get_min_sdk_version(self):
        return self._min_sdk

    def get_target_sdk_version(self):
        return self._target_sdk

    def get_app_name(self):
        return self._app_name


def _patch_apk(monkeypatch, **fake_kwargs):
    import pyaxmlparser

    def fake_ctor(path):
        return _FakeApk(**fake_kwargs)

    monkeypatch.setattr(pyaxmlparser, "APK", fake_ctor)


def test_rejects_unreadable_file(tmp_path):
    path = tmp_path / "not-an-apk.apk"
    path.write_bytes(b"just some garbage bytes, not a zip archive at all")
    with pytest.raises(ApkInspectionError, match="Not a readable APK"):
        inspect_apk(path, "not-an-apk.apk")


def test_rejects_invalid_androidmanifest(tmp_path, monkeypatch):
    path = tmp_path / "invalid.apk"
    path.write_bytes(b"fake-apk-bytes")
    _patch_apk(monkeypatch, valid=False)
    with pytest.raises(ApkInspectionError, match="Not a valid APK"):
        inspect_apk(path, "invalid.apk")


def test_rejects_invalid_package_name(tmp_path, monkeypatch):
    path = tmp_path / "bad-package.apk"
    path.write_bytes(b"fake-apk-bytes")
    _patch_apk(monkeypatch, package="not_a_valid_package")
    with pytest.raises(ApkInspectionError, match="invalid package name"):
        inspect_apk(path, "bad-package.apk")


def test_rejects_non_integer_version_code(tmp_path, monkeypatch):
    path = tmp_path / "bad-version.apk"
    path.write_bytes(b"fake-apk-bytes")
    _patch_apk(monkeypatch, version_code="not-a-number")
    with pytest.raises(ApkInspectionError, match="non-integer versionCode"):
        inspect_apk(path, "bad-version.apk")


def test_rejects_non_positive_version_code(tmp_path, monkeypatch):
    path = tmp_path / "zero-version.apk"
    path.write_bytes(b"fake-apk-bytes")
    _patch_apk(monkeypatch, version_code="0")
    with pytest.raises(ApkInspectionError, match="must be > 0"):
        inspect_apk(path, "zero-version.apk")


def test_rejects_unsigned_apk(tmp_path, monkeypatch):
    path = tmp_path / "unsigned.apk"
    path.write_bytes(b"fake-apk-bytes")
    _patch_apk(monkeypatch, signed=False)
    with pytest.raises(ApkInspectionError, match="APK is unsigned"):
        inspect_apk(path, "unsigned.apk")


def test_accepts_happy_path(tmp_path, monkeypatch):
    path = tmp_path / "good.apk"
    path.write_bytes(b"fake-apk-bytes")
    _patch_apk(monkeypatch)
    result = inspect_apk(path, "good.apk")
    assert isinstance(result, ApkInspection)
    assert result.package == "com.example.app"
    assert result.version_code == 42
    assert result.version_name == "4.2"
    assert result.min_sdk == 21
    assert result.target_sdk == 34
    assert result.app_name == "Demo"


def test_error_message_carries_label(tmp_path, monkeypatch):
    path = tmp_path / "labeled.apk"
    path.write_bytes(b"fake-apk-bytes")
    _patch_apk(monkeypatch, valid=False)
    with pytest.raises(ApkInspectionError, match=r"^job 42: Not a valid APK"):
        inspect_apk(path, "job 42")


def _zip_with(path, members):
    import zipfile
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, size in members.items():
            with zf.open(name, "w", force_zip64=True) as handle:
                remaining = size
                while remaining:
                    step = min(remaining, 1 << 20)
                    handle.write(b"\0" * step)
                    remaining -= step


def test_rejects_oversized_manifest_before_parsing(tmp_path, monkeypatch):
    import scripts.apk_inspection as mod
    path = tmp_path / "bomb.apk"
    _zip_with(path, {"AndroidManifest.xml": mod.MAX_MANIFEST_BYTES + 1})

    def never(*_a, **_k):
        raise AssertionError("pyaxmlparser must not be reached")
    import pyaxmlparser
    monkeypatch.setattr(pyaxmlparser, "APK", never)
    with pytest.raises(ApkInspectionError, match="implausibly large"):
        inspect_apk(path, "bomb.apk")


def test_oversized_resources_skips_label_instead_of_inflating(tmp_path, monkeypatch):
    import scripts.apk_inspection as mod
    path = tmp_path / "big.apk"
    _zip_with(path, {"AndroidManifest.xml": 10, "resources.arsc": mod.MAX_RESOURCES_BYTES + 1})

    class NoLabel(_FakeApk):
        def get_app_name(self):
            raise AssertionError("resources.arsc must not be read")
    import pyaxmlparser
    monkeypatch.setattr(pyaxmlparser, "APK", lambda _p: NoLabel())
    result = inspect_apk(path, "big.apk")
    assert result.app_name == "com.example.app"


def _png(size, color):
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGBA", (size, size), color).save(buf, format="PNG")
    return buf.getvalue()


def test_extract_apk_icon_prefers_highest_density_launcher_raster(tmp_path):
    import io, zipfile
    from PIL import Image
    from scripts.apk_inspection import extract_apk_icon
    path = tmp_path / "a.apk"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("AndroidManifest.xml", b"not a real manifest")
        zf.writestr("res/mipmap-mdpi-v4/ic_launcher.png", _png(48, (255, 0, 0, 255)))
        zf.writestr("res/mipmap-xxxhdpi-v4/ic_launcher.png", _png(192, (0, 255, 0, 255)))
        zf.writestr("res/drawable-xxxhdpi-v4/splash.png", _png(1024, (0, 0, 0, 255)))
    img = Image.open(io.BytesIO(extract_apk_icon(path)))
    assert img.size == (192, 192)
    assert img.convert("RGB").getpixel((5, 5)) == (0, 255, 0)


def test_extract_apk_icon_composites_raster_adaptive_layers(tmp_path):
    import io, zipfile
    from PIL import Image
    from scripts.apk_inspection import extract_apk_icon
    path = tmp_path / "b.apk"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("AndroidManifest.xml", b"x")
        zf.writestr("res/mipmap-anydpi-v26/ic_launcher.xml", b"<adaptive-icon/>")
        zf.writestr("res/mipmap-xxhdpi-v4/ic_launcher_background.png", _png(108, (0, 0, 255, 255)))
        fg = Image.new("RGBA", (108, 108), (0, 0, 0, 0))
        fg.paste((255, 0, 0, 255), (34, 34, 74, 74))
        buf = io.BytesIO(); fg.save(buf, format="PNG")
        zf.writestr("res/mipmap-xxhdpi-v4/ic_launcher_foreground.png", buf.getvalue())
    img = Image.open(io.BytesIO(extract_apk_icon(path))).convert("RGB")
    assert img.getpixel((5, 5)) == (0, 0, 255)      # background shows at the edge
    assert img.getpixel((54, 54)) == (255, 0, 0)    # foreground on top in the centre


def test_extract_apk_icon_none_without_rasters_and_never_raises(tmp_path):
    import zipfile
    from scripts.apk_inspection import extract_apk_icon
    path = tmp_path / "c.apk"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("AndroidManifest.xml", b"x")
        zf.writestr("res/drawable/ic_launcher_foreground.xml", b"<vector/>")
    assert extract_apk_icon(path) is None
    (tmp_path / "d.apk").write_bytes(b"garbage")
    assert extract_apk_icon(tmp_path / "d.apk") is None


@pytest.mark.parametrize("value,expected", [(None, False), ("false", False), ("true", True), (True, True)])
def test_debuggable_flag(tmp_path, monkeypatch, value, expected):
    _patch_apk(monkeypatch, debuggable=value)
    path = tmp_path / "a.apk"
    path.write_bytes(b"x")
    assert inspect_apk(str(path)).debuggable is expected


# --- vector-only launcher icons ----------------------------------------------

_VECTOR_FIXTURE = __import__("pathlib").Path(__file__).parent / "fixtures" / "vector_icon_apk" / "vector_icon.apk"


def test_extract_apk_icon_renders_a_real_vector_adaptive_icon():
    """tests/fixtures/vector_icon_apk is a resources-only APK that aapt2 built
    from src/: binary XML and a real resources.arsc, no rasters. Its adaptive
    icon is a blue colour resource behind a red 40dp square drawn through a
    scaled group. Launchers show the centre 72dp of the 108dp layers."""
    import io
    from PIL import Image
    from scripts.apk_inspection import extract_apk_icon
    img = Image.open(io.BytesIO(extract_apk_icon(_VECTOR_FIXTURE))).convert("RGBA")
    assert img.size == (512, 512)
    assert img.getpixel((256, 256)) == (255, 0, 0, 255)   # foreground square in the centre
    assert img.getpixel((40, 256)) == (0, 0, 255, 255)    # background outside it
    assert img.getpixel((2, 2))[3] == 0                   # rounded mask clears the corner
    # The square spans 34..74dp of the layer, 16..56 of the 72dp view.
    edge = round(16 / 72 * 512)
    assert img.getpixel((edge - 4, 256))[:3] == (0, 0, 255)
    assert img.getpixel((edge + 4, 256))[:3] == (255, 0, 0)


class _FakeResources:
    def __init__(self, values):
        self.values = values

    def get_resolved_res_configs(self, res_id):
        class Config:
            def get_density(self):
                return 0
        return [(Config(), self.values[res_id])] if res_id in self.values else []


class _FakeVectorApk:
    def __init__(self, values):
        self.resources = _FakeResources(values)

    def get_app_icon(self, max_dpi=65536):
        return "res/mipmap-anydpi-v26/ic_launcher.xml"

    def get_attribute_value(self, tag, attribute):
        return "@7F010000" if (tag, attribute) == ("application", "icon") else None

    def get_android_resources(self):
        return self.resources


def _vector_apk(tmp_path, monkeypatch, members, values=None):
    """An APK of plain-XML drawables whose manifest icon is
    res/mipmap-anydpi-v26/ic_launcher.xml (resource 0x7F010000)."""
    import zipfile
    import pyaxmlparser
    path = tmp_path / "v.apk"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("AndroidManifest.xml", b"x")
        zf.writestr("resources.arsc", b"x")
        for name, text in members.items():
            zf.writestr(name, text)
    table = {0x7F010000: "res/mipmap-anydpi-v26/ic_launcher.xml", **(values or {})}
    monkeypatch.setattr(pyaxmlparser, "APK", lambda p: _FakeVectorApk(table))
    return path


def _render(path):
    import io
    from PIL import Image
    from scripts.apk_inspection import extract_apk_icon
    png = extract_apk_icon(path)
    return None if png is None else Image.open(io.BytesIO(png)).convert("RGBA")


_NS = 'xmlns:android="http://schemas.android.com/apk/res/android"'
_ADAPTIVE = (f'<adaptive-icon {_NS}><background android:drawable="@7F020000"/>'
             f'<foreground android:drawable="@7F020001"/></adaptive-icon>')


def _vector(body, viewport=108):
    return (f'<vector {_NS} android:width="108dp" android:height="108dp" '
            f'android:viewportWidth="{viewport}" android:viewportHeight="{viewport}">{body}</vector>')


def test_vector_icon_even_odd_hole_shows_the_background(tmp_path, monkeypatch):
    ring = "M24,24h60v60h-60z M44,44h20v20h-20z"
    path = _vector_apk(tmp_path, monkeypatch, {
        "res/mipmap-anydpi-v26/ic_launcher.xml": _ADAPTIVE,
        "res/fg.xml": _vector(f'<path android:fillColor="#FFFFFFFF" android:fillType="1" android:pathData="{ring}"/>'),
    }, {0x7F020000: "#FF00FF00", 0x7F020001: "res/fg.xml"})
    img = _render(path)
    assert img.getpixel((256, 256))[:3] == (0, 255, 0)     # the hole
    assert img.getpixel((100, 256))[:3] == (255, 255, 255)  # the ring


def test_vector_icon_shape_gradient_runs_top_to_bottom_at_270(tmp_path, monkeypatch):
    shape = (f'<shape {_NS}><gradient android:startColor="#FFFF0000" android:endColor="#FF0000FF" '
             f'android:angle="270"/></shape>')
    path = _vector_apk(tmp_path, monkeypatch, {
        "res/mipmap-anydpi-v26/ic_launcher.xml": _ADAPTIVE,
        "res/bg.xml": shape,
        "res/fg.xml": _vector(""),
    }, {0x7F020000: "res/bg.xml", 0x7F020001: "res/fg.xml"})
    img = _render(path)
    top, bottom = img.getpixel((256, 8)), img.getpixel((256, 503))
    assert top[0] > 150 and top[2] < 100
    assert bottom[2] > 150 and bottom[0] < 100


def test_vector_icon_clip_path_clips_the_following_siblings(tmp_path, monkeypatch):
    body = ('<group><clip-path android:pathData="M0,0h54v108h-54z"/>'
            '<path android:fillColor="#FFFF0000" android:pathData="M0,0h108v108h-108z"/></group>')
    path = _vector_apk(tmp_path, monkeypatch, {
        "res/mipmap-anydpi-v26/ic_launcher.xml": _ADAPTIVE,
        "res/fg.xml": _vector(body),
    }, {0x7F020000: "#FF0000FF", 0x7F020001: "res/fg.xml"})
    img = _render(path)
    assert img.getpixel((128, 256))[:3] == (255, 0, 0)  # left half: clipped-in foreground
    assert img.getpixel((384, 256))[:3] == (0, 0, 255)  # right half: background


def test_vector_icon_never_injects_attribute_text_into_the_svg(tmp_path, monkeypatch):
    """pathData is untrusted; one that would close the attribute and smuggle
    in an element is dropped, so only the background draws."""
    evil = 'M0,0h108v108h-108z"/><image href="file:///etc/passwd'
    path = _vector_apk(tmp_path, monkeypatch, {
        "res/mipmap-anydpi-v26/ic_launcher.xml": _ADAPTIVE,
        "res/fg.xml": _vector(f'<path android:fillColor="#FFFF0000" android:pathData={__import__("xml.sax.saxutils", fromlist=["quoteattr"]).quoteattr(evil)}/>'),
    }, {0x7F020000: "#FF0000FF", 0x7F020001: "res/fg.xml"})
    img = _render(path)
    assert img.getpixel((256, 256))[:3] == (0, 0, 255)


def test_vector_icon_over_budget_or_reference_loop_never_raises(tmp_path, monkeypatch):
    from scripts import apk_inspection
    many = "".join('<path android:fillColor="#FFFF0000" android:pathData="M0,0h1v1z"/>'
                   for _ in range(apk_inspection._MAX_VECTOR_NODES + 1))
    path = _vector_apk(tmp_path, monkeypatch, {
        "res/mipmap-anydpi-v26/ic_launcher.xml": _ADAPTIVE,
        "res/fg.xml": _vector(many),
    }, {0x7F020000: "@7F020000", 0x7F020001: "res/fg.xml"})   # the background refers to itself
    assert _render(path) is None
