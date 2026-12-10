"""Inspection of an APK's binary AndroidManifest via pyaxmlparser."""

import math
import re
import struct
import zipfile
import zlib
from dataclasses import dataclass
from xml.sax.saxutils import quoteattr


ANDROID_PACKAGE_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$')

# pyaxmlparser inflates AndroidManifest.xml and resources.arsc fully in
# memory; a 1 MB APK with a bomb in resources.arsc otherwise costs ~2 GB.
# _member_sizes checks the caps against the real inflated size.
# The manifest is tiny in practice; resources.arsc is only read for the
# app label, so an oversized one is skipped rather than rejected.
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_RESOURCES_BYTES = 64 * 1024 * 1024


_SIZE_CAPS = {"AndroidManifest.xml": MAX_MANIFEST_BYTES, "resources.arsc": MAX_RESOURCES_BYTES}


def _inflated_size(fh, info, cap):
    """Bytes the member really inflates to, counted up to cap + 1.

    zipfile itself stops at the declared size, so it cannot measure this.
    This inflates the raw stream instead, with a bounded output."""
    fh.seek(info.header_offset)
    local = fh.read(30)
    if len(local) != 30 or local[:4] != b"PK\x03\x04":
        raise ValueError("bad local header")
    name_len, extra_len = struct.unpack("<HH", local[26:30])
    fh.seek(info.header_offset + 30 + name_len + extra_len)
    remaining = info.compress_size
    if info.compress_type == zipfile.ZIP_STORED:
        return remaining
    if info.compress_type != zipfile.ZIP_DEFLATED:
        return cap + 1                       # Android only uses stored/deflated
    inflater = zlib.decompressobj(-zlib.MAX_WBITS)
    total = 0
    while total <= cap and not inflater.eof:
        data = inflater.unconsumed_tail
        if not data:
            if remaining <= 0:
                break
            data = fh.read(min(1 << 20, remaining))
            if not data:
                break
            remaining -= len(data)
        total += len(inflater.decompress(data, cap + 1 - total))
    return total


def _member_sizes(path):
    """Real inflated sizes of the members pyaxmlparser reads whole, or None
    when the zip is unreadable (let pyaxmlparser produce its usual error).

    The declared size in the central directory is attacker-written. A 1 MB
    APK declaring a 1000-byte manifest inflated to 2.1 GB inside pyaxmlparser.
    A size above a cap means "too large", whatever the header claims."""
    sizes = {}
    try:
        with zipfile.ZipFile(path) as archive, open(path, "rb") as fh:
            for name, cap in _SIZE_CAPS.items():
                try:
                    info = archive.getinfo(name)
                except KeyError:
                    continue
                sizes[name] = max(_inflated_size(fh, info, cap), info.file_size)
    except (OSError, zipfile.BadZipFile, ValueError, zlib.error, struct.error):
        return None
    return sizes


class ApkInspectionError(RuntimeError):
    """An APK file is unreadable or declares invalid identity/version metadata."""


@dataclass(frozen=True)
class ApkInspection:
    package: str
    version_code: int
    version_name: str
    min_sdk: str = None
    target_sdk: str = None
    app_name: str = None
    debuggable: bool = False


def _is_debuggable(apk):
    """android:debuggable="true" on <application>. fdroidserver only warns
    about it and publishes anyway, so the uploader has to be told here."""
    try:
        value = apk.get_attribute_value("application", "debuggable")
    except Exception:
        return False
    return str(value).strip().lower() in ("true", "1", "-1")


def inspect_apk(path, label="APK"):
    """Read identity and version out of an APK's binary AndroidManifest.

    Raises only ApkInspectionError. pyaxmlparser can also raise
    AssertionError, struct.error or its own BrokenAPKError on a truncated
    resources.arsc or signing block, which callers treated as crashes."""
    try:
        return _inspect_apk(path, label)
    except ApkInspectionError:
        raise
    except Exception as e:
        safe_label = str(label or "APK").replace("\n", " ").replace("\r", " ")[:200]
        raise ApkInspectionError(f"{safe_label}: Not a readable APK ({type(e).__name__})")


def _inspect_apk(path, label="APK"):
    """Read identity and version out of an APK's binary AndroidManifest.

    Returns an ApkInspection or raises ApkInspectionError with an
    operator-readable message. pyaxmlparser returns version_code as a
    *string*; it is converted here so callers never compare "10" < "9".
    """
    safe_label = str(label or "APK").replace("\n", " ").replace("\r", " ")[:200]
    from pyaxmlparser import APK  # imported lazily to keep import fast for tests
    sizes = _member_sizes(path)
    if sizes is not None and sizes.get("AndroidManifest.xml", 0) > MAX_MANIFEST_BYTES:
        raise ApkInspectionError(f"{safe_label}: AndroidManifest.xml is implausibly large")
    read_label = sizes is None or sizes.get("resources.arsc", 0) <= MAX_RESOURCES_BYTES
    try:
        apk = APK(path)
    except Exception as e:
        raise ApkInspectionError(f"{safe_label}: Not a readable APK: {e}")
    if not apk.is_valid_APK():
        raise ApkInspectionError(f"{safe_label}: Not a valid APK (no AndroidManifest.xml)")
    package = apk.package or ""
    if not ANDROID_PACKAGE_RE.match(package):
        raise ApkInspectionError(f"{safe_label}: APK declares an invalid package name: {package!r}")
    try:
        version_code = int(apk.version_code)
    except (TypeError, ValueError):
        raise ApkInspectionError(
            f"{safe_label}: APK declares a non-integer versionCode: {apk.version_code!r}"
        )
    if version_code <= 0:
        raise ApkInspectionError(f"{safe_label}: APK declares versionCode {version_code}; must be > 0")
    # `fdroid update` never publishes an unsigned APK. It logs "Skipping ...
    # with invalid signature" and still exits 0, so accepting one here would
    # report "Added" for a version that can never reach the index.
    if not apk.is_signed():
        raise ApkInspectionError(
            f"{safe_label}: APK is unsigned (no v1/v2/v3 signature); "
            "F-Droid cannot publish it -- upload the signed release build"
        )
    return ApkInspection(
        package=package,
        version_code=version_code,
        version_name=apk.version_name or str(version_code),
        min_sdk=apk.get_min_sdk_version(),
        target_sdk=apk.get_target_sdk_version(),
        app_name=(apk.get_app_name() if read_label else None) or package,
        debuggable=_is_debuggable(apk),
    )


# --- launcher icon -----------------------------------------------------------

MAX_ICON_MEMBER_BYTES = 8 * 1024 * 1024
_ICON_OUTPUT_PX = 512
_RASTER_EXTS = (".png", ".webp", ".jpg", ".jpeg")
_DENSITY_RANK = {"ldpi": 1, "mdpi": 2, "tvdpi": 3, "hdpi": 4, "xhdpi": 5, "xxhdpi": 6, "xxxhdpi": 7}
_LAUNCHER_NAMES = ("ic_launcher", "ic_launcher_round", "app_icon", "launcher_icon", "icon")


def _density(name):
    folder = name.split("/")[1] if name.count("/") >= 2 else ""
    for part in folder.split("-")[1:]:
        if part in _DENSITY_RANK:
            return _DENSITY_RANK[part]
    return 0


def _open_raster(archive, name):
    """Decoded RGBA image for one archive member, or None."""
    from PIL import Image
    import io
    try:
        info = archive.getinfo(name)
        if info.file_size > MAX_ICON_MEMBER_BYTES:
            return None
        with archive.open(info) as handle:
            raw = handle.read(MAX_ICON_MEMBER_BYTES + 1)
        img = Image.open(io.BytesIO(raw))
        if img.size[0] * img.size[1] > 4096 * 4096:
            return None
        img.load()
        return img.convert("RGBA")
    except Exception:
        return None


def _best_by_basename(names, basenames):
    """Rasters whose file name (without extension) is in basenames,
    highest density first."""
    hits = [n for n in names
            if n.startswith("res/") and n.lower().endswith(_RASTER_EXTS)
            and n.rsplit("/", 1)[-1].rsplit(".", 1)[0] in basenames
            and ("/mipmap" in n or "/drawable" in n)]
    return sorted(hits, key=lambda n: (_density(n), n), reverse=True)


# --- Vector-only launcher icons ---------------------------------------------
# Apps with minSdk >= 26 often ship nothing but an adaptive icon whose layers
# are VectorDrawables, so neither fdroidserver nor the raster search above
# finds an icon. _VectorIcon translates the drawable subset launcher icons use
# (vector paths and groups, colours, gradients, insets, layer lists) into one
# SVG, and resvg rasterises it. The XML is untrusted: every value reaches the
# SVG only after validation and escaping, and the walk is bounded.

_ANDROID_NS = "{http://schemas.android.com/apk/res/android}"
_MAX_VECTOR_NODES = 5000
_MAX_PATH_CHARS = 1024 * 1024
_MAX_DRAWABLE_DEPTH = 6
_PATH_DATA_RE = re.compile(r'^[0-9MmLlHhVvCcSsQqTtAaZzEe.,+\-\s]*$')
_COLOR_RE = re.compile(r'^#([0-9A-Fa-f]{3,4}|[0-9A-Fa-f]{6}|[0-9A-Fa-f]{8})$')
_REF_RE = re.compile(r'^@(?:android:)?([0-9A-Fa-f]{8})$')
_LINE_CAPS = {"0": "butt", "1": "round", "2": "square", "butt": "butt", "round": "round", "square": "square"}
_LINE_JOINS = {"0": "miter", "1": "round", "2": "bevel", "miter": "miter", "round": "round", "bevel": "bevel"}
_GRADIENT_TYPES = {"0": "linear", "1": "radial", "2": "sweep", "linear": "linear", "radial": "radial", "sweep": "sweep"}
# Adaptive layers are 108dp squares; launchers show the centre 72dp through
# a mask. The corner radius approximates the rounded square most use.
_ADAPTIVE_VIEW = "18 18 72 72"
_ADAPTIVE_CORNER = 16


class _VectorBudgetExceeded(Exception):
    pass


def _parse_color(value):
    """Android #RGB/#ARGB/#RRGGBB/#AARRGGBB as ("#rrggbb", alpha), or None."""
    if not isinstance(value, str) or not _COLOR_RE.match(value):
        return None
    digits = value[1:]
    if len(digits) in (3, 4):
        digits = "".join(c * 2 for c in digits)
    alpha = int(digits[:2], 16) / 255 if len(digits) == 8 else 1.0
    return "#" + digits[-6:].lower(), alpha


def _num(value, default=0.0):
    """A finite float from an attribute such as "4.5" or "108.000000dip"."""
    if value is None:
        return default
    m = re.match(r'^\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)', str(value))
    if not m:
        return default
    out = float(m.group(1))
    return out if math.isfinite(out) and abs(out) < 1e7 else default


def _fmt(value):
    return format(value, ".6g")


class _VectorIcon:
    """SVG for one launcher drawable. read_xml(member) returns a decoded
    root element or None; resolve(resource_id) returns the referenced value
    (a colour literal or an archive member name) or None."""

    def __init__(self, read_xml, resolve, read_raster=None):
        self.read_xml = read_xml
        self.resolve = resolve
        self.read_raster = read_raster
        self.defs = []
        self.nodes = 0
        self.path_chars = 0

    def _tick(self):
        self.nodes += 1
        if self.nodes > _MAX_VECTOR_NODES:
            raise _VectorBudgetExceeded()

    def _id(self, prefix):
        return f"{prefix}{len(self.defs)}"

    def _attr(self, el, name):
        value = el.get(_ANDROID_NS + name)
        return el.get("android:" + name) if value is None else value

    def _value(self, raw, depth=0):
        """The attribute with resource references followed, or None."""
        if raw is None:
            return None
        m = _REF_RE.match(str(raw))
        if not m:
            return str(raw)
        if depth >= _MAX_DRAWABLE_DEPTH:
            return None
        target = self.resolve(int(m.group(1), 16))
        return None if target is None else self._value(target, depth + 1)

    @staticmethod
    def _children(el):
        return [c for c in el if isinstance(c.tag, str)]

    # -- paints -------------------------------------------------------------
    def _paint(self, raw, box):
        """(svg paint, opacity) for a colour, complex-colour or gradient
        reference; ("none", 1.0) when it cannot be expressed."""
        value = self._value(raw)
        color = _parse_color(value)
        if color:
            return color
        if not value or not value.startswith("res/") or not value.endswith(".xml"):
            return "none", 1.0
        root = self.read_xml(value)
        if root is None:
            return "none", 1.0
        if root.tag == "selector":
            # A colour state list: its stateless item is the default.
            items = self._children(root)
            plain = [i for i in items if not any(k.split("}")[-1].startswith("state_") for k in i.keys())]
            for item in (plain or items[-1:]):
                color = _parse_color(self._value(self._attr(item, "color")))
                if color:
                    return color
            return "none", 1.0
        if root.tag == "gradient":
            return self._gradient(root, box), 1.0
        return "none", 1.0

    def _gradient(self, el, box):
        """A gradient def for <gradient> in a vector (absolute start/end/centre
        coordinates) or a <shape> (angle and relative centre over box)."""
        kind = _GRADIENT_TYPES.get(str(self._attr(el, "type") or "0"), "linear")
        stops = []
        for item in self._children(el):
            if item.tag != "item":
                continue
            color = _parse_color(self._value(self._attr(item, "color")))
            if color:
                stops.append((min(max(_num(self._attr(item, "offset")), 0.0), 1.0), color))
        if not stops:
            for name, offset in (("startColor", 0.0), ("centerColor", 0.5), ("endColor", 1.0)):
                color = _parse_color(self._value(self._attr(el, name)))
                if color:
                    stops.append((offset, color))
        if not stops:
            return "none"
        if kind == "sweep" or len(stops) == 1:
            # SVG has no sweep gradient; the first colour is a fair stand-in.
            return stops[0][1][0]
        gid = self._id("g")
        stop_svg = "".join(f'<stop offset="{_fmt(o)}" stop-color="{c}" stop-opacity="{_fmt(a)}"/>'
                           for o, (c, a) in sorted(stops, key=lambda s: s[0]))
        x, y, w, h = box
        has_points = self._attr(el, "startX") is not None or self._attr(el, "centerX") is not None
        if kind == "radial":
            if has_points:
                cx, cy = _num(self._attr(el, "centerX")), _num(self._attr(el, "centerY"))
            else:
                cx = x + w * _num(self._attr(el, "centerX"), 0.5)
                cy = y + h * _num(self._attr(el, "centerY"), 0.5)
            r = max(_num(self._attr(el, "gradientRadius"), max(w, h) / 2), 1e-3)
            self.defs.append(f'<radialGradient id="{gid}" gradientUnits="userSpaceOnUse" cx="{_fmt(cx)}" '
                             f'cy="{_fmt(cy)}" r="{_fmt(r)}">{stop_svg}</radialGradient>')
        else:
            if has_points:
                x1, y1 = _num(self._attr(el, "startX")), _num(self._attr(el, "startY"))
                x2, y2 = _num(self._attr(el, "endX")), _num(self._attr(el, "endY"))
            else:
                # <shape> angles count counter-clockwise from left-to-right.
                angle = math.radians(_num(self._attr(el, "angle")))
                dx, dy = math.cos(angle) * w / 2, -math.sin(angle) * h / 2
                x1, y1 = x + w / 2 - dx, y + h / 2 - dy
                x2, y2 = x + w / 2 + dx, y + h / 2 + dy
            self.defs.append(f'<linearGradient id="{gid}" gradientUnits="userSpaceOnUse" x1="{_fmt(x1)}" '
                             f'y1="{_fmt(y1)}" x2="{_fmt(x2)}" y2="{_fmt(y2)}">{stop_svg}</linearGradient>')
        return f"url(#{gid})"

    # -- vectors ------------------------------------------------------------
    def _path_data(self, el):
        d = self._value(self._attr(el, "pathData")) or ""
        if not _PATH_DATA_RE.match(d):
            return None
        self.path_chars += len(d)
        if self.path_chars > _MAX_PATH_CHARS:
            raise _VectorBudgetExceeded()
        return d

    def _vector_path(self, el, box):
        d = self._path_data(el)
        if not d:
            return ""
        fill, fill_alpha = self._paint(self._attr(el, "fillColor"), box)
        stroke, stroke_alpha = self._paint(self._attr(el, "strokeColor"), box)
        parts = [f'd={quoteattr(d)}', f'fill="{fill}"']
        fill_alpha *= _num(self._attr(el, "fillAlpha"), 1.0)
        if fill_alpha < 1:
            parts.append(f'fill-opacity="{_fmt(max(fill_alpha, 0.0))}"')
        if str(self._attr(el, "fillType")) in ("1", "evenOdd"):
            parts.append('fill-rule="evenodd"')
        width = _num(self._attr(el, "strokeWidth"))
        if stroke != "none" and width > 0:
            stroke_alpha *= _num(self._attr(el, "strokeAlpha"), 1.0)
            parts += [f'stroke="{stroke}"', f'stroke-width="{_fmt(width)}"',
                      f'stroke-opacity="{_fmt(max(stroke_alpha, 0.0))}"',
                      f'stroke-linecap="{_LINE_CAPS.get(str(self._attr(el, "strokeLineCap")), "butt")}"',
                      f'stroke-linejoin="{_LINE_JOINS.get(str(self._attr(el, "strokeLineJoin")), "miter")}"',
                      f'stroke-miterlimit="{_fmt(max(_num(self._attr(el, "strokeMiterLimit"), 4.0), 1.0))}"']
        return "<path " + " ".join(parts) + "/>"

    def _vector_children(self, el, box, depth):
        if depth > _MAX_DRAWABLE_DEPTH * 4:
            raise _VectorBudgetExceeded()
        out = []
        children = self._children(el)
        for i, child in enumerate(children):
            self._tick()
            if child.tag == "path":
                out.append(self._vector_path(child, box))
            elif child.tag == "group":
                px, py = _num(self._attr(child, "pivotX")), _num(self._attr(child, "pivotY"))
                tx, ty = _num(self._attr(child, "translateX")), _num(self._attr(child, "translateY"))
                sx, sy = _num(self._attr(child, "scaleX"), 1.0), _num(self._attr(child, "scaleY"), 1.0)
                rot = _num(self._attr(child, "rotation"))
                transform = (f"translate({_fmt(tx + px)} {_fmt(ty + py)}) rotate({_fmt(rot)}) "
                             f"scale({_fmt(sx)} {_fmt(sy)}) translate({_fmt(-px)} {_fmt(-py)})")
                out.append(f'<g transform="{transform}">{self._vector_children(child, box, depth + 1)}</g>')
            elif child.tag == "clip-path":
                # A clip-path clips the siblings after it, in the group's space.
                d = self._path_data(child)
                if d:
                    cid = self._id("c")
                    self.defs.append(f'<clipPath id="{cid}" clipPathUnits="userSpaceOnUse"><path d={quoteattr(d)}/></clipPath>')
                    inner = self._vector_children(_Siblings(children[i + 1:]), box, depth + 1)
                    out.append(f'<g clip-path="url(#{cid})">{inner}</g>')
                    break
        return "".join(out)

    def _vector(self, el, box):
        vw = _num(self._attr(el, "viewportWidth"), 0.0)
        vh = _num(self._attr(el, "viewportHeight"), 0.0)
        if vw <= 0 or vh <= 0:
            return ""
        body = self._vector_children(el, (0.0, 0.0, vw, vh), 0)
        alpha = _num(self._attr(el, "alpha"), 1.0)
        opacity = f' opacity="{_fmt(max(alpha, 0.0))}"' if alpha < 1 else ""
        x, y, w, h = box
        return (f'<svg x="{_fmt(x)}" y="{_fmt(y)}" width="{_fmt(w)}" height="{_fmt(h)}" '
                f'viewBox="0 0 {_fmt(vw)} {_fmt(vh)}" preserveAspectRatio="none"{opacity}>{body}</svg>')

    # -- drawables ----------------------------------------------------------
    def drawable(self, raw, box, depth=0):
        """SVG for a drawable reference or literal colour filling box."""
        if depth > _MAX_DRAWABLE_DEPTH:
            return ""
        value = self._value(raw)
        color = _parse_color(value)
        if color:
            return self._rect(box, color)
        if not value or not value.startswith("res/"):
            return ""
        if value.lower().endswith(_RASTER_EXTS):
            return self._raster(value, box)
        root = self.read_xml(value) if value.endswith(".xml") else None
        return "" if root is None else self.element(root, box, depth + 1)

    def element(self, el, box, depth=0):
        self._tick()
        x, y, w, h = box
        if el.tag == "vector":
            return self._vector(el, box)
        if el.tag == "color":
            color = _parse_color(self._value(self._attr(el, "color")))
            return self._rect(box, color) if color else ""
        if el.tag == "shape":
            for child in self._children(el):
                if child.tag == "gradient":
                    paint = self._gradient(child, box)
                    return f'<rect x="{_fmt(x)}" y="{_fmt(y)}" width="{_fmt(w)}" height="{_fmt(h)}" fill="{paint}"/>'
                if child.tag == "solid":
                    color = _parse_color(self._value(self._attr(child, "color")))
                    return self._rect(box, color) if color else ""
            return ""
        if el.tag == "inset":
            def inset(side):
                raw = self._value(self._attr(el, "inset" + side)) or self._value(self._attr(el, "inset"))
                if raw is None:
                    return 0.0
                size = w if side in ("Left", "Right") else h
                # Fractions decode as "25.0%"; dimensions as "16.0dip".
                return size * _num(raw) / 100 if raw.strip().endswith("%") else _num(raw)
            left, top, right, bottom = (inset(s) for s in ("Left", "Top", "Right", "Bottom"))
            inner = (x + left, y + top, max(w - left - right, 0.0), max(h - top - bottom, 0.0))
            return self._child_drawable(el, inner, depth)
        if el.tag == "layer-list":
            return "".join(self._child_drawable(item, box, depth)
                           for item in self._children(el) if item.tag == "item")
        if el.tag == "bitmap":
            return self.drawable(self._attr(el, "src"), box, depth + 1)
        if el.tag == "adaptive-icon":
            return "".join(self._child_drawable(layer, box, depth)
                           for tag in ("background", "foreground")
                           for layer in self._children(el) if layer.tag == tag)
        return ""

    def _child_drawable(self, el, box, depth):
        """An element's android:drawable, or its first child drawable."""
        ref = self._attr(el, "drawable")
        if ref is not None:
            return self.drawable(ref, box, depth + 1)
        children = self._children(el)
        return self.element(children[0], box, depth + 1) if children else ""

    def _rect(self, box, color):
        x, y, w, h = box
        hex_color, alpha = color
        opacity = f' fill-opacity="{_fmt(alpha)}"' if alpha < 1 else ""
        return (f'<rect x="{_fmt(x)}" y="{_fmt(y)}" width="{_fmt(w)}" height="{_fmt(h)}" '
                f'fill="{hex_color}"{opacity}/>')

    def _raster(self, name, box):
        import base64
        import io
        img = self.read_raster(name) if self.read_raster else None
        if img is None:
            return ""
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        x, y, w, h = box
        return (f'<image x="{_fmt(x)}" y="{_fmt(y)}" width="{_fmt(w)}" height="{_fmt(h)}" '
                f'preserveAspectRatio="none" href="data:image/png;base64,'
                f'{base64.b64encode(buf.getvalue()).decode("ascii")}"/>')

    def svg(self, root, size=_ICON_OUTPUT_PX):
        """The whole icon as an SVG document, or None if nothing drew."""
        if root.tag == "adaptive-icon":
            body = self.element(root, (0.0, 0.0, 108.0, 108.0))
            view, corner = _ADAPTIVE_VIEW, _ADAPTIVE_CORNER
        else:
            body = self.element(root, (0.0, 0.0, 108.0, 108.0))
            view, corner = "0 0 108 108", 0
        if not body:
            return None
        vx, vy, vw, vh = view.split()
        mask = (f'<clipPath id="mask"><rect x="{vx}" y="{vy}" width="{vw}" height="{vh}" '
                f'rx="{corner}"/></clipPath>')
        return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{view}" width="{size}" height="{size}">'
                f'<defs>{"".join(self.defs)}{mask}</defs><g clip-path="url(#mask)">{body}</g></svg>')


class _Siblings:
    """The elements after a clip-path, walked as one group's children."""

    def __init__(self, children):
        self._children = children

    def __iter__(self):
        return iter(self._children)


def _decoded_xml(archive, name):
    """A drawable's root element from binary (or plain) XML, or None."""
    try:
        info = archive.getinfo(name)
        if info.file_size > MAX_ICON_MEMBER_BYTES:
            return None
        with archive.open(info) as handle:
            raw = handle.read(MAX_ICON_MEMBER_BYTES + 1)
        if len(raw) > MAX_ICON_MEMBER_BYTES:
            return None
        if raw[:4] == b"\x03\x00\x08\x00":
            from pyaxmlparser.axmlprinter import AXMLPrinter
            root = AXMLPrinter(raw).get_xml_obj()
        else:
            from lxml import etree
            parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
            root = etree.fromstring(raw, parser)
        return root if root is not None and isinstance(root.tag, str) else None
    except Exception:
        return None


def _resource_value(resources, res_id):
    """The value of one resource id: the anydpi or nodpi variant when there
    is one, else the densest at or below xxxhdpi, else any."""
    try:
        configs = resources.get_resolved_res_configs(res_id)
    except Exception:
        return None
    best, best_rank = None, -1
    for config, value in configs or ():
        try:
            density = config.get_density()
        except Exception:
            density = 0
        rank = 2000 if density in (0xFFFE, 0xFFFF) else (density if density <= 640 else 1)
        if isinstance(value, str) and rank > best_rank:
            best, best_rank = value, rank
    return best


def _render_vector_icon(archive, apk):
    """The manifest icon rendered from its vector drawables, as an RGBA
    image, or None. Needs resvg; without it vector icons stay unrendered."""
    import io
    try:
        import resvg_py
        from PIL import Image
        resources = apk.get_android_resources()
        icon = apk.get_attribute_value("application", "icon")
        m = _REF_RE.match(icon or "")
        if resources is None or not m:
            return None
        name = _resource_value(resources, int(m.group(1), 16))
        if not name or not name.endswith(".xml"):
            return None
        root = _decoded_xml(archive, name)
        if root is None:
            return None
        cache = {}

        def read_xml(member):
            if member not in cache:
                cache[member] = _decoded_xml(archive, member)
            return cache[member]

        vector = _VectorIcon(read_xml, lambda res_id: _resource_value(resources, res_id),
                             lambda member: _open_raster(archive, member))
        svg = vector.svg(root)
        if svg is None:
            return None
        png = resvg_py.svg_to_bytes(svg_string=svg, width=_ICON_OUTPUT_PX, height=_ICON_OUTPUT_PX,
                                    skip_system_fonts=True)
        img = Image.open(io.BytesIO(bytes(png)))
        img.load()
        return img.convert("RGBA")
    except Exception:
        return None


def extract_apk_icon(path):
    """Best-effort launcher icon as PNG bytes (at most 512x512), or None.

    Tries, in order, the manifest's icon resource resolved through
    resources.arsc at <= xxxhdpi, then launcher-named rasters, then a raster
    adaptive foreground composited over its background. Resolving at
    <= xxxhdpi skips the anydpi adaptive-icon XML and lands on the legacy
    raster most APKs still ship (Flutter/React Native always do, native apps
    whenever minSdk < 26). Failing all of those, the manifest's adaptive or
    vector icon is rendered from its drawables. Never raises."""
    import io
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            sizes = {i.filename: i.file_size for i in archive.infolist()}
            real = _member_sizes(path)
            ordered = []
            apk = None
            if (real is not None
                    and real.get("AndroidManifest.xml", 0) <= MAX_MANIFEST_BYTES
                    and real.get("resources.arsc", 0) <= MAX_RESOURCES_BYTES):
                try:
                    from pyaxmlparser import APK
                    apk = APK(path)
                    for max_dpi in (640, 65536):
                        resolved = apk.get_app_icon(max_dpi=max_dpi)
                        if isinstance(resolved, str) and resolved.lower().endswith(_RASTER_EXTS):
                            ordered.append(resolved)
                            stem = resolved.rsplit("/", 1)[-1].rsplit(".", 1)[0]
                            ordered.extend(_best_by_basename(names, {stem}))
                        elif isinstance(resolved, str) and resolved.lower().endswith(".xml"):
                            stem = resolved.rsplit("/", 1)[-1].rsplit(".", 1)[0]
                            ordered.extend(_best_by_basename(names, {stem}))
                except Exception:
                    pass
            ordered.extend(_best_by_basename(names, set(_LAUNCHER_NAMES)))

            icon = None
            for name in dict.fromkeys(ordered):
                if name in sizes:
                    icon = _open_raster(archive, name)
                    if icon is not None:
                        break

            if icon is None:
                fg_names = _best_by_basename(names, {"ic_launcher_foreground"})
                fg = _open_raster(archive, fg_names[0]) if fg_names else None
                if fg is not None:
                    bg_names = _best_by_basename(names, {"ic_launcher_background"})
                    bg = _open_raster(archive, bg_names[0]) if bg_names else None
                    from PIL import Image
                    base = bg.resize(fg.size) if bg is not None else Image.new("RGBA", fg.size, (255, 255, 255, 255))
                    base.alpha_composite(fg)
                    icon = base
            if icon is None and apk is not None:
                icon = _render_vector_icon(archive, apk)
            if icon is None:
                return None
            if max(icon.size) > _ICON_OUTPUT_PX:
                icon.thumbnail((_ICON_OUTPUT_PX, _ICON_OUTPUT_PX))
            out = io.BytesIO()
            icon.save(out, format="PNG")
            return out.getvalue()
    except Exception:
        return None
