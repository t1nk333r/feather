from flask import Flask, render_template, request, jsonify, send_file, redirect, session, send_from_directory, g
import json
import os
import re
import copy
import errno
import shutil
import logging
import qrcode
import io
import base64
import requests
import tempfile
import hashlib
import hmac
import secrets
import threading
import time
import uuid
import boto3
import zipfile
import plistlib
import zlib
import struct
import fnmatch
import yaml
from PIL import Image
from functools import wraps
from botocore.exceptions import ClientError
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from werkzeug.utils import secure_filename
from werkzeug.datastructures import FileStorage
from werkzeug.exceptions import HTTPException
from werkzeug.security import safe_join

import sys
_SCRIPTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
import release_source_ingest as release_ingest
import telegram_channel_source as tg_source
from apk_inspection import inspect_apk, ApkInspectionError, extract_apk_icon
from ipa_inspection import inspect_ipa, InspectionError as IpaInspectionError
from ipa_inspection import MAX_ENTITLEMENT_KEYS as IPA_MAX_ENTITLEMENT_KEYS, MAX_PRIVACY_KEYS as IPA_MAX_PRIVACY_KEYS
import certificate_inspection

# Configure logging
logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

# An in-memory ring buffer of recent WARNING+ log records (plan 051).
# GET /api/diagnostics returns it, auth-gated and with secrets redacted.
import collections

_DIAG_BUFFER = collections.deque(maxlen=200)

def _redact_secret(text):
    """Never echo secret env VALUES into the diagnostics buffer (Hard Rule 4)."""
    s = text
    # TELEGRAM_BOT_TOKEN is part of every Bot API URL, so a failed notify()
    # logged it (requests puts the URL in its exception text).
    for name in ("ADMIN_PASSWORD", "SECRET_KEY", "GARAGE_S3_SECRET_ACCESS_KEY", "GARAGE_S3_ACCESS_KEY_ID",
                 "GITHUB_TOKEN", "GITLAB_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_API_HASH",
                 "TELEGRAM_READER_TOKEN"):
        val = os.environ.get(name)
        if val and len(val) >= 4 and val in s:
            s = s.replace(val, "***REDACTED***")
    return s

class _RingBufferLogHandler(logging.Handler):
    def emit(self, record):
        try:
            _DIAG_BUFFER.append({
                "ts": datetime.now(timezone.utc).isoformat(),
                "level": record.levelname,
                "message": _redact_secret(self.format(record)),
            })
        except Exception:
            pass  # a logging handler must never raise

_ring_handler = _RingBufferLogHandler()
_ring_handler.setLevel(logging.WARNING)
_ring_handler.setFormatter(logging.Formatter("%(message)s"))
logging.getLogger().addHandler(_ring_handler)

app = Flask(__name__)

# Configuration
def _env(name, default=None):
    """os.environ.get, except that a blank value counts as unset.

    `cp .env.example .env` ships keys like `PORT=`. Compose passes those into
    the container as empty strings, and os.environ.get returns them instead
    of the default. int('') crashed startup, and a blank
    TELEGRAM_NOTIFY_EVENTS, ICON/APK_STORAGE_BACKEND or GARAGE_S3_REGION
    silently replaced its documented default."""
    value = os.environ.get(name)
    return default if value is None or value.strip() == "" else value


DATA_DIR = _env("DATA_DIR", "/app/data")
SOURCE_FILE = os.path.join(DATA_DIR, "source.json")
UPLOAD_FOLDER = os.path.join(DATA_DIR, "uploads")
IPA_FOLDER = os.path.join(DATA_DIR, "ipas")
ICON_FOLDER = os.path.join(DATA_DIR, "icons")
BACKUP_FOLDER = os.path.join(DATA_DIR, "backups")
DEVICE_BACKUP_FOLDER = os.path.join(DATA_DIR, "device-backups")
# Plan 073: the Android / F-Droid repository. Everything lives under
# DATA_DIR/fdroid, which is also the working directory of the fdroid-index
# sidecar (compose service, profile "android"). Layout inside it:
#   repo/          APKs and the signed index the sidecar writes (served at /fdroid/repo/)
#   metadata/      one <package>.yml per app, written by feather
#   repo-config.json     repo name/description, written by feather, read by the sidecar
#   .update-requested    marker: feather touches it, the sidecar consumes it
#   last-update.json     sidecar's last result {ok, finished_at, log_tail}
#   fingerprint.txt      64-hex SHA-256 of the signing cert, written by the sidecar
#   config.yml / keystore.p12   owned by the sidecar (root); feather never reads them
FDROID_DIR = os.path.join(DATA_DIR, "fdroid")
FDROID_REPO_DIR = os.path.join(FDROID_DIR, "repo")
FDROID_METADATA_DIR = os.path.join(FDROID_DIR, "metadata")
FDROID_REPO_CONFIG = os.path.join(FDROID_DIR, "repo-config.json")
FDROID_UPDATE_MARKER = os.path.join(FDROID_DIR, ".update-requested")
FDROID_LAST_UPDATE = os.path.join(FDROID_DIR, "last-update.json")
FDROID_FINGERPRINT = os.path.join(FDROID_DIR, "fingerprint.txt")
ALLOWED_APK_EXTENSIONS = {'apk'}
# Android package names: Java identifiers separated by dots, at least two segments.
ANDROID_PACKAGE_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$')
# Catalog bundle identifiers (plan 090): reverse-DNS, at least two segments,
# only the characters Apple allows in CFBundleIdentifier. They also name the
# ipas/<id>/ and icons/<id>/ storage paths, so they must come through
# secure_filename unchanged, which this pattern guarantees.
CATALOG_BUNDLE_ID_RE = re.compile(r'^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$')
ANDROID_APK_FILENAME_RE = re.compile(r'^(.+)_(\d+)\.apk$')
SOURCE_ARTWORK_URL = "https://f002.backblazeb2.com/file/S30000PUBLIC/MEDIA-PUBLIC/feather-tinker-1024.png"
LEGACY_SOURCE_ARTWORK_URLS = {
    "iconURL": "https://f000.backblazeb2.com/file/rileytestut/ExampleSource/OctoSource.png",
    "headerURL": "https://f000.backblazeb2.com/file/rileytestut/ExampleSource/OceanHeader.png",
}
ALLOWED_EXTENSIONS = {'ipa'}
ALLOWED_ICON_EXTENSIONS = {'png', 'jpg', 'jpeg', 'webp', 'gif'}
ICON_MIME_TYPES = {
    'png': 'image/png',
    'jpg': 'image/jpeg',
    'jpeg': 'image/jpeg',
    'webp': 'image/webp',
    'gif': 'image/gif',
}

# Environment-driven configuration
SECRET_KEY = _env("SECRET_KEY")
ADMIN_PASSWORD = _env("ADMIN_PASSWORD")
if not ADMIN_PASSWORD:
    raise RuntimeError(
        "ADMIN_PASSWORD is not set. Refusing to start with unauthenticated "
        "admin routes. Set it in .env (compose.yml loads it via env_file)."
    )
PUBLIC_BASE_URL = _env("PUBLIC_BASE_URL")
PORT = int(_env("PORT", "5000"))
MAX_CONTENT_LENGTH = int(_env("MAX_CONTENT_LENGTH", 2 * 1024 * 1024 * 1024))

# Optional Telegram notification on catalog changes (plan 014). It is off
# unless both TELEGRAM_BOT_TOKEN and TELEGRAM_NOTIFY_CHAT_ID are set; see
# notify() below. TELEGRAM_BOT_TOKEN and BOT_API_BASE_URL are shared with
# plan 013's bot ingest script, so .env.example does not declare them again
# for this plan.
TELEGRAM_BOT_TOKEN = _env("TELEGRAM_BOT_TOKEN")
TELEGRAM_NOTIFY_CHAT_ID = _env("TELEGRAM_NOTIFY_CHAT_ID")
TELEGRAM_API_BASE = _env("BOT_API_BASE_URL", "https://api.telegram.org")
TELEGRAM_NOTIFY_EVENTS = set(
    event.strip()
    for event in _env("TELEGRAM_NOTIFY_EVENTS", "add_app,add_version,delete_app,android_add_apk").split(",")
    if event.strip()
)

# IPA storage backend (Plan 011). It defaults to "local", the behaviour from
# before Garage, so nothing changes until an operator sets it. See
# GarageIpaStorage below for the "refuse to start" validation.
STORAGE_BACKEND = _env("STORAGE_BACKEND", "local")
# Icons can use a different backend than IPAs (e.g. IPAs on Garage, icons on
# local disk at /app/data/icons). It defaults to STORAGE_BACKEND, so existing
# single-backend deployments are unaffected.
ICON_STORAGE_BACKEND = _env("ICON_STORAGE_BACKEND", STORAGE_BACKEND)
# APKs always keep a local copy in data/fdroid/repo, because fdroidserver
# must read them to build and sign the index. With "garage" each APK is also
# uploaded, byte-identical, and downloads redirect to the bucket.
APK_STORAGE_BACKEND = _env("APK_STORAGE_BACKEND", STORAGE_BACKEND)
# Wall-clock cap for any URL download. requests' timeout bounds each socket
# read, not the whole transfer. A server sending a byte every 299 s held a
# worker thread indefinitely, and on the admin add paths the catalogue lock
# with it.
DOWNLOAD_DEADLINE_SECONDS = int(_env("DOWNLOAD_DEADLINE_SECONDS", "1800"))
# Debuggable APKs are published with a warning by default (fdroidserver itself
# only warns); set this to refuse them.
APK_REJECT_DEBUGGABLE = _env("APK_REJECT_DEBUGGABLE", "false").strip().lower() in ("1", "true", "yes", "on")
# Device backups (plan 088). An app on the operator's own phone keeps copies
# of its settings here, one folder per app and device. Off by default. When
# on, only a session or a backup-kind token reaches them.
DEVICE_BACKUPS = _env("DEVICE_BACKUPS", "false").strip().lower() in ("1", "true", "yes", "on")
DEVICE_BACKUP_MAX_BYTES = int(_env("DEVICE_BACKUP_MAX_BYTES", 256 * 1024 * 1024))
DEVICE_BACKUP_KEEP = max(1, int(_env("DEVICE_BACKUP_KEEP", "30")))
DEVICE_BACKUP_MAX_DEVICES = max(1, int(_env("DEVICE_BACKUP_MAX_DEVICES", "20")))
# Telegram channels as an auto-import source (plan 092). Off by default. The
# operator's Telegram session lives only in the telegram-reader sidecar; the
# app reaches it over the compose network with a shared token.
TELEGRAM_CHANNEL_IMPORT = _env("TELEGRAM_CHANNEL_IMPORT", "false").strip().lower() in ("1", "true", "yes", "on")
TELEGRAM_READER_URL = _env("TELEGRAM_READER_URL", "http://telegram-reader:8090").rstrip("/")
TELEGRAM_READER_TOKEN = _env("TELEGRAM_READER_TOKEN", "")
GARAGE_S3_ENDPOINT = _env("GARAGE_S3_ENDPOINT")
GARAGE_S3_REGION = _env("GARAGE_S3_REGION", "garage")
GARAGE_S3_ACCESS_KEY_ID = _env("GARAGE_S3_ACCESS_KEY_ID")
GARAGE_S3_SECRET_ACCESS_KEY = _env("GARAGE_S3_SECRET_ACCESS_KEY")
GARAGE_BUCKET = _env("GARAGE_BUCKET")
GARAGE_PUBLIC_BASE_URL = _env("GARAGE_PUBLIC_BASE_URL")
GARAGE_KEY_PREFIX = _env("GARAGE_KEY_PREFIX", "ipas")

app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# SESSION_COOKIE_SECURE defaults off because the app itself speaks plain HTTP
# and browsers never store a Secure cookie over HTTP. Behind a TLS proxy, turn
# it on so the admin cookie never travels in clear text.
app.config["SESSION_COOKIE_SECURE"] = _env("SESSION_COOKIE_SECURE", "false").strip().lower() in ("1", "true", "yes", "on")
if SECRET_KEY:
    app.secret_key = SECRET_KEY
else:
    app.secret_key = os.urandom(32)
    logging.warning("SECRET_KEY not set — using a random key; sessions will not survive restart")

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def allowed_icon_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_ICON_EXTENSIONS

def get_file_size(filepath):
    """Get file size in bytes.

    Returns None (not 0) if the size cannot be determined, so "unknown"
    stays distinct from an empty file. Callers that write this into a
    version's "size" field must normalize None themselves. A `null` size
    must never reach source.json.
    """
    try:
        return os.path.getsize(filepath)
    except OSError as e:
        logging.warning(f"Could not determine size of {filepath}: {e}")
        return None

def resolve_base_url():
    """The externally-reachable base URL for links written into source.json.

    Prefers PUBLIC_BASE_URL. Without it, falls back to the request's Host
    header, which the client controls, so an admin browsing by LAN IP would
    write that IP into the catalog for good.
    """
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL.rstrip('/')
    logging.warning(
        "PUBLIC_BASE_URL is not set — falling back to the request Host header. "
        "URLs written to source.json will reflect however this request reached the server."
    )
    return request.url_root.rstrip('/')


def normalize_source(source_data):
    """Fill in AltStore-required fields that may be absent from the stored
    catalog, never overwriting a value that is already present. Also fill in
    a missing app iconURL and drop an app's duplicate versions, keeping the
    first.

    The AltStore source spec requires 'nsfw' at the top level,
    'appPermissions' per app, and 'buildVersion' per version (plan 024).
    Older or hand-edited catalogs can lack these, and a strict client
    decoder then rejects the whole document. This runs at serve time only
    and never writes to disk, so it fixes every existing entry on the next
    request without a migration.

    Works on a deep copy and never mutates the argument. Malformed input
    (missing 'apps', a non-dict app or version) is left untouched rather
    than raising, because this is on the /source.json request path that
    every subscribed device polls, and that path must never 500.
    """
    if not isinstance(source_data, dict):
        return source_data

    data = copy.deepcopy(source_data)

    data.setdefault("nsfw", False)

    apps = data.get('apps')
    if isinstance(apps, list):
        for app_entry in apps:
            if not isinstance(app_entry, dict):
                continue
            if 'appPermissions' not in app_entry:
                app_entry['appPermissions'] = {"entitlements": [], "privacy": {}}

            icon = app_entry.get('iconURL')
            if not (isinstance(icon, str) and icon.strip()):
                top_icon = data.get('iconURL')
                app_entry['iconURL'] = top_icon if (isinstance(top_icon, str) and top_icon.strip()) else SOURCE_ARTWORK_URL

            versions = app_entry.get('versions')
            if isinstance(versions, list):
                seen = set()
                deduped = []
                for version_entry in versions:
                    if not isinstance(version_entry, dict):
                        deduped.append(version_entry)  # leave malformed entries untouched
                        continue
                    v = version_entry.get('version')
                    if v in seen:
                        continue
                    seen.add(v)
                    if 'buildVersion' not in version_entry:
                        version_entry['buildVersion'] = str(version_entry.get('version', ''))
                    deduped.append(version_entry)
                app_entry['versions'] = deduped

    return data


# Every signed app carries these; AltStore and SideStore do not ask a source
# to list them.
_IMPLICIT_ENTITLEMENTS = frozenset({"application-identifier", "com.apple.developer.team-identifier"})


def _declare_permissions(app_entry, inspection):
    """Add the entitlement and privacy keys an IPA carries to its app's
    `appPermissions`, and return the keys added.

    AltStore and SideStore refuse to install an app from a source unless the
    source lists every entitlement and privacy key of the app and its
    extensions (VerifyAppOperation, `undeclaredPermissions`). An empty list
    blocks any app signed with, say, an App Group. The list is per app, not
    per version, so this only ever adds keys. An extra key only lengthens
    the permission list AltStore shows before installing; a missing one
    blocks the install. Existing entries and their text stay as they are.
    The inspector caps what one IPA contributes, and the same caps bound
    the app's whole list, so publishing many versions cannot grow the
    public source.json without limit."""
    if inspection is None or not isinstance(app_entry, dict):
        return []
    permissions = app_entry.get('appPermissions')
    permissions = dict(permissions) if isinstance(permissions, dict) else {}
    entitlements = permissions.get('entitlements')
    entitlements = list(entitlements) if isinstance(entitlements, list) else []
    privacy = permissions.get('privacy')
    privacy = dict(privacy) if isinstance(privacy, dict) else {}

    # Older AltStore sources wrote {"name": ...} objects; count them as declared.
    names = (e if isinstance(e, str) else e.get('name') for e in entitlements if isinstance(e, (str, dict)))
    declared = {name for name in names if isinstance(name, str)}
    new_entitlements = sorted(set(inspection.entitlements) - _IMPLICIT_ENTITLEMENTS - declared)
    new_entitlements = new_entitlements[:max(0, IPA_MAX_ENTITLEMENT_KEYS - len(entitlements))]
    new_privacy = sorted(set(inspection.privacy) - set(privacy))
    new_privacy = new_privacy[:max(0, IPA_MAX_PRIVACY_KEYS - len(privacy))]
    if not new_entitlements and not new_privacy:
        return []
    permissions['entitlements'] = entitlements + new_entitlements
    permissions['privacy'] = {**privacy, **{key: inspection.privacy[key] for key in new_privacy}}
    app_entry['appPermissions'] = permissions
    return new_entitlements + new_privacy


def notify(event, text):
    """Fire-and-forget Telegram message. Never raises, never blocks the caller.

    Plan 014. Call this from the route layer only, after SourceManager has
    returned, never from inside it. SourceManager holds self._lock across
    its whole read-modify-write, so every publish would wait on Telegram's
    latency.

    Returns at once, with no network call, if notifications are disabled
    (TELEGRAM_BOT_TOKEN / TELEGRAM_NOTIFY_CHAT_ID unset) or if `event` is
    not in the configured TELEGRAM_NOTIFY_EVENTS set. Otherwise it sends the
    request on a daemon thread, so the caller never waits on Telegram. Any
    failure is logged at warning and swallowed, so no notification problem
    reaches the HTTP response.
    """
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_NOTIFY_CHAT_ID):
        return
    if event not in TELEGRAM_NOTIFY_EVENTS:
        return

    def _send():
        try:
            requests.post(
                f"{TELEGRAM_API_BASE}/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                json={
                    "chat_id": TELEGRAM_NOTIFY_CHAT_ID,
                    "text": text,
                    "disable_web_page_preview": True,
                },
                timeout=10,
            )
        except Exception as e:
            logging.warning(f"Telegram notification failed: {str(e)}")

    threading.Thread(target=_send, daemon=True).start()


if TELEGRAM_BOT_TOKEN and TELEGRAM_NOTIFY_CHAT_ID:
    logging.info("Telegram notifications enabled for events: %s", TELEGRAM_NOTIFY_EVENTS)
else:
    logging.info("Telegram notifications disabled (TELEGRAM_BOT_TOKEN / TELEGRAM_NOTIFY_CHAT_ID not set)")


def _require_garage_config():
    """Refuse to start with STORAGE_BACKEND=garage and any required Garage
    variable unset. Logs which *names* are missing, never their values, and
    raises. A half-configured object store that silently fell back to
    local disk would leave the catalog pointing at files nobody wrote.
    """
    required = {
        "GARAGE_S3_ENDPOINT": GARAGE_S3_ENDPOINT,
        "GARAGE_S3_ACCESS_KEY_ID": GARAGE_S3_ACCESS_KEY_ID,
        "GARAGE_S3_SECRET_ACCESS_KEY": GARAGE_S3_SECRET_ACCESS_KEY,
        "GARAGE_BUCKET": GARAGE_BUCKET,
        "GARAGE_PUBLIC_BASE_URL": GARAGE_PUBLIC_BASE_URL,
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        message = (
            "STORAGE_BACKEND=garage requires the following environment "
            f"variable(s), which are not set: {', '.join(missing)}"
        )
        logging.error(message)
        raise RuntimeError(message)


def _classify_storage_error(e):
    """Classify a ClientError raised during a storage self-test probe
    (plan 050). A 403, by HTTP status or by an AccessDenied/Forbidden
    error code, is reported as "forbidden", so a permission problem never
    looks like a plain "error". Returns (status, detail), where
    detail is the S3 error code.
    """
    status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    code = e.response.get("Error", {}).get("Code", "unknown")
    if status == 403 or code in ("403", "AccessDenied", "Forbidden"):
        return "forbidden", code
    return "error", code


def _move_file(src, dest):
    """os.replace that also works across mounts.

    compose.yml mounts ./data/ipas, ./data/icons and ./data/fdroid as their
    own bind mounts beside ./data, and rename(2) never crosses a mount, so a
    temp file in data/uploads cannot be renamed into them (EXDEV). Every
    IPA/icon download-from-URL failed on the default deployment. On EXDEV,
    copy, fsync, then replace atomically inside the destination directory."""
    try:
        os.replace(src, dest)
        return
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
    fd, staged = tempfile.mkstemp(dir=os.path.dirname(dest) or ".", prefix=f".{os.path.basename(dest)}.", suffix=".part")
    os.close(fd)
    try:
        shutil.copyfile(src, staged)
        with open(staged, "rb") as copied:
            os.fsync(copied.fileno())
        os.replace(staged, dest)
        staged = None
    finally:
        if staged and os.path.exists(staged):
            try:
                os.remove(staged)
            except OSError:
                pass
    os.remove(src)


class LocalIpaStorage:
    """IPA storage on local disk, the behaviour from before Garage.

    Keeps Plan 007's guarantees: the bundle directory is created only on
    write, a partial file is removed if the write raises, and the size
    returned is None (not 0) when it cannot be determined. public_url()
    always returns None, which tells serve_ipa to fall back to send_file
    instead of redirecting.
    """

    def _path(self, bundle_id, version):
        bundle_folder = os.path.join(IPA_FOLDER, secure_filename(bundle_id))
        filename = f"{secure_filename(version)}.ipa"
        return os.path.join(bundle_folder, filename)

    def put(self, src, bundle_id, version):
        """Write src to the final local path. src is a path, or a
        file-like object with .save() (a Werkzeug FileStorage).

        A plain path must already be completely written (callers stage it
        as a "local temp file" before calling put()), so it moves into
        place with os.replace(). That is atomic on one filesystem: the
        destination either keeps its old content or gets the complete new
        content, never a partial write. A FileStorage is saved directly,
        because in the common "add a new version" case there is nothing at
        the destination yet to protect from a partial write.

        Returns the resulting size, or None on failure.
        """
        filepath = self._path(bundle_id, version)
        try:
            os.makedirs(os.path.dirname(filepath), exist_ok=True)
            if hasattr(src, "save"):
                src.save(filepath)
            else:
                _move_file(src, filepath)
            file_size = get_file_size(filepath)
            logging.info(f"Saved IPA file: {filepath} ({file_size} bytes)")
            return file_size
        except Exception as e:
            logging.error(f"Error saving IPA file: {str(e)}")
            if hasattr(src, "save") and os.path.exists(filepath):
                try:
                    os.remove(filepath)
                except OSError:
                    pass
            return None

    def delete(self, bundle_id, version):
        filepath = self._path(bundle_id, version)
        try:
            if os.path.exists(filepath):
                os.remove(filepath)
                logging.info(f"Deleted IPA file: {filepath}")
                # Try to remove bundle folder if empty
                bundle_folder = os.path.dirname(filepath)
                try:
                    if not os.listdir(bundle_folder):
                        os.rmdir(bundle_folder)
                except OSError as e:
                    logging.warning(f"Could not remove empty bundle folder {bundle_folder}: {e}")
                return True
            return False
        except Exception as e:
            logging.error(f"Error deleting IPA file: {str(e)}")
            return False

    def exists(self, bundle_id, version):
        return os.path.exists(self._path(bundle_id, version))

    def selftest(self):
        """Write, read, then delete a probe file under IPA_FOLDER to
        confirm the mount is writable and readable (plan 050). Each
        capability is "ok" unless an OSError occurs, which marks that
        capability "error" with the errno in detail. The probe file is
        always deleted, even if the read fails. Never raises.
        """
        result = {"backend": "local", "write": "error", "read": "error", "delete": "error", "detail": None}

        def note(detail):
            if detail and result["detail"] is None:
                result["detail"] = detail

        probe_dir = os.path.join(IPA_FOLDER, "__selftest__")
        probe_path = os.path.join(probe_dir, "probe.tmp")
        wrote = False
        try:
            os.makedirs(probe_dir, exist_ok=True)
            with open(probe_path, "wb") as f:
                f.write(b"feather-selftest")
            result["write"] = "ok"
            wrote = True
        except OSError as e:
            note(f"errno {e.errno}: {e.strerror}")

        if wrote:
            try:
                with open(probe_path, "rb") as f:
                    f.read()
                result["read"] = "ok"
            except OSError as e:
                note(f"errno {e.errno}: {e.strerror}")

        try:
            if os.path.exists(probe_path):
                os.remove(probe_path)
            if os.path.isdir(probe_dir) and not os.listdir(probe_dir):
                os.rmdir(probe_dir)
            result["delete"] = "ok"
        except OSError as e:
            result["delete"] = "error"
            note(f"errno {e.errno}: {e.strerror}")

        return result

    def public_url(self, bundle_id, version):
        return None


class GarageIpaStorage:
    """IPA storage on the self-hosted Garage S3-compatible object store.

    public_url() returns the object's Garage web-endpoint URL, which lets
    serve_ipa redirect (302) instead of proxying bytes through Flask.
    plans/011-garage-s3-ipa-storage.md has the design.
    """

    def __init__(self):
        _require_garage_config()
        self._client = boto3.client(
            "s3",
            endpoint_url=GARAGE_S3_ENDPOINT,
            region_name=GARAGE_S3_REGION,
            aws_access_key_id=GARAGE_S3_ACCESS_KEY_ID,
            aws_secret_access_key=GARAGE_S3_SECRET_ACCESS_KEY,
        )

    def _key(self, bundle_id, version):
        return f"{GARAGE_KEY_PREFIX}/{secure_filename(bundle_id)}/{secure_filename(version)}.ipa"

    @staticmethod
    def _remaining_size(src):
        """Return remaining bytes without consuming a file-like source.

        A copy of GarageIconStorage._remaining_size (plan 065). The helper
        is small and has no dependencies, so each class keeps its own
        identical copy, and this class's behaviour never depends on
        GarageIconStorage's internals.
        """
        if isinstance(src, (str, bytes, os.PathLike)):
            return os.path.getsize(src)
        stream = getattr(src, "stream", src)
        try:
            position = stream.tell()
            stream.seek(0, os.SEEK_END)
            end = stream.tell()
            stream.seek(position, os.SEEK_SET)
            return end - position
        except (AttributeError, OSError, ValueError):
            content_length = getattr(src, "content_length", None)
            return content_length if content_length and content_length >= 0 else None

    def put(self, src, bundle_id, version):
        """Upload src to the object's final key. src is a path, or a
        file-like object with .save() (a Werkzeug FileStorage).

        Uses upload_file/upload_fileobj, not put_object, so large objects
        upload in multipart parts instead of being buffered whole. Returns
        the uploaded size (from a post-upload head_object), or None on
        failure. Never logs the secret key or response headers.
        """
        key = self._key(bundle_id, version)
        extra_args = {"ContentType": "application/octet-stream"}
        try:
            expected_size = self._remaining_size(src)
        except OSError:
            expected_size = None
        try:
            if hasattr(src, "save"):
                self._client.upload_fileobj(src, GARAGE_BUCKET, key, ExtraArgs=extra_args)
            else:
                self._client.upload_file(src, GARAGE_BUCKET, key, ExtraArgs=extra_args)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "unknown")
            logging.error(f"Error uploading IPA to Garage ({key}): {code}")
            return None
        except Exception as e:
            logging.error(f"Error uploading IPA to Garage ({key}): {str(e)}")
            return None

        try:
            head = self._client.head_object(Bucket=GARAGE_BUCKET, Key=key)
            return head.get("ContentLength")
        except ClientError as e:
            status, code = _classify_storage_error(e)
            if status == "forbidden" and expected_size is not None:
                logging.warning(
                    f"Uploaded IPA but cannot verify it ({key}): {code} -- "
                    f"treating upload as successful (size {expected_size} from source; "
                    f"grant the key read to re-enable verification)"
                )
                return expected_size
            logging.error(f"Uploaded IPA but could not verify it ({key}): {code}")
            return None

    def delete(self, bundle_id, version):
        key = self._key(bundle_id, version)
        existed = self.exists(bundle_id, version)
        try:
            self._client.delete_object(Bucket=GARAGE_BUCKET, Key=key)
            if existed:
                logging.info(f"Deleted IPA object: {key}")
            return existed
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "unknown")
            logging.error(f"Error deleting IPA object ({key}): {code}")
            return False

    def exists(self, bundle_id, version):
        key = self._key(bundle_id, version)
        try:
            self._client.head_object(Bucket=GARAGE_BUCKET, Key=key)
            return True
        except ClientError as e:
            status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            code = e.response.get("Error", {}).get("Code", "unknown")
            if status == 404 or code in ("404", "NoSuchKey"):
                return False
            logging.error(f"Error checking IPA existence ({key}): {code}")
            return False

    def selftest(self):
        """Write, read, then delete a dedicated probe object, never a
        real IPA key, and report each capability (plan 050). A 403 is
        reported as "forbidden", distinct from a plain "error" or "ok",
        so a permission problem never looks like a missing object. The
        probe is always deleted, even if the read fails. Never raises.
        """
        probe_key = self._key("__selftest__", "probe")
        result = {"backend": "garage", "write": "error", "read": "error", "delete": "error", "detail": None}

        def note(detail):
            if detail and result["detail"] is None:
                result["detail"] = detail

        wrote = False
        try:
            self._client.put_object(Bucket=GARAGE_BUCKET, Key=probe_key, Body=b"feather-selftest")
            result["write"] = "ok"
            wrote = True
        except ClientError as e:
            status, detail = _classify_storage_error(e)
            result["write"] = status
            note(detail)
        except Exception as e:
            result["write"] = "error"
            note(str(e))

        try:
            if wrote:
                self._client.head_object(Bucket=GARAGE_BUCKET, Key=probe_key)
                result["read"] = "ok"
        except ClientError as e:
            status, detail = _classify_storage_error(e)
            result["read"] = status
            note(detail)
        except Exception as e:
            result["read"] = "error"
            note(str(e))
        finally:
            try:
                self._client.delete_object(Bucket=GARAGE_BUCKET, Key=probe_key)
                result["delete"] = "ok"
            except ClientError as e:
                status, detail = _classify_storage_error(e)
                result["delete"] = status
                note(detail)
            except Exception as e:
                result["delete"] = "error"
                note(str(e))

        return result

    def public_url(self, bundle_id, version):
        key = self._key(bundle_id, version)
        return f"{GARAGE_PUBLIC_BASE_URL.rstrip('/')}/{key}"


class GarageApkMirror:
    """Garage copy of the F-Droid repo's APKs, keyed apks/<file>.apk.

    The local file in FDROID_REPO_DIR stays the source of truth (the
    sidecar signs from it); this only moves download bandwidth to the
    bucket. Every method is best effort and never raises. A missing or
    failed object only means the download is served from local disk.
    """

    CONTENT_TYPE = "application/vnd.android.package-archive"

    def __init__(self):
        _require_garage_config()
        self._client = boto3.client(
            "s3",
            endpoint_url=GARAGE_S3_ENDPOINT,
            region_name=GARAGE_S3_REGION,
            aws_access_key_id=GARAGE_S3_ACCESS_KEY_ID,
            aws_secret_access_key=GARAGE_S3_SECRET_ACCESS_KEY,
        )

    @staticmethod
    def key(filename):
        return f"apks/{secure_filename(filename)}"

    def put(self, path):
        """Upload a local APK; True only if the object's size matches."""
        key = self.key(os.path.basename(path))
        try:
            self._client.upload_file(path, GARAGE_BUCKET, key, ExtraArgs={"ContentType": self.CONTENT_TYPE})
            head = self._client.head_object(Bucket=GARAGE_BUCKET, Key=key)
            if head.get("ContentLength") != os.path.getsize(path):
                logging.error("Garage APK %s has the wrong size after upload", key)
                return False
            return True
        except ClientError as e:
            logging.error("Error uploading APK to Garage (%s): %s", key, e.response.get("Error", {}).get("Code", "unknown"))
        except Exception as e:
            logging.error("Error uploading APK to Garage (%s): %s", key, e)
        return False

    def exists(self, filename):
        try:
            self._client.head_object(Bucket=GARAGE_BUCKET, Key=self.key(filename))
            return True
        except Exception:
            return False

    def delete(self, filename):
        try:
            self._client.delete_object(Bucket=GARAGE_BUCKET, Key=self.key(filename))
            return True
        except Exception as e:
            logging.error("Error deleting APK object %s: %s", self.key(filename), e)
            return False

    def public_url(self, filename):
        return f"{GARAGE_PUBLIC_BASE_URL.rstrip('/')}/{self.key(filename)}"


def garage_icon_key(bundle_id, ext):
    """Return the stable Garage key for an app-owned icon."""
    return f"icons/{secure_filename(bundle_id)}/icon.{secure_filename(ext)}"


class LocalIconStorage:
    """Atomic app-icon storage on the local filesystem."""

    def _path(self, bundle_id, ext):
        return os.path.join(ICON_FOLDER, secure_filename(bundle_id), f"icon.{secure_filename(ext)}")

    def put(self, src, bundle_id, ext):
        destination = self._path(bundle_id, ext)
        temporary = None
        try:
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            fd, temporary = tempfile.mkstemp(dir=os.path.dirname(destination), prefix=".icon-")
            os.close(fd)
            if hasattr(src, "save"):
                src.save(temporary)
            else:
                _move_file(src, temporary)
            os.replace(temporary, destination)
            temporary = None
            return True
        except Exception as e:
            logging.error(f"Error saving icon file: {str(e)}")
            if temporary and os.path.exists(temporary):
                try:
                    os.remove(temporary)
                except OSError:
                    pass
            return False

    def delete(self, bundle_id):
        deleted = False
        for ext in ALLOWED_ICON_EXTENSIONS:
            path = self._path(bundle_id, ext)
            try:
                if os.path.exists(path):
                    os.remove(path)
                    deleted = True
            except OSError as e:
                logging.warning(f"Could not delete icon file {path}: {e}")
        bundle_folder = os.path.dirname(self._path(bundle_id, "png"))
        try:
            if os.path.isdir(bundle_folder) and not os.listdir(bundle_folder):
                os.rmdir(bundle_folder)
        except OSError as e:
            logging.warning(f"Could not remove empty icon folder {bundle_folder}: {e}")
        return deleted

    def cleanup_variants(self, bundle_id, keep_ext):
        for ext in ALLOWED_ICON_EXTENSIONS - {secure_filename(keep_ext)}:
            path = self._path(bundle_id, ext)
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError as e:
                logging.warning(f"Could not clean stale icon {path}: {e}")

    def exists(self, bundle_id, ext):
        return os.path.exists(self._path(bundle_id, ext))

    def read(self, bundle_id, ext):
        """The stored icon's bytes, or None if it is missing or too large."""
        try:
            with open(self._path(bundle_id, ext), "rb") as f:
                data = f.read(_MAX_ICON_MEMBER_BYTES + 1)
        except OSError:
            return None
        return data if len(data) <= _MAX_ICON_MEMBER_BYTES else None

    def selftest(self):
        """Write, read, then delete a probe file under ICON_FOLDER to
        confirm the mount is writable and readable (plan 050). Each
        capability is "ok" unless an OSError occurs, which marks that
        capability "error" with the errno in detail. The probe file is
        always deleted, even if the read fails. Never raises.
        """
        result = {"backend": "local", "write": "error", "read": "error", "delete": "error", "detail": None}

        def note(detail):
            if detail and result["detail"] is None:
                result["detail"] = detail

        probe_dir = os.path.join(ICON_FOLDER, "__selftest__")
        probe_path = os.path.join(probe_dir, "probe.tmp")
        wrote = False
        try:
            os.makedirs(probe_dir, exist_ok=True)
            with open(probe_path, "wb") as f:
                f.write(b"feather-selftest")
            result["write"] = "ok"
            wrote = True
        except OSError as e:
            note(f"errno {e.errno}: {e.strerror}")

        if wrote:
            try:
                with open(probe_path, "rb") as f:
                    f.read()
                result["read"] = "ok"
            except OSError as e:
                note(f"errno {e.errno}: {e.strerror}")

        try:
            if os.path.exists(probe_path):
                os.remove(probe_path)
            if os.path.isdir(probe_dir) and not os.listdir(probe_dir):
                os.rmdir(probe_dir)
            result["delete"] = "ok"
        except OSError as e:
            result["delete"] = "error"
            note(f"errno {e.errno}: {e.strerror}")

        return result

    def public_url(self, bundle_id, ext):
        return None


class GarageIconStorage:
    """App-icon storage in Garage, using the literal ``icons/`` prefix."""

    def __init__(self):
        _require_garage_config()
        self._client = boto3.client(
            "s3",
            endpoint_url=GARAGE_S3_ENDPOINT,
            region_name=GARAGE_S3_REGION,
            aws_access_key_id=GARAGE_S3_ACCESS_KEY_ID,
            aws_secret_access_key=GARAGE_S3_SECRET_ACCESS_KEY,
        )

    def _key(self, bundle_id, ext):
        return garage_icon_key(bundle_id, ext)

    @staticmethod
    def _remaining_size(src):
        """Return remaining bytes without consuming a file-like source."""
        if isinstance(src, (str, bytes, os.PathLike)):
            return os.path.getsize(src)
        stream = getattr(src, "stream", src)
        try:
            position = stream.tell()
            stream.seek(0, os.SEEK_END)
            end = stream.tell()
            stream.seek(position, os.SEEK_SET)
            return end - position
        except (AttributeError, OSError, ValueError):
            content_length = getattr(src, "content_length", None)
            return content_length if content_length and content_length >= 0 else None

    def put(self, src, bundle_id, ext):
        key = self._key(bundle_id, ext)
        extra_args = {"ContentType": ICON_MIME_TYPES[secure_filename(ext)]}
        try:
            expected_size = self._remaining_size(src)
        except OSError as e:
            logging.error(f"Could not determine icon size ({key}): {e}")
            return False
        if expected_size is None:
            logging.error(f"Could not determine icon size ({key})")
            return False
        try:
            if hasattr(src, "save") or hasattr(src, "read"):
                self._client.upload_fileobj(src, GARAGE_BUCKET, key, ExtraArgs=extra_args)
            else:
                self._client.upload_file(src, GARAGE_BUCKET, key, ExtraArgs=extra_args)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "unknown")
            logging.error(f"Error uploading icon to Garage ({key}): {code}")
            return False
        except Exception as e:
            logging.error(f"Error uploading icon to Garage ({key}): {str(e)}")
            return False
        try:
            head = self._client.head_object(Bucket=GARAGE_BUCKET, Key=key)
            actual_size = head.get("ContentLength")
            if actual_size != expected_size:
                logging.error(
                    f"Garage icon size mismatch ({key}): expected {expected_size}, got {actual_size}"
                )
                return False
            return True
        except ClientError as e:
            status, code = _classify_storage_error(e)
            if status == "forbidden":
                # The upload above succeeded; the key only lacks read/head
                # permission to verify the size. Failing the write on a
                # permission-denied verify would break a write-only key.
                logging.warning(
                    f"Uploaded icon but cannot verify it ({key}): {code} -- "
                    f"treating upload as successful (grant the key read to re-enable verification)"
                )
                return True
            logging.error(f"Uploaded icon but could not verify it ({key}): {code}")
            return False

    def delete(self, bundle_id):
        deleted = False
        for ext in ALLOWED_ICON_EXTENSIONS:
            key = self._key(bundle_id, ext)
            existed = self.exists(bundle_id, ext)
            try:
                self._client.delete_object(Bucket=GARAGE_BUCKET, Key=key)
                deleted = deleted or existed
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code", "unknown")
                logging.error(f"Error deleting icon object ({key}): {code}")
        return deleted

    def cleanup_variants(self, bundle_id, keep_ext):
        for ext in ALLOWED_ICON_EXTENSIONS - {secure_filename(keep_ext)}:
            key = self._key(bundle_id, ext)
            try:
                if self.exists(bundle_id, ext):
                    self._client.delete_object(Bucket=GARAGE_BUCKET, Key=key)
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code", "unknown")
                logging.warning(f"Could not clean stale icon object ({key}): {code}")

    def exists(self, bundle_id, ext):
        key = self._key(bundle_id, ext)
        try:
            self._client.head_object(Bucket=GARAGE_BUCKET, Key=key)
            return True
        except ClientError as e:
            status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            code = e.response.get("Error", {}).get("Code", "unknown")
            if status == 404 or code in ("404", "NoSuchKey"):
                return False
            logging.error(f"Error checking icon existence ({key}): {code}")
            return False

    def read(self, bundle_id, ext):
        """The stored icon's bytes, or None if it is missing or too large."""
        key = self._key(bundle_id, ext)
        try:
            body = self._client.get_object(Bucket=GARAGE_BUCKET, Key=key)["Body"]
            data = body.read(_MAX_ICON_MEMBER_BYTES + 1)
        except Exception as e:
            logging.warning(f"Could not read icon {key}: {e}")
            return None
        return data if len(data) <= _MAX_ICON_MEMBER_BYTES else None

    def selftest(self):
        """Write, read, then delete a dedicated probe object, never a
        real icon key, and report each capability (plan 050). A 403 is
        reported as "forbidden", distinct from a plain "error" or "ok",
        so a permission problem never looks like a missing icon. The
        probe is always deleted, even if the read fails. Never raises.
        """
        probe_key = self._key("__selftest__", "probe")
        result = {"backend": "garage", "write": "error", "read": "error", "delete": "error", "detail": None}

        def note(detail):
            if detail and result["detail"] is None:
                result["detail"] = detail

        wrote = False
        try:
            self._client.put_object(Bucket=GARAGE_BUCKET, Key=probe_key, Body=b"feather-selftest")
            result["write"] = "ok"
            wrote = True
        except ClientError as e:
            status, detail = _classify_storage_error(e)
            result["write"] = status
            note(detail)
        except Exception as e:
            result["write"] = "error"
            note(str(e))

        try:
            if wrote:
                self._client.head_object(Bucket=GARAGE_BUCKET, Key=probe_key)
                result["read"] = "ok"
        except ClientError as e:
            status, detail = _classify_storage_error(e)
            result["read"] = status
            note(detail)
        except Exception as e:
            result["read"] = "error"
            note(str(e))
        finally:
            try:
                self._client.delete_object(Bucket=GARAGE_BUCKET, Key=probe_key)
                result["delete"] = "ok"
            except ClientError as e:
                status, detail = _classify_storage_error(e)
                result["delete"] = status
                note(detail)
            except Exception as e:
                result["delete"] = "error"
                note(str(e))

        return result

    def public_url(self, bundle_id, ext):
        return f"{GARAGE_PUBLIC_BASE_URL.rstrip('/')}/{self._key(bundle_id, ext)}"


_NEWS_KEYS = {
    'title', 'identifier', 'caption', 'date', 'tintColor', 'imageURL', 'notify',
    'url', 'appID',
}


def _editorial_text(value, field, limit, required=False):
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{field} is required")
    if len(value) > limit or any(ord(ch) < 32 and ch not in ('\n', '\t') for ch in value):
        raise ValueError(f"{field} is invalid or too long")
    return value or None


def _normalize_featured_apps(payload, source_data):
    if not isinstance(payload, dict) or not isinstance(payload.get('bundleIdentifiers'), list):
        raise ValueError("bundleIdentifiers must be an array")
    values = payload['bundleIdentifiers']
    if len(values) > 5 or any(not isinstance(value, str) or not value for value in values):
        raise ValueError("Choose zero to five bundle identifiers")
    if len(set(values)) != len(values):
        raise ValueError("Featured apps cannot contain duplicates")
    known = {app.get('bundleIdentifier') for app in source_data.get('apps', []) if isinstance(app, dict)}
    if any(value not in known for value in values):
        raise ValueError("Featured apps must reference existing apps")
    return list(values)


def _normalize_news_item(raw, source_data):
    if not isinstance(raw, dict):
        raise ValueError("News item must be an object")
    if set(raw) - _NEWS_KEYS:
        raise ValueError("News item contains unsupported fields")
    item = {
        'title': _editorial_text(raw.get('title'), 'title', 200, True),
        'identifier': _editorial_text(raw.get('identifier'), 'identifier', 128, True),
        'caption': _editorial_text(raw.get('caption'), 'caption', 1000, True),
    }
    if not re.fullmatch(r'[A-Za-z0-9._-]+', item['identifier']):
        raise ValueError("identifier may contain only letters, digits, dot, underscore, and hyphen")
    date_raw = _editorial_text(raw.get('date'), 'date', 64, True)
    try:
        parsed = datetime.fromisoformat(date_raw[:-1] + '+00:00' if date_raw.endswith('Z') else date_raw)
    except ValueError:
        raise ValueError("date must be a timezone-aware ISO-8601 value")
    if parsed.tzinfo is None:
        raise ValueError("date must include a timezone")
    item['date'] = parsed.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    color = raw.get('tintColor')
    if color not in (None, ''):
        if not isinstance(color, str) or not re.fullmatch(r'#?[0-9A-Fa-f]{6}', color.strip()):
            raise ValueError("tintColor must be a six-digit hex color")
        item['tintColor'] = '#' + color.strip().lstrip('#').upper()
    for field in ('imageURL', 'url'):
        value = raw.get(field)
        if value in (None, ''):
            continue
        value = _editorial_text(value, field, 2048, False)
        parsed_url = urlparse(value)
        if parsed_url.scheme not in ('http', 'https') or not parsed_url.hostname or parsed_url.username or parsed_url.password:
            raise ValueError(f"{field} must be an absolute HTTP(S) URL without credentials")
        item[field] = value
    if 'notify' in raw:
        if not isinstance(raw['notify'], bool):
            raise ValueError("notify must be a boolean")
        item['notify'] = raw['notify']
    app_id = raw.get('appID')
    if app_id not in (None, ''):
        app_id = _editorial_text(app_id, 'appID', 256, False)
        known = {app.get('bundleIdentifier') for app in source_data.get('apps', []) if isinstance(app, dict)}
        if app_id not in known:
            raise ValueError("appID must reference an existing app")
        item['appID'] = app_id
    return item


_VERSION_NUMBER_RE = re.compile(r"\d+(?:\.\d+)*")


def _version_key(version):
    """Numeric key for ordering versions, or None when there is no number."""
    match = _VERSION_NUMBER_RE.search(version or "") if isinstance(version, str) else None
    return tuple(int(part) for part in match.group(0).split(".")) if match else None


def _insert_version(versions, entry):
    """Insert a version entry so versions[0] stays the newest. Clients treat
    versions[0] as the latest build, so an older backport release imported
    after a newer one must not land there. Versions without a number keep
    the old "newest first by arrival" behaviour."""
    new = _version_key(entry.get("version"))
    if new is not None:
        for index, existing in enumerate(versions):
            current = _version_key(existing.get("version")) if isinstance(existing, dict) else None
            if current is None or current <= new:
                versions.insert(index, entry)
                return index
        versions.append(entry)
        return len(versions) - 1
    versions.insert(0, entry)
    return 0


def _is_http_url(value):
    if not isinstance(value, str) or not value.strip():
        return False
    parsed = urlparse(value.strip())
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


ALREADY_PRESENT = "already exists; nothing to add"


# Version retention (plan 091) is an opt-in, per-app "keep the newest version
# plus N before it". It lives in its own file rather than in source.json
# because source.json is public and no sideloading client has a use for it.
# A missing or unreadable file means no app has a policy, so nothing is
# ever pruned by accident.
RETENTION_MAX_PREVIOUS = 100
RETENTION_PLATFORMS = ("ios", "android")
_RETENTION_WRITE_LOCK = threading.Lock()


def _retention_path():
    return os.path.join(DATA_DIR, "retention.json")


def _valid_keep_previous(value):
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= RETENTION_MAX_PREVIOUS


# An app's own policy may also be "all": keep every version even when a
# global default is set. No policy at all means the app follows the default.
RETENTION_KEEP_ALL = "all"


def _valid_app_policy(value):
    return value == RETENTION_KEEP_ALL or _valid_keep_previous(value)


def _read_retention():
    """The whole store: {"ios": {...}, "android": {...}, "default": n|None}.
    Never raises; a missing or unreadable file means no policy anywhere."""
    data = {platform: {} for platform in RETENTION_PLATFORMS}
    data["default"] = None
    try:
        with open(_retention_path(), 'r') as f:
            raw = json.load(f)
    except FileNotFoundError:
        return data
    except Exception as e:
        logging.error(f"Error loading retention store: {str(e)}")
        return data
    if isinstance(raw, dict):
        for platform in RETENTION_PLATFORMS:
            entries = raw.get(platform)
            if isinstance(entries, dict):
                data[platform] = {k: v for k, v in entries.items()
                                  if isinstance(k, str) and _valid_app_policy(v)}
        if _valid_keep_previous(raw.get("default")):
            data["default"] = raw["default"]
    return data


def load_retention():
    """Per-app policies, {"ios": {bundle_id: n|"all"}, "android": {package: n|"all"}}; never raises."""
    data = _read_retention()
    return {platform: data[platform] for platform in RETENTION_PLATFORMS}


def retention_default():
    """The global default for apps without their own policy, or None (keep all)."""
    return _read_retention()["default"]


def retention_keep_previous(platform, app_id):
    """How many versions before the newest one app keeps, or None for all:
    the app's own policy, else the global default."""
    data = _read_retention()
    policy = data[platform].get(app_id)
    if policy == RETENTION_KEEP_ALL:
        return None
    return policy if policy is not None else data["default"]


def _write_retention(mutate):
    """Read the store, apply `mutate(data)`, and replace the file atomically.
    Raises if the write fails."""
    with _RETENTION_WRITE_LOCK:
        data = _read_retention()
        if mutate(data) is False:
            return data
        path = _retention_path()
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".retention-", suffix=".json.tmp")
        try:
            with os.fdopen(fd, 'w') as f:
                json.dump(data, f, indent=2, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise
    return data


def set_retention(platform, app_id, keep_previous):
    """Store one app's policy (a number or "all"); None clears it, so the
    app follows the default. Raises if the write fails."""
    def mutate(data):
        if keep_previous is None:
            if app_id not in data[platform]:
                return False
            del data[platform][app_id]
        else:
            data[platform][app_id] = keep_previous
    return _write_retention(mutate)


def set_retention_default(keep_previous):
    """Store the global default; None removes it. Raises if the write fails."""
    def mutate(data):
        if data["default"] == keep_previous:
            return False
        data["default"] = keep_previous
    return _write_retention(mutate)


def _forget_retention(platform, app_id):
    """A deleted app drops its policy, so re-adding it later does not
    silently inherit a pruning rule nobody remembers setting."""
    try:
        set_retention(platform, app_id, None)
    except Exception as e:
        logging.warning(f"Could not clear the retention policy of {app_id}: {e}")


# Where each iOS app's hosted icon came from: "ipa" (Feather extracted it)
# or "operator" (uploaded, downloaded from a URL the operator gave, or set in
# the editor). Both kinds live at /icons/<bundle>/icon.<ext>, so without this
# record a new version could never tell whether replacing the icon would
# overwrite the operator's choice. Kept out of source.json, which is public.
ICON_SOURCES = ("ipa", "operator")
_ICON_SOURCES_WRITE_LOCK = threading.Lock()


def _icon_sources_path():
    return os.path.join(DATA_DIR, "icon-sources.json")


def load_icon_sources():
    """{bundle_id: "ipa" | "operator"}; never raises."""
    try:
        with open(_icon_sources_path(), 'r') as f:
            raw = json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        logging.error(f"Error loading icon sources: {str(e)}")
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and v in ICON_SOURCES}


def set_icon_source(bundle_id, source):
    """Record where an app's icon came from; None forgets it. Never raises:
    a lost record only means the next version works it out again."""
    try:
        with _ICON_SOURCES_WRITE_LOCK:
            data = load_icon_sources()
            if source is None:
                if bundle_id not in data:
                    return
                del data[bundle_id]
            elif data.get(bundle_id) == source:
                return
            else:
                data[bundle_id] = source
            path = _icon_sources_path()
            directory = os.path.dirname(path) or "."
            os.makedirs(directory, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".icon-sources-", suffix=".json.tmp")
            try:
                with os.fdopen(fd, 'w') as f:
                    json.dump(data, f, indent=2, sort_keys=True)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, path)
            except Exception:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
                raise
    except Exception as e:
        logging.warning(f"Could not record the icon source of {bundle_id}: {e}")


# Pairs of one app's iOS and Android builds whose IDs differ, so the admin
# list shows them as one entry. Apps with the same ID pair without a record.
# The catalogs themselves stay separate: phones read only their own.
_APP_LINKS_WRITE_LOCK = threading.Lock()


def _app_links_path():
    return os.path.join(DATA_DIR, "app-links.json")


def load_app_links():
    """[{"ios": bundle_id, "android": package}, ...]; never raises."""
    try:
        with open(_app_links_path(), 'r') as f:
            raw = json.load(f)
    except FileNotFoundError:
        return []
    except Exception as e:
        logging.error(f"Error loading app links: {str(e)}")
        return []
    links = raw.get("links") if isinstance(raw, dict) else None
    return [{"ios": l["ios"], "android": l["android"]} for l in links or []
            if isinstance(l, dict) and isinstance(l.get("ios"), str) and isinstance(l.get("android"), str)]


def _write_app_links(mutate):
    """Apply `mutate(links)` and replace the file atomically. Raises if the
    write fails; returns mutate's result."""
    with _APP_LINKS_WRITE_LOCK:
        links = load_app_links()
        result = mutate(links)
        if result is False:
            return result
        path = _app_links_path()
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".app-links-", suffix=".json.tmp")
        try:
            with os.fdopen(fd, 'w') as f:
                json.dump({"links": links}, f, indent=2, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise
        return result


def _forget_app_links(platform, app_id):
    """A deleted app leaves no link behind, so a re-added app starts unpaired."""
    def mutate(links):
        kept = [l for l in links if l[platform] != app_id]
        if len(kept) == len(links):
            return False
        links[:] = kept
    try:
        _write_app_links(mutate)
    except Exception as e:
        logging.warning(f"Could not drop the links of {app_id}: {e}")


def _would_be_newest(versions, version):
    """True if _insert_version would put `version` at versions[0]."""
    new = _version_key(version)
    if new is None or not versions or not isinstance(versions[0], dict):
        return True
    current = _version_key(versions[0].get("version"))
    return current is None or current <= new


def _content_version(src):
    """Short SHA-256 of an icon's bytes for its URL (?v=...). Feather and
    AltStore cache images by URL, so a replaced icon needs a new URL before
    phones show it. `src` is a path or a FileStorage; its position is kept."""
    digest = hashlib.sha256()
    if isinstance(src, (str, os.PathLike)):
        with open(src, 'rb') as f:
            for chunk in iter(lambda: f.read(1 << 20), b''):
                digest.update(chunk)
    else:
        stream = getattr(src, "stream", src)
        position = stream.tell()
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            digest.update(chunk)
        stream.seek(position)
    return digest.hexdigest()[:12]


def _same_icon(stored, extracted):
    """Do two encoded icons show the same pixels? Compares decoded RGBA, so
    re-encoding the same image still matches. Undecodable input never does."""
    try:
        a, b = _open_icon(stored).convert("RGBA"), _open_icon(extracted).convert("RGBA")
        return a.size == b.size and a.tobytes() == b.tobytes()
    except Exception:
        return False


def _pruned_note(labels):
    if not labels:
        return None
    return f"Retention removed {len(labels)} older version{'s' if len(labels) != 1 else ''}: {', '.join(labels)}"


class SourceManager:
    stored_icon_version = None  # set by save_icon_file / download_icon_from_url
    """Manages the AltSource data and file operations"""
    
    def __init__(self, source_file):
        self.source_file = source_file
        # NOTE: this in-process lock serializes writes within one Python
        # process only. Waitress serves one process with many threads, so
        # this holds today. If this app is ever served by gunicorn with
        # -w > 1 (or any multi-process WSGI setup), this lock silently stops
        # protecting anything and would have to become a cross-process
        # file lock.
        self._lock = threading.Lock()
        self.ensure_data_directory()
        self.initialize_source()

    def ensure_data_directory(self):
        """Ensure data and upload directories exist"""
        os.makedirs(DATA_DIR, exist_ok=True)
        os.makedirs(UPLOAD_FOLDER, exist_ok=True)
        os.makedirs(IPA_FOLDER, exist_ok=True)
        os.makedirs(ICON_FOLDER, exist_ok=True)
        os.makedirs(BACKUP_FOLDER, exist_ok=True)
        logging.info("Data directories verified")
    
    def get_ipa_path(self, bundle_id, version):
        """Get the file path for an IPA file.

        Read-only. It does not create the bundle subdirectory; callers
        that write to this path must create it first.
        """
        bundle_folder = os.path.join(IPA_FOLDER, secure_filename(bundle_id))
        filename = f"{secure_filename(version)}.ipa"
        return os.path.join(bundle_folder, filename)
    
    @staticmethod
    def _storage_conflict(source_data, bundle_id, version):
        """None, or why (bundle_id, version) cannot be stored safely.

        IPA paths, Garage keys, icon folders and download URLs are built with
        secure_filename(), which maps distinct strings to one name
        ('com.app' / 'com.app.', '1.2.3+4' / '1.2.34'). The catalogue compares
        raw strings, so a colliding ID or version looked new and overwrote
        another entry's binary."""
        bundle_key, version_key = secure_filename(bundle_id or ""), secure_filename(version or "")
        if not bundle_key or not version_key:
            return f"{bundle_id!r} {version!r} cannot be stored (empty file name after sanitising)"
        for app in source_data.get("apps", []):
            other = app.get("bundleIdentifier") or ""
            if other != bundle_id:
                if secure_filename(other) == bundle_key:
                    return f"Bundle identifier {bundle_id!r} collides with existing app {other!r} in storage"
                continue
            for entry in app.get("versions", []):
                existing = entry.get("version") if isinstance(entry, dict) else None
                if existing and existing != version and secure_filename(existing) == version_key:
                    return f"Version {version!r} collides with existing version {existing!r} in storage"
        return None

    def check_ipa(self, source, bundle_id, label):
        """Refuse anything that is not a real IPA before it is stored.

        `source` is a path or a seekable file object. Raises
        IpaInspectionError (not caught by the save/download helpers, so the
        route reports the reason). A different CFBundleIdentifier is only a
        warning. Renamed patched builds go under their own catalog ID on
        purpose, but devices install and update by the IPA's identifier,
        so the uploader should know. The warning stays in self.ipa_warning
        for the caller's success message, and the inspection in
        self.ipa_inspection for _declare_permissions. Every caller holds
        self._lock.
        """
        self.ipa_warning = None
        self.ipa_inspection = None
        self.extracted_icon = None
        inspection = inspect_ipa(source, label or "IPA")
        self.ipa_inspection = inspection
        if getattr(self, "_icon_wanted", False):
            # The uploader gave no icon and the app has none: take it from
            # the IPA (Info.plist icon files / iTunesArtwork, CgBI decoded).
            self.extracted_icon = _extract_ipa_icon(source)
            if hasattr(source, "seek"):
                source.seek(0)
        if inspection.bundle_identifier != bundle_id:
            self.ipa_warning = (
                f"Note: this IPA's bundle identifier is {inspection.bundle_identifier}, "
                f"not {bundle_id}; devices install and update it as {inspection.bundle_identifier}."
            )
            logging.warning("IPA for %s declares bundle identifier %s", bundle_id, inspection.bundle_identifier)
        return inspection

    def save_ipa_file(self, file, bundle_id, version, dest_path=None):
        """Save an uploaded IPA file through the configured storage backend
        (ipa_storage, Plan 011).

        If dest_path is given, save there instead. update_version passes a
        local staging path so the whole replacement IPA is on local disk
        before it is committed to the storage backend. A comment in
        update_version says why: the existing hosted object must not be touched
        until the replacement is known to be complete. This staging write
        always goes to local disk, whatever the backend.

        Returns (truthy-on-success, size) to match the existing call
        sites, which only check whether the first element is truthy.
        """
        filepath = None
        try:
            self.check_ipa(file.stream, bundle_id, file.filename)
            file.stream.seek(0)
            if dest_path:
                filepath = dest_path
                os.makedirs(os.path.dirname(filepath), exist_ok=True)
                file.save(filepath)
                file_size = get_file_size(filepath)
                logging.info(f"Staged IPA file: {filepath} ({file_size} bytes)")
                return filepath, file_size

            file_size = ipa_storage.put(file, bundle_id, version)
            if file_size is None:
                return None, 0
            return True, file_size
        except IpaInspectionError:
            raise
        except Exception as e:
            logging.error(f"Error saving IPA file: {str(e)}")
            if filepath and os.path.exists(filepath):
                try:
                    os.remove(filepath)
                except OSError:
                    pass
            return None, 0

    def download_ipa_from_url(self, url, bundle_id, version, dest_path=None):
        """Download an IPA file from a URL and commit it through the
        configured storage backend (ipa_storage, Plan 011).

        The bytes always land on local disk first. The size limit and
        content decoding below apply there, and the same file is the
        "local temp file" Plan 011 stages through before committing to the
        backend. If dest_path is given, that local file *is* the
        destination (see save_ipa_file's docstring). Otherwise it is a temp
        file, removed once ipa_storage.put() has committed it or failed.
        """
        filepath = None
        is_staging_write = dest_path is not None
        try:
            logging.info(f"Downloading IPA from: {url}")
            response = requests.get(url, stream=True, timeout=300)
            response.raise_for_status()

            if dest_path:
                filepath = dest_path
                os.makedirs(os.path.dirname(filepath), exist_ok=True)
            else:
                os.makedirs(UPLOAD_FOLDER, exist_ok=True)
                fd, filepath = tempfile.mkstemp(dir=UPLOAD_FOLDER, suffix=".ipa")
                os.close(fd)

            total = 0
            limit = app.config.get("MAX_CONTENT_LENGTH") or (2 * 1024 * 1024 * 1024)
            deadline = time.monotonic() + DOWNLOAD_DEADLINE_SECONDS
            with open(filepath, 'wb') as f:
                for chunk in response.iter_content(chunk_size=1 << 20):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if time.monotonic() > deadline:
                        f.close()
                        os.remove(filepath)
                        filepath = None
                        raise ValueError(f"Download took longer than {DOWNLOAD_DEADLINE_SECONDS}s")
                    if total > limit:
                        f.close()
                        os.remove(filepath)
                        raise ValueError(f"Download exceeded size limit of {limit} bytes")
                    f.write(chunk)

            self.check_ipa(filepath, bundle_id, url.rsplit('/', 1)[-1].split('?')[0])

            if is_staging_write:
                file_size = get_file_size(filepath)
                logging.info(f"Downloaded IPA file: {filepath} ({file_size} bytes)")
                return filepath, file_size

            file_size = ipa_storage.put(filepath, bundle_id, version)
            if os.path.exists(filepath):
                try:
                    os.remove(filepath)
                except OSError:
                    pass
            if file_size is None:
                return None, 0
            return True, file_size
        except IpaInspectionError:
            if filepath and os.path.exists(filepath):
                try:
                    os.remove(filepath)
                except OSError:
                    pass
            raise
        except Exception as e:
            logging.error(f"Error downloading IPA file: {str(e)}")
            if filepath and os.path.exists(filepath):
                try:
                    os.remove(filepath)
                except OSError:
                    pass
            return None, 0

    def delete_ipa_file(self, bundle_id, version):
        """Delete IPA file for a version via the configured storage
        backend (ipa_storage, Plan 011)."""
        return ipa_storage.delete(bundle_id, version)
    
    def get_local_ipa_url(self, bundle_id, version, base_url=None):
        """Get the URL path for serving a local IPA file"""
        filename = f"{secure_filename(version)}.ipa"
        path = f"/ipas/{secure_filename(bundle_id)}/{filename}"
        if base_url:
            return f"{base_url.rstrip('/')}{path}"
        return path
    
    def save_icon_file(self, file, bundle_id):
        """Save uploaded icon file and return its stored extension. Sets
        self.stored_icon_version to the stored bytes' content version."""
        self.stored_icon_version = None
        try:
            ext = file.filename.rsplit('.', 1)[1].lower() if '.' in file.filename else 'png'
            if ext not in ALLOWED_ICON_EXTENSIONS:
                return None
            version = _content_version(file)
            if icon_storage.put(file, bundle_id, ext):
                self.stored_icon_version = version
                logging.info(f"Saved icon file for {bundle_id} ({ext})")
                return ext
            return None
        except Exception as e:
            logging.error(f"Error saving icon file: {str(e)}")
            return None
    
    def download_icon_from_url(self, url, bundle_id):
        """Download icon file from URL and store it through icon_storage.
        Sets self.stored_icon_version like save_icon_file."""
        self.stored_icon_version = None
        filepath = None
        try:
            logging.info(f"Downloading icon from: {url}")
            response = requests.get(url, stream=True, timeout=30)
            response.raise_for_status()
            
            # Determine file extension from content type or URL
            content_type = response.headers.get('content-type', '')
            ext = 'png'
            if 'jpeg' in content_type or 'jpg' in content_type:
                ext = 'jpg'
            elif 'webp' in content_type:
                ext = 'webp'
            elif 'gif' in content_type:
                ext = 'gif'
            elif url.lower().endswith(('.jpg', '.jpeg', '.webp', '.gif')):
                ext = url.lower().rsplit('.', 1)[1]
            
            fd, filepath = tempfile.mkstemp(dir=UPLOAD_FOLDER, suffix=f".{ext}")
            os.close(fd)

            total = 0
            limit = app.config.get("MAX_CONTENT_LENGTH") or (2 * 1024 * 1024 * 1024)
            deadline = time.monotonic() + DOWNLOAD_DEADLINE_SECONDS
            with open(filepath, 'wb') as f:
                for chunk in response.iter_content(chunk_size=1 << 20):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if time.monotonic() > deadline:
                        f.close()
                        os.remove(filepath)
                        filepath = None
                        raise ValueError(f"Download took longer than {DOWNLOAD_DEADLINE_SECONDS}s")
                    if total > limit:
                        f.close()
                        os.remove(filepath)
                        filepath = None
                        raise ValueError(f"Download exceeded size limit of {limit} bytes")
                    f.write(chunk)

            version = _content_version(filepath)
            if icon_storage.put(filepath, bundle_id, ext):
                self.stored_icon_version = version
                logging.info(f"Downloaded icon file for {bundle_id} ({ext})")
                return ext
            return None
        except Exception as e:
            logging.error(f"Error downloading icon file: {str(e)}")
            return None
        finally:
            if filepath and os.path.exists(filepath):
                try:
                    os.remove(filepath)
                except OSError:
                    pass
    
    def delete_icon_file(self, bundle_id):
        """Delete all icon variants for an app via the configured backend."""
        return icon_storage.delete(bundle_id)
    
    def get_hosted_icon_url(self, bundle_id, ext, base_url=None, version=None):
        """Build the app-owned icon URL. `version` (a content hash) goes in
        the query, so the path stays what serve_icon routes on."""
        path = f"/icons/{secure_filename(bundle_id)}/icon.{secure_filename(ext)}"
        if version:
            path += f"?v={version}"
        if base_url:
            return f"{base_url.rstrip('/')}{path}"
        return path

    @staticmethod
    def _hosted_icon_ext(app):
        """The extension of the icon this server hosts for `app`, or None
        when its iconURL points anywhere else."""
        icon = (app or {}).get('iconURL') if isinstance(app, dict) else None
        if not isinstance(icon, str):
            return None
        bundle = secure_filename(str(app.get('bundleIdentifier') or ''))
        path = urlparse(icon.strip()).path
        prefix = f"/icons/{bundle}/icon."
        if not bundle or not path.startswith(prefix):
            return None
        ext = path[len(prefix):]
        return ext if ext in ALLOWED_ICON_EXTENSIONS else None
    
    def initialize_source(self):
        """Initialize source.json, or replace untouched template artwork."""
        if not os.path.exists(self.source_file):
            initial_source = {
                "name": "My AltStore Source",
                "subtitle": "Custom iOS app repository",
                "description": "A custom source for managing iOS apps with AltStore and Feather",
                "iconURL": SOURCE_ARTWORK_URL,
                "headerURL": SOURCE_ARTWORK_URL,
                "website": "https://example.com",
                "tintColor": "#4185A9",
                "featuredApps": [],
                "apps": [],
                "news": [],
                "nsfw": False
            }
            self.save_source(initial_source)
            logging.info("Initialized new source.json file")
            return

        source_data = self.load_source()
        if not isinstance(source_data, dict):
            return

        updated_fields = []
        for field, legacy_url in LEGACY_SOURCE_ARTWORK_URLS.items():
            if source_data.get(field) == legacy_url:
                source_data[field] = SOURCE_ARTWORK_URL
                updated_fields.append(field)

        if updated_fields and self.save_source(source_data):
            logging.info(
                "Replaced legacy source artwork: %s",
                ", ".join(updated_fields),
            )
    
    def load_source(self):
        """Load source data from JSON file"""
        try:
            with open(self.source_file, 'r') as f:
                return json.load(f)
        except Exception as e:
            logging.error(f"Error loading source: {str(e)}")
            return None
    
    def _backup_source(self):
        """Copy the current source.json into data/backups/ before it is
        replaced, then prune old backups down to the most recent 20.

        Best effort only. A failure here is logged and swallowed. A failed
        backup is a nuisance, but letting it block save_source, and with it
        the live catalog write, would turn a nuisance into data loss.

        Filenames use a UTC timestamp plus an incrementing counter suffix
        (".001", ".002", ...). The timestamp has one-second resolution, so
        without the counter two backups in the same second would collide.
        """
        if not os.path.exists(self.source_file):
            return
        try:
            os.makedirs(BACKUP_FOLDER, exist_ok=True)
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            counter = 0
            while True:
                suffix = f".{counter:03d}" if counter else ""
                backup_path = os.path.join(BACKUP_FOLDER, f"source-{timestamp}{suffix}.json")
                if not os.path.exists(backup_path):
                    break
                counter += 1
            with open(self.source_file, 'rb') as src, open(backup_path, 'wb') as dst:
                dst.write(src.read())

            # Prune to the most recent 20 backups.
            backups = sorted(
                (f for f in os.listdir(BACKUP_FOLDER) if f.startswith("source-") and f.endswith(".json")),
                reverse=True
            )
            for stale in backups[20:]:
                try:
                    os.remove(os.path.join(BACKUP_FOLDER, stale))
                except OSError as e:
                    logging.warning(f"Could not remove stale backup {stale}: {e}")
        except Exception as e:
            logging.error(f"Error backing up source: {str(e)}")

    def save_source(self, source_data):
        """Save source data to JSON file atomically.

        Writes to a temp file in the same directory then atomically renames
        it into position, so a crash mid-write can never truncate the live
        catalog. A timestamped copy of the previous catalog is kept in
        data/backups/.
        """
        tmp_path = None
        try:
            self._backup_source()
            directory = os.path.dirname(self.source_file) or "."
            fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".source-", suffix=".json.tmp")
            with os.fdopen(fd, 'w') as f:
                json.dump(source_data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.source_file)
            return True
        except Exception as e:
            logging.error(f"Error saving source: {str(e)}")
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            return False

    def restore_backup(self, filename, expected_sha256, allow_missing_artifacts=False):
        """Validate and atomically restore one exact catalog snapshot."""
        with self._lock:
            path = _resolve_backup_path(filename)
            actual_sha256 = _sha256_file(path)
            if not isinstance(expected_sha256, str) or not hmac.compare_digest(actual_sha256, expected_sha256):
                return False, "Snapshot changed since preview", None
            candidate, error = _load_catalog_snapshot(path)
            if error:
                return False, error, None
            current = self.load_source()
            issues = _scan_catalog_health(candidate)
            # Only real artifact errors block. The scan also emits severity
            # "info" notes under the same kinds (a downloadURL on another
            # host), which made every restore with an external URL fail.
            blocking = [issue for issue in issues
                        if issue.get('severity') == 'error'
                        and issue.get('kind') in ('missing-ipa', 'not-a-zip', 'empty-or-nonpublic-downloadURL')]
            if blocking and not allow_missing_artifacts:
                return False, "Snapshot references missing or invalid IPA artifacts", None
            diff = _catalog_structural_diff(current or {}, candidate)
            if not self.save_source(candidate):
                return False, "Failed to restore catalog", None
            return True, "Catalog restored", {"diff": diff, "issues": issues}
    
    def get_current_dates(self):
        """Get properly formatted dates for Feather compatibility"""
        current_date = datetime.now(timezone.utc)
        return {
            'feather_date': current_date.strftime("%Y-%m-%d"),
            'version_date': current_date.strftime("%Y-%m-%dT%H:%M:%SZ")
        }
    
    @staticmethod
    def _has_real_icon(app):
        icon = (app or {}).get('iconURL') if isinstance(app, dict) else None
        return isinstance(icon, str) and icon.strip() and icon.strip() != SOURCE_ARTWORK_URL

    def _store_extracted_icon(self, bundle_id, base_url):
        """Persist self.extracted_icon (a temp PNG) as the app's hosted icon.
        Best effort: returns (hosted_url, ext) or (None, None); always
        removes the temp file."""
        path = getattr(self, "extracted_icon", None)
        self.extracted_icon = None
        if not path:
            return None, None
        try:
            with open(path, "rb") as fh:
                ext = self.save_icon_file(FileStorage(stream=fh, filename="icon.png"), bundle_id)
            if ext:
                set_icon_source(bundle_id, "ipa")
                return self.get_hosted_icon_url(bundle_id, ext, base_url, self.stored_icon_version), ext
            return None, None
        except Exception as e:
            logging.warning("could not store icon extracted from IPA for %s: %s", bundle_id, e)
            return None, None
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def backfill_icons(self, base_url=None):
        """Give every app without a real icon one extracted from its newest
        hosted IPA. The slow part (fetch and extract) runs outside the lock,
        and the write re-checks under it, so it never overwrites an icon
        set in the meantime. Returns {"added": n, "missing": [bundle ids]}."""
        with self._lock:
            source_data = self.load_source() or {}
            targets = []
            for app_entry in source_data.get('apps', []):
                if not isinstance(app_entry, dict) or self._has_real_icon(app_entry):
                    continue
                versions = [v for v in app_entry.get('versions', []) if isinstance(v, dict) and v.get('version')]
                if versions:
                    targets.append((app_entry.get('bundleIdentifier'), versions[0]['version']))
        added, missing, found = 0, [], {}
        for bundle_id, version in targets:
            icon_path = None
            try:
                icon_path = self._stored_ipa_icon(bundle_id, version) if bundle_id else None
                if not icon_path:
                    missing.append(bundle_id)
                    continue
                with open(icon_path, "rb") as fh:
                    ext = self.save_icon_file(FileStorage(stream=fh, filename="icon.png"), bundle_id)
                if ext:
                    found[bundle_id] = self.get_hosted_icon_url(bundle_id, ext, base_url, self.stored_icon_version)
                else:
                    missing.append(bundle_id)
            except Exception as e:
                logging.warning("icon backfill failed for %s: %s", bundle_id, e)
                missing.append(bundle_id)
            finally:
                if icon_path and os.path.exists(icon_path):
                    try:
                        os.remove(icon_path)
                    except OSError:
                        pass
        if found:
            with self._lock:
                source_data = self.load_source() or {}
                for app_entry in source_data.get('apps', []):
                    bid = app_entry.get('bundleIdentifier') if isinstance(app_entry, dict) else None
                    if bid in found and not self._has_real_icon(app_entry):
                        app_entry['iconURL'] = found[bid]
                        added += 1
                        set_icon_source(bid, "ipa")
                self.save_source(source_data)
        return {"added": added, "missing": missing}

    def _stored_ipa_icon(self, bundle_id, version):
        """Extract the icon from a stored IPA (downloaded first when the
        backend serves it remotely). Returns a temp PNG path the caller must
        delete, or None. Raises only for a failed download."""
        if not ipa_storage.exists(bundle_id, version):
            return None
        url = ipa_storage.public_url(bundle_id, version)
        if not url:
            return _extract_ipa_icon(self.get_ipa_path(bundle_id, version))
        fd, tmp_ipa = tempfile.mkstemp(dir=UPLOAD_FOLDER, suffix=".ipa")
        os.close(fd)
        try:
            with requests.get(url, stream=True, timeout=300) as resp:
                resp.raise_for_status()
                with open(tmp_ipa, "wb") as f:
                    for chunk in resp.iter_content(1 << 20):
                        f.write(chunk)
            return _extract_ipa_icon(tmp_ipa)
        finally:
            try:
                os.remove(tmp_ipa)
            except OSError:
                pass

    def _icon_follows_ipa(self, app):
        """Should a new version's IPA icon replace this app's icon? Yes when
        Feather extracted the current one, no when the operator chose it.
        An app from before icon-sources.json has no record: its icon counts
        as extracted when it matches the icon in its newest stored IPA, and
        the answer is recorded so the comparison runs once."""
        bundle_id = app.get('bundleIdentifier')
        source = load_icon_sources().get(bundle_id)
        if source:
            return source == "ipa"
        ext = self._hosted_icon_ext(app)
        if not ext:
            return False   # the iconURL points elsewhere; the operator chose it
        versions = [v for v in app.get('versions') or [] if isinstance(v, dict) and v.get('version')]
        if not versions:
            return False
        icon_path = None
        try:
            icon_path = self._stored_ipa_icon(bundle_id, versions[0]['version'])
            if not icon_path:
                return False   # nothing to compare yet; a later version decides
            stored = icon_storage.read(bundle_id, ext)
            with open(icon_path, "rb") as f:
                extracted = f.read()
            # A missing stored icon has nothing worth keeping.
            follows = stored is None or _same_icon(stored, extracted)
        except Exception as e:
            logging.warning("could not compare the icon of %s with its IPA: %s", bundle_id, e)
            return False
        finally:
            if icon_path and os.path.exists(icon_path):
                try:
                    os.remove(icon_path)
                except OSError:
                    pass
        set_icon_source(bundle_id, "ipa" if follows else "operator")
        return follows

    def icon_from_ipa(self, bundle_id, base_url=None):
        """Replace an app's icon with the one in its newest stored IPA, and
        let later versions keep it current. The operator's way back after
        uploading an icon, or when the automatic check guessed wrong."""
        with self._lock:
            app_entry = self.get_app(bundle_id)
            if not app_entry:
                return None, "App not found"
            versions = [v for v in app_entry.get('versions') or [] if isinstance(v, dict) and v.get('version')]
            if not versions:
                return False, "The app has no version to take an icon from"
            icon_path = self._stored_ipa_icon(bundle_id, versions[0]['version'])
            if not icon_path:
                return False, f"No icon found in the stored IPA of version {versions[0]['version']}"
            self.extracted_icon = icon_path
            icon_url, ext = self._store_extracted_icon(bundle_id, base_url)
            if not icon_url:
                return False, "Failed to store the icon"
            source_data = self.load_source()
            for entry in (source_data or {}).get('apps', []):
                if isinstance(entry, dict) and entry.get('bundleIdentifier') == bundle_id:
                    entry['iconURL'] = icon_url
            if not source_data or not self.save_source(source_data):
                return False, "Failed to save source data"
            icon_storage.cleanup_variants(bundle_id, ext)
            return True, "Icon taken from the newest IPA"

    def add_app_manual(self, data, ipa_file=None, download_from_url=False, icon_file=None, download_icon_from_url=False, base_url=None):
        """Add app manually with provided data"""
        with self._lock:
            try:
                return self._add_app_manual_locked(data, ipa_file, download_from_url, icon_file, download_icon_from_url, base_url)
            finally:
                self._icon_wanted = False
                if getattr(self, "extracted_icon", None):
                    try:
                        os.remove(self.extracted_icon)
                    except OSError:
                        pass
                    self.extracted_icon = None

    def _add_app_manual_locked(self, data, ipa_file, download_from_url, icon_file, download_icon_from_url, base_url):
            self.ipa_warning = None
            self.ipa_inspection = None
            source_data = self.load_source()
            if not source_data:
                return False, "Failed to load source data"
        
            dates = self.get_current_dates()
            bundle_id = data['bundleIdentifier']
            version = data['version']

            # Match add_version's idempotency rule before touching storage.
            # Manual form retries must not overwrite an existing binary or
            # append a duplicate catalog version.
            for existing_app in source_data.get('apps', []):
                if existing_app.get('bundleIdentifier') == bundle_id:
                    if any(
                        isinstance(existing_version, dict)
                        and existing_version.get('version') == version
                        for existing_version in existing_app.get('versions', [])
                    ):
                        return True, f"Version {version} {ALREADY_PRESENT}"

            conflict = self._storage_conflict(source_data, bundle_id, version)
            if conflict:
                return False, conflict

            download_url = data.get('downloadURL', '')
            icon_url = data.get('iconURL', '')
            if not (ipa_file and allowed_file(ipa_file.filename)) and not _is_http_url(download_url):
                # An empty or relative downloadURL makes AltStore reject the
                # whole source, not just this app.
                return False, "An IPA file or an http(s) download URL is required"

            existing_app = next((a for a in source_data.get('apps', []) if a.get('bundleIdentifier') == bundle_id), None)
            icon_supplied = bool(icon_file and allowed_icon_file(icon_file.filename)) or bool((icon_url or '').strip())
            # An icon the uploader supplied always wins over one extracted
            # from the IPA, for new and existing apps alike.
            if existing_app is not None:
                self._icon_wanted = not icon_supplied and (
                    not self._has_real_icon(existing_app)
                    or (_would_be_newest(existing_app.get('versions') or [], version)
                        and self._icon_follows_ipa(existing_app)))
            else:
                self._icon_wanted = not icon_supplied

            # Handle the IPA file: upload, download, or use the URL
            file_size = 0
            stored_ipa = False
            if ipa_file and allowed_file(ipa_file.filename):
                # Upload file
                filepath, file_size = self.save_ipa_file(ipa_file, bundle_id, version)
                if filepath:
                    stored_ipa = True
                    download_url = self.get_local_ipa_url(bundle_id, version, base_url)
                else:
                    return False, f"Failed to save uploaded IPA for {bundle_id} {version}"
            elif download_from_url and download_url:
                # Download from URL
                filepath, file_size = self.download_ipa_from_url(download_url, bundle_id, version)
                if filepath:
                    stored_ipa = True
                    download_url = self.get_local_ipa_url(bundle_id, version, base_url)
                else:
                    return False, f"Failed to download IPA from {download_url}"

            if file_size is None:
                # get_file_size could not stat the file even though the save/
                # download itself reported success. Record 0 rather than
                # publish `null` into source.json, because clients expect an int.
                file_size = 0

            # Handle the icon file: upload, download, or use the URL
            stored_icon_ext = None
            user_icon_url = None
            if icon_file and allowed_icon_file(icon_file.filename):
                # Upload icon file
                stored_icon_ext = self.save_icon_file(icon_file, bundle_id)
                if stored_icon_ext:
                    icon_url = user_icon_url = self.get_hosted_icon_url(bundle_id, stored_icon_ext, base_url, self.stored_icon_version)
                else:
                    if stored_ipa:
                        self.delete_ipa_file(bundle_id, version)   # no orphan IPA without a catalog entry
                    return False, f"Failed to save uploaded icon for {bundle_id}"
            elif download_icon_from_url and icon_url:
                # Download icon from URL
                stored_icon_ext = self.download_icon_from_url(icon_url, bundle_id)
                if stored_icon_ext:
                    icon_url = user_icon_url = self.get_hosted_icon_url(bundle_id, stored_icon_ext, base_url, self.stored_icon_version)
                else:
                    if stored_ipa:
                        self.delete_ipa_file(bundle_id, version)   # no orphan IPA without a catalog entry
                    return False, f"Failed to download icon from {icon_url}"

            auto_icon_url, auto_icon_ext = self._store_extracted_icon(bundle_id, base_url)
            if auto_icon_url:
                icon_url = auto_icon_url
                stored_icon_ext = auto_icon_ext

            new_app = {
                "name": data['name'],
                "bundleIdentifier": bundle_id,
                "developerName": data['developerName'],
                "localizedDescription": data.get('localizedDescription', ''),
                "iconURL": icon_url,
                "addedDate": dates['feather_date'],
                "versions": [{
                    "version": version,
                    "buildVersion": str(data.get('buildVersion') or version),
                    "date": dates['version_date'],
                    "downloadURL": download_url,
                    "minOSVersion": data.get('minOSVersion') or '14.0',
                    "size": file_size
                }]
            }
            if data.get('versionDescription'):
                new_app['versions'][0]['localizedDescription'] = data['versionDescription']
            if data.get('subtitle'):
                new_app['subtitle'] = data['subtitle']
            permissions = data.get('appPermissions')
            if isinstance(permissions, dict) and permissions.get('privacy'):
                new_app['appPermissions'] = {
                    "entitlements": [],
                    "privacy": dict(permissions['privacy']),
                }
        
            # Check if app already exists
            existing_index = None
            for i, app in enumerate(source_data['apps']):
                if app['bundleIdentifier'] == bundle_id:
                    existing_index = i
                    break
        
            if existing_index is not None:
                # Update existing app with new version
                _insert_version(source_data['apps'][existing_index].setdefault('versions', []), new_app['versions'][0])
                source_data['apps'][existing_index]['addedDate'] = dates['feather_date']
                # Point the catalogue at whichever icon was just stored;
                # cleanup_variants below deletes every other extension, so
                # leaving the old iconURL here served a 404.
                if auto_icon_url or user_icon_url:
                    source_data['apps'][existing_index]['iconURL'] = auto_icon_url or user_icon_url
                logging.info(f"Updated app: {data['name']}")
            else:
                # Add new app
                source_data['apps'].append(new_app)
                logging.info(f"Added new app: {data['name']}")
            target = source_data['apps'][existing_index] if existing_index is not None else new_app
            _declare_permissions(target, self.ipa_inspection)
        
            if self.save_source(source_data):
                if stored_icon_ext:
                    icon_storage.cleanup_variants(bundle_id, stored_icon_ext)
                if icon_supplied:
                    set_icon_source(bundle_id, "operator")
                return True, " ".join(filter(None, ["App added successfully", getattr(self, "ipa_warning", None)]))
            return False, "Failed to save source data"

    def delete_app(self, bundle_identifier):
        """Delete app by bundle identifier"""
        with self._lock:
            source_data = self.load_source()
            if not source_data:
                return False, "Failed to load source data"
        
            # Find app to delete IPA files
            app_to_delete = None
            for app in source_data['apps']:
                if app['bundleIdentifier'] == bundle_identifier:
                    app_to_delete = app
                    break
        
            initial_count = len(source_data['apps'])
            source_data['apps'] = [
                app for app in source_data['apps'] 
                if app['bundleIdentifier'] != bundle_identifier
            ]
        
            if len(source_data['apps']) < initial_count:
                # Drop editorial references to the deleted app. A dangling
                # featuredApps entry or news appID is published as-is, and
                # the news item then fails validation on its next save.
                featured = source_data.get('featuredApps')
                if isinstance(featured, list):
                    source_data['featuredApps'] = [b for b in featured if b != bundle_identifier]
                for item in source_data.get('news') or []:
                    if isinstance(item, dict) and item.get('appID') == bundle_identifier:
                        del item['appID']
                # Commit the catalogue first, then delete files, as
                # delete_version does. A failed save must not leave the live
                # catalogue pointing at IPAs that are already gone; a failed
                # file delete afterwards leaves only an orphan.
                success = self.save_source(source_data)
                if success:
                    if app_to_delete:
                        for version in app_to_delete.get('versions', []):
                            self.delete_ipa_file(bundle_identifier, version.get('version', ''))
                    self.delete_icon_file(bundle_identifier)
                    _forget_retention("ios", bundle_identifier)
                    set_icon_source(bundle_identifier, None)
                    _forget_app_links("ios", bundle_identifier)
                return success, "App deleted successfully" if success else "Failed to save source after deletion"
            else:
                return False, "App not found"

    def delete_version(self, bundle_identifier, version):
        """Delete a single version entry (and its IPA) from an app."""
        with self._lock:
            source_data = self.load_source()
            if not source_data:
                return False, "Failed to load source data"

            app_index = None
            for i, app in enumerate(source_data['apps']):
                if app['bundleIdentifier'] == bundle_identifier:
                    app_index = i
                    break

            if app_index is None:
                return False, "App not found"

            app = source_data['apps'][app_index]
            version_index = None
            for i, v in enumerate(app.get('versions', [])):
                if v['version'] == version:
                    version_index = i
                    break

            if version_index is None:
                return False, "Version not found"

            if len(app.get('versions', [])) <= 1:
                return False, "Cannot delete the only version; delete the app instead"

            app['versions'].pop(version_index)

            success = self.save_source(source_data)
            if success:
                self.delete_ipa_file(bundle_identifier, version)
            return success, "Version deleted successfully" if success else "Failed to save source after deletion"

    def get_app(self, bundle_identifier):
        """Get app by bundle identifier"""
        source_data = self.load_source()
        if not source_data:
            return None
        
        for app in source_data.get('apps', []):
            if app['bundleIdentifier'] == bundle_identifier:
                return app
        return None
    
    def update_app(self, bundle_identifier, data, icon_file=None, download_icon_from_url=False, base_url=None):
        """Update app details"""
        with self._lock:
            source_data = self.load_source()
            if not source_data:
                return False, "Failed to load source data"
        
            app_index = None
            for i, app in enumerate(source_data['apps']):
                if app['bundleIdentifier'] == bundle_identifier:
                    app_index = i
                    break
        
            if app_index is None:
                return False, "App not found"
        
            # Update app fields
            app = source_data['apps'][app_index]
            updatable_fields = ['name', 'developerName', 'localizedDescription', 'subtitle', 'tintColor']
            for field in updatable_fields:
                if field in data and data[field] is not None:
                    app[field] = data[field]

            # Handle screenshotURLs separately. Accept a JSON list or a
            # newline/comma-separated string, and overwrite only when the key
            # is present, the same "only when present" rule as the scalar
            # fields above.
            if 'screenshotURLs' in data and data['screenshotURLs'] is not None:
                raw_screenshots = data['screenshotURLs']
                if isinstance(raw_screenshots, list):
                    screenshot_items = raw_screenshots
                else:
                    normalized = raw_screenshots.replace(',', '\n')
                    screenshot_items = normalized.split('\n')
                app['screenshotURLs'] = [
                    item.strip() for item in screenshot_items if item and item.strip()
                ]

            # Handle the icon file: upload, download, or use the URL
            # Only update icon if a new one is provided
            icon_url = data.get('iconURL', '')
            icon_updated = False
            stored_icon_ext = None

            if icon_file and allowed_icon_file(icon_file.filename):
                # Upload icon file
                stored_icon_ext = self.save_icon_file(icon_file, bundle_identifier)
                if stored_icon_ext:
                    icon_url = self.get_hosted_icon_url(bundle_identifier, stored_icon_ext, base_url, self.stored_icon_version)
                    app['iconURL'] = icon_url
                    icon_updated = True
                else:
                    return False, f"Failed to save uploaded icon for {bundle_identifier}"
            elif download_icon_from_url and icon_url:
                # Download icon from URL
                stored_icon_ext = self.download_icon_from_url(icon_url, bundle_identifier)
                if stored_icon_ext:
                    icon_url = self.get_hosted_icon_url(bundle_identifier, stored_icon_ext, base_url, self.stored_icon_version)
                    app['iconURL'] = icon_url
                    icon_updated = True
                else:
                    return False, f"Failed to download icon from {icon_url}"
            elif icon_url and icon_url.strip():
                # Just update URL (only if not empty)
                app['iconURL'] = icon_url
                icon_updated = True
            # If icon_updated is False, preserve existing icon (don't modify app['iconURL'])
        
            success = self.save_source(source_data)
            if success and stored_icon_ext:
                icon_storage.cleanup_variants(bundle_identifier, stored_icon_ext)
            if success and icon_updated:
                set_icon_source(bundle_identifier, "operator")
            return success, "App updated successfully" if success else "Failed to update app"
    
    def add_version(self, bundle_identifier, version_data, ipa_file=None, download_from_url=False, base_url=None):
        """Add a new version to an existing app"""
        with self._lock:
            try:
                return self._add_version_locked(bundle_identifier, version_data, ipa_file, download_from_url, base_url)
            finally:
                self._icon_wanted = False
                if getattr(self, "extracted_icon", None):
                    try:
                        os.remove(self.extracted_icon)
                    except OSError:
                        pass
                    self.extracted_icon = None

    def _add_version_locked(self, bundle_identifier, version_data, ipa_file, download_from_url, base_url):
            self.ipa_warning = None
            self.ipa_inspection = None
            self.pruned_versions = []
            source_data = self.load_source()
            if not source_data:
                return False, "Failed to load source data"
        
            app_index = None
            for i, app in enumerate(source_data['apps']):
                if app['bundleIdentifier'] == bundle_identifier:
                    app_index = i
                    break
        
            if app_index is None:
                return False, "App not found"
        
            dates = self.get_current_dates()
            app = source_data['apps'][app_index]
        
            # Ensure versions array exists
            if 'versions' not in app:
                app['versions'] = []
        
            # Get minOSVersion from provided data, or from existing version, or default
            min_os = version_data.get('minOSVersion')
            if not min_os and app['versions']:
                min_os = app['versions'][0].get('minOSVersion', '14.0')
            if not min_os:
                min_os = '14.0'
        
            version = version_data['version']
            if any(isinstance(v, dict) and v.get('version') == version for v in app.get('versions', [])):
                return True, f"Version {version} {ALREADY_PRESENT}"
            conflict = self._storage_conflict(source_data, bundle_identifier, version)
            if conflict:
                return False, conflict

            download_url = version_data.get('downloadURL', '')
            if not (ipa_file and allowed_file(ipa_file.filename)) and not _is_http_url(download_url):
                return False, "An IPA file or an http(s) download URL is required"
            file_size = version_data.get('size', 0)
            # An older backport never replaces the icon of a newer version.
            had_icon = self._has_real_icon(app)
            self._icon_wanted = not had_icon or (
                _would_be_newest(app['versions'], version) and self._icon_follows_ipa(app))
        
            # Handle the IPA file: upload, download, or use the URL
            if ipa_file and allowed_file(ipa_file.filename):
                # Upload file
                filepath, file_size = self.save_ipa_file(ipa_file, bundle_identifier, version)
                if filepath:
                    download_url = self.get_local_ipa_url(bundle_identifier, version, base_url)
                else:
                    return False, f"Failed to save uploaded IPA for {bundle_identifier} {version}"
            elif download_from_url and download_url:
                # Download from URL
                filepath, file_size = self.download_ipa_from_url(download_url, bundle_identifier, version)
                if filepath:
                    download_url = self.get_local_ipa_url(bundle_identifier, version, base_url)
                else:
                    return False, f"Failed to download IPA from {download_url}"

            if file_size is None:
                # Same "unknown size" rationale as add_app_manual above.
                file_size = 0

            new_version = {
                "version": version,
                "buildVersion": str(version_data.get('buildVersion') or version),
                "date": dates['version_date'],
                "downloadURL": download_url,
                "minOSVersion": min_os,
                "size": file_size
            }
            if version_data.get('localizedDescription'):
                new_version['localizedDescription'] = version_data['localizedDescription']
        
            position = _insert_version(app['versions'], new_version)
            app['addedDate'] = dates['feather_date']
            auto_icon_url, auto_icon_ext = self._store_extracted_icon(bundle_identifier, base_url)
            if auto_icon_url:
                app['iconURL'] = auto_icon_url
            _declare_permissions(app, self.ipa_inspection)
            # Only an update prunes. A backport that lands below the newest
            # version is not an update and must not delete anything.
            dropped = []
            if position == 0:
                dropped = self._cut_versions(app, retention_keep_previous("ios", bundle_identifier))

            success = self.save_source(source_data)
            if not success:
                return False, "Failed to add version"
            if auto_icon_url:
                # A legacy icon may have another extension; it is now unused.
                icon_storage.cleanup_variants(bundle_identifier, auto_icon_ext)
            self.pruned_versions = self._delete_pruned_ipas(bundle_identifier, dropped)
            return True, " ".join(filter(None, ["Version added successfully", getattr(self, 'ipa_warning', None),
                                                _pruned_note(self.pruned_versions)]))

    @staticmethod
    def _cut_versions(app, keep_previous):
        """Remove the versions past the newest plus keep_previous from `app`
        in memory (versions[0] is the newest) and return them. The caller saves
        the source first and deletes their IPAs only after, so a failed save
        loses no binary."""
        versions = app.get('versions') or []
        if keep_previous is None or len(versions) <= keep_previous + 1:
            return []
        dropped = versions[keep_previous + 1:]
        del versions[keep_previous + 1:]
        return dropped

    def _delete_pruned_ipas(self, bundle_identifier, dropped):
        labels = []
        for entry in dropped:
            version = entry.get('version') if isinstance(entry, dict) else None
            if isinstance(version, str) and version:
                self.delete_ipa_file(bundle_identifier, version)
                labels.append(version)
        if labels:
            logging.info("Retention removed %s versions %s", bundle_identifier, ", ".join(labels))
            notify("prune_versions", f"Retention removed {bundle_identifier} {', '.join(labels)}")
        return labels

    def prune_versions(self, bundle_identifier, keep_previous):
        """Apply a retention policy now rather than on the next update.
        Returns (success, message, removed version strings)."""
        with self._lock:
            source_data = self.load_source()
            if not source_data:
                return False, "Failed to load source data", []
            app = next((a for a in source_data['apps'] if a.get('bundleIdentifier') == bundle_identifier), None)
            if app is None:
                return False, "App not found", []
            dropped = self._cut_versions(app, keep_previous)
            if not dropped:
                return True, "Nothing to remove", []
            if not self.save_source(source_data):
                return False, "Failed to save source after pruning", []
            labels = self._delete_pruned_ipas(bundle_identifier, dropped)
            return True, _pruned_note(labels), labels
    
    def set_version_notes(self, bundle_identifier, version, text):
        """Set one published version's release notes (AltStore shows a
        version's localizedDescription as "what's new"). The binary and every
        other field are untouched."""
        with self._lock:
            source_data = self.load_source()
            app = next((a for a in (source_data or {}).get('apps', []) if a.get('bundleIdentifier') == bundle_identifier), None)
            if app is None:
                return False, "App not found"
            entry = next((v for v in app.get('versions', []) if isinstance(v, dict) and v.get('version') == version), None)
            if entry is None:
                return False, f"Version {version} not found"
            entry['localizedDescription'] = text
            return (True, "Release notes updated") if self.save_source(source_data) else (False, "Failed to save source data")

    def declare_permissions(self, bundle_identifier, inspection):
        """Declare an already-published IPA's permissions on its app
        (_declare_permissions); no version or binary changes. Returns
        (ok, keys added); ok is False only when the catalogue could not be
        saved."""
        with self._lock:
            source_data = self.load_source()
            app = next((a for a in (source_data or {}).get('apps', []) if a.get('bundleIdentifier') == bundle_identifier), None)
            if app is None:
                return True, []
            added = _declare_permissions(app, inspection)
            if added and not self.save_source(source_data):
                return False, []
            return True, added

    def update_version(self, bundle_identifier, version, version_data, ipa_file=None, download_from_url=False, base_url=None):
        """Update a specific version of an app"""
        with self._lock:
            self.ipa_inspection = None
            source_data = self.load_source()
            if not source_data:
                return False, "Failed to load source data"
        
            app_index = None
            for i, app in enumerate(source_data['apps']):
                if app['bundleIdentifier'] == bundle_identifier:
                    app_index = i
                    break
        
            if app_index is None:
                return False, "App not found"
        
            app = source_data['apps'][app_index]
            version_index = None
        
            for i, v in enumerate(app.get('versions', [])):
                if v['version'] == version:
                    version_index = i
                    break
        
            if version_index is None:
                return False, "Version not found"
        
            # Update version fields
            version_obj = app['versions'][version_index]
        
            # Handle the IPA file update: upload, download, or use the URL.
            #
            # Capture the whole replacement to a local temp file first
            # (plan 011), and commit it to the storage backend only once that
            # capture has succeeded. ipa_storage.put() is an atomic
            # os.replace() for the local backend and an upload straight to
            # the final key for Garage. A failed fetch must never destroy a
            # binary that is still being served. The old, dangerous behaviour
            # deleted the original before the replacement was confirmed;
            # staging locally first prevents that on either backend.
            if ipa_file and allowed_file(ipa_file.filename):
                tmp_path = self.get_ipa_path(bundle_identifier, version) + ".new"
                filepath, _ = self.save_ipa_file(ipa_file, bundle_identifier, version, dest_path=tmp_path)
                if filepath:
                    file_size = ipa_storage.put(filepath, bundle_identifier, version)
                    if os.path.exists(filepath):
                        try:
                            os.remove(filepath)
                        except OSError:
                            pass
                    if file_size is None:
                        return False, f"Failed to save uploaded IPA for {bundle_identifier} {version}; original file untouched"
                    version_obj['downloadURL'] = self.get_local_ipa_url(bundle_identifier, version, base_url)
                    version_obj['size'] = file_size
                else:
                    return False, f"Failed to save uploaded IPA for {bundle_identifier} {version}; original file untouched"
            elif download_from_url and version_data.get('downloadURL'):
                tmp_path = self.get_ipa_path(bundle_identifier, version) + ".new"
                filepath, _ = self.download_ipa_from_url(version_data['downloadURL'], bundle_identifier, version, dest_path=tmp_path)
                if filepath:
                    file_size = ipa_storage.put(filepath, bundle_identifier, version)
                    if os.path.exists(filepath):
                        try:
                            os.remove(filepath)
                        except OSError:
                            pass
                    if file_size is None:
                        return False, f"Failed to download IPA from {version_data['downloadURL']}; original file untouched"
                    version_obj['downloadURL'] = self.get_local_ipa_url(bundle_identifier, version, base_url)
                    version_obj['size'] = file_size
                else:
                    return False, f"Failed to download IPA from {version_data['downloadURL']}; original file untouched"
            else:
                # Just update URL and other fields
                updatable_fields = ['downloadURL', 'minOSVersion']
                for field in updatable_fields:
                    if field in version_data and version_data[field] is not None:
                        version_obj[field] = version_data[field]
            
                # Update size if provided
                if 'size' in version_data and version_data['size'] is not None:
                    version_obj['size'] = version_data['size']
            _declare_permissions(app, self.ipa_inspection)
        
            success = self.save_source(source_data)
            return success, "Version updated successfully" if success else "Failed to update version"
    
    def update_source_info(self, data):
        """Update source metadata"""
        with self._lock:
            source_data = self.load_source()
            if not source_data:
                return False, "Failed to load source data"
        
            if not isinstance(data, dict):
                return False, "Expected a JSON object"
            updates = {}
            for key in ['name', 'subtitle', 'description', 'website', 'tintColor', 'iconURL']:
                value = data.get(key)
                if not value:
                    continue
                if not isinstance(value, str):
                    return False, f"{key} must be a string"
                value = value.strip()
                # Every client renders these, so hold them to the same rules
                # as news items: absolute http(s) URLs and a #RRGGBB colour.
                if key in ('website', 'iconURL'):
                    parsed = urlparse(value)
                    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
                        return False, f"{key} must be an absolute http(s) URL"
                elif key == 'tintColor':
                    if not re.fullmatch(r'#?[0-9A-Fa-f]{6}', value):
                        return False, "tintColor must be a six-digit hex colour like #4185A9"
                    value = '#' + value.lstrip('#').upper()
                updates[key] = value
            source_data.update(updates)
        
            success = self.save_source(source_data)
            return success, "Source information updated successfully" if success else "Failed to update source information"

    def update_featured_apps(self, payload):
        with self._lock:
            source_data = self.load_source()
            if not source_data:
                return False, "Failed to load source data", None
            values = _normalize_featured_apps(payload, source_data)
            source_data['featuredApps'] = values
            success = self.save_source(source_data)
            return success, "Featured apps updated" if success else "Failed to update featured apps", values

    def upsert_news_item(self, payload):
        with self._lock:
            source_data = self.load_source()
            if not source_data:
                return False, "Failed to load source data", None
            item = _normalize_news_item(payload, source_data)
            news = source_data.get('news', [])
            if not isinstance(news, list):
                return False, "Stored news data is invalid", None
            news = [entry for entry in news if isinstance(entry, dict) and entry.get('identifier') != item['identifier']]
            news.append(item)
            news.sort(key=lambda entry: (entry.get('date', ''), entry.get('identifier', '')), reverse=True)
            source_data['news'] = news
            success = self.save_source(source_data)
            return success, "News item saved" if success else "Failed to save news item", item

    def delete_news_item(self, identifier):
        with self._lock:
            source_data = self.load_source()
            if not source_data:
                return False, "Failed to load source data"
            news = source_data.get('news', [])
            if not isinstance(news, list):
                return False, "Stored news data is invalid"
            kept = [entry for entry in news if not isinstance(entry, dict) or entry.get('identifier') != identifier]
            if len(kept) == len(news):
                return False, "News item not found"
            source_data['news'] = kept
            success = self.save_source(source_data)
            return success, "News item deleted" if success else "Failed to delete news item"


def _safe_base_url():
    """resolve_base_url() outside a request context raises RuntimeError.
    Callers that may run outside a request (module-scope smoke checks,
    scripts) use this instead and treat None as "unknown right now"."""
    try:
        return resolve_base_url()
    except RuntimeError:
        return None


class AndroidRepoManager:
    """Feather's side of the F-Droid repo. It owns repo/*.apk, metadata/*.yml
    and repo-config.json; the fdroid-index sidecar owns everything else
    under FDROID_DIR. Every mutation ends with request_update(), which is
    the only signal the sidecar listens for. Its lock is single-process,
    with the same caveat as SourceManager's."""

    METADATA_KEYS = ("Name", "Summary", "Description", "AuthorName", "WebSite", "SourceCode", "License", "Categories")
    _LIMITS = {"Name": 50, "Summary": 80, "Description": 4000}

    def __init__(self):
        self._lock = threading.Lock()
        os.makedirs(FDROID_REPO_DIR, exist_ok=True)
        os.makedirs(FDROID_METADATA_DIR, exist_ok=True)

    # --- paths -------------------------------------------------------------
    @staticmethod
    def apk_filename(package, version_code):
        return f"{package}_{int(version_code)}.apk"     # matches fdroid's own --rename-apks convention

    def apk_path(self, package, version_code):
        if not ANDROID_PACKAGE_RE.match(package or ""):
            raise ValueError(f"Invalid package name: {package!r}")
        return os.path.join(FDROID_REPO_DIR, self.apk_filename(package, int(version_code)))

    def metadata_path(self, package):
        return os.path.join(FDROID_METADATA_DIR, f"{package}.yml")

    def icon_path(self, package):
        """fdroidserver publishes metadata/<package>/en-US/icon.png as the
        app's icon (index-v1 localized.en-US.icon, index-v2 icon)."""
        return os.path.join(FDROID_METADATA_DIR, package, "en-US", "icon.png")

    def _newest_apk(self, package):
        best = None
        if os.path.isdir(FDROID_REPO_DIR):
            for fn in os.listdir(FDROID_REPO_DIR):
                m = ANDROID_APK_FILENAME_RE.match(fn)
                if m and m.group(1) == package and (best is None or int(m.group(2)) > best[0]):
                    best = (int(m.group(2)), os.path.join(FDROID_REPO_DIR, fn))
        return best

    def mirror_apks(self):
        """Upload every local APK the Garage mirror lacks. Returns
        {"uploaded": n, "failed": [...]}; no-op without a mirror."""
        uploaded, failed = 0, []
        if apk_storage is None or not os.path.isdir(FDROID_REPO_DIR):
            return {"uploaded": 0, "failed": []}
        for fn in sorted(os.listdir(FDROID_REPO_DIR)):
            if not ANDROID_APK_FILENAME_RE.match(fn) or apk_storage.exists(fn):
                continue
            if apk_storage.put(os.path.join(FDROID_REPO_DIR, fn)):
                uploaded += 1
            else:
                failed.append(fn)
        return {"uploaded": uploaded, "failed": failed}

    def refresh_icon(self, package, apk_path):
        """Extract the launcher icon from apk_path into the metadata tree.
        fdroidserver's own extraction misses adaptive/WebP launcher icons,
        which leaves most modern apps iconless. Returns True if written."""
        png = extract_apk_icon(apk_path)
        if not png:
            return False
        dest = self.icon_path(package)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest), prefix=".icon-", suffix=".png.tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(png)
            os.replace(tmp, dest)
        except Exception:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise
        return True

    def backfill_icons(self):
        """Give every package without a published icon one from its newest
        APK. Returns {"added": n, "missing": [packages with no icon Feather can draw]}."""
        added, missing = 0, []
        packages = set()
        if os.path.isdir(FDROID_REPO_DIR):
            for fn in os.listdir(FDROID_REPO_DIR):
                m = ANDROID_APK_FILENAME_RE.match(fn)
                if m and ANDROID_PACKAGE_RE.match(m.group(1)):
                    packages.add(m.group(1))
        for package in sorted(packages):
            if os.path.exists(self.icon_path(package)):
                continue
            newest = self._newest_apk(package)
            try:
                if newest and self.refresh_icon(package, newest[1]):
                    added += 1
                else:
                    missing.append(package)
            except Exception as e:
                logging.warning("icon backfill failed for %s: %s", package, e)
                missing.append(package)
        if added:
            self.request_update()
        return {"added": added, "missing": missing}

    # --- reads ---------------------------------------------------------
    def read_metadata(self, package):
        return self._read_metadata(package)

    def changelog_path(self, package, version_code):
        """fdroidserver reads per-version release notes from
        metadata/<package>/<locale>/changelogs/<versionCode>.txt."""
        return os.path.join(FDROID_METADATA_DIR, package, "en-US", "changelogs", f"{int(version_code)}.txt")

    def write_changelog(self, package, version_code, text):
        if not ANDROID_PACKAGE_RE.match(package or ""):
            raise ValueError(f"Invalid package name: {package!r}")
        path = self.changelog_path(package, version_code)
        with self._lock:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
            with os.fdopen(fd, "w") as f:
                f.write(text.strip() + "\n")
            os.replace(tmp_path, path)

    def ensure_repo_icon(self):
        """Make the next rebuild publish data/fdroid/icon.png as the repo icon.

        config.yml names `repo_icon: icon.png`, which fdroidserver resolves
        against its working directory (data/fdroid/). Nothing ever wrote it,
        so fdroidserver generated a QR-code placeholder at repo/icons/icon.png.
        Current fdroidserver copies the real icon only when that file does
        not exist yet, so the placeholder stays after any fix. Install the
        Feather icon when data/fdroid/icon.png is missing (an operator's own
        file is never overwritten), and remove a published repo icon that
        differs from it so the rebuild copies it again."""
        src = os.path.join(FDROID_DIR, "icon.png")
        published = os.path.join(FDROID_REPO_DIR, "icons", "icon.png")
        try:
            if not os.path.exists(src):
                os.makedirs(FDROID_DIR, exist_ok=True)
                shutil.copyfile(os.path.join(app.root_path, "static", "icon-512.png"), src)
            if os.path.exists(published):
                with open(src, "rb") as want, open(published, "rb") as have:
                    stale = want.read() != have.read()
                if stale:
                    os.remove(published)
                    return True
        except OSError as e:
            logging.warning(f"Could not install the F-Droid repo icon: {e}")
        return False

    def _read_metadata(self, package):
        path = self.metadata_path(package)
        if not os.path.exists(path):
            return None
        try:
            with open(path, 'r') as f:
                return yaml.safe_load(f) or {}
        except Exception as e:
            logging.error(f"Error reading Android metadata for {package}: {str(e)}")
            return None

    def load_index(self):
        """repo/index-v1.json as written by the sidecar, or None if it has never run."""
        path = os.path.join(FDROID_REPO_DIR, "index-v1.json")
        if not os.path.exists(path):
            return None
        try:
            with open(path, 'r') as f:
                return json.load(f)
        except Exception as e:
            logging.error(f"Error reading index-v1.json: {str(e)}")
            return None

    def list_apps(self):
        """Merge of metadata/*.yml (what feather intends) and index-v1.json
        (what is published)."""
        index = self.load_index()
        index_apps = {}
        index_packages = {}
        if index:
            for entry in index.get('apps', []):
                pkg = entry.get('packageName')
                if pkg:
                    index_apps[pkg] = entry
            index_packages = index.get('packages', {}) or {}

        packages = set(index_apps.keys())
        if os.path.isdir(FDROID_METADATA_DIR):
            for fn in os.listdir(FDROID_METADATA_DIR):
                if fn.endswith('.yml'):
                    packages.add(fn[:-4])

        disk_versions = {}  # {package: {version_code: filename}}
        if os.path.isdir(FDROID_REPO_DIR):
            for fn in os.listdir(FDROID_REPO_DIR):
                m = ANDROID_APK_FILENAME_RE.match(fn)
                if not m:
                    continue
                pkg, vc = m.group(1), int(m.group(2))
                packages.add(pkg)
                disk_versions.setdefault(pkg, {})[vc] = fn

        marker_pending = os.path.exists(FDROID_UPDATE_MARKER)
        apps = []
        for package in sorted(packages):
            meta = self._read_metadata(package) or {}
            index_entry = index_apps.get(package, {})
            name = meta.get('Name') or index_entry.get('name') or package
            summary = meta.get('Summary', '')

            idx_pkg_list = index_packages.get(package, []) or []
            idx_by_vc = {p.get('versionCode'): p for p in idx_pkg_list}
            pkg_disk_versions = disk_versions.get(package, {})
            all_vcs = set(pkg_disk_versions.keys()) | set(idx_by_vc.keys())

            versions = []
            for vc in sorted(all_vcs, reverse=True):
                idx_v = idx_by_vc.get(vc)
                fn = pkg_disk_versions.get(vc) or (idx_v.get('apkName') if idx_v else self.apk_filename(package, vc))
                size = None
                if idx_v is not None:
                    size = idx_v.get('size')
                elif fn:
                    full = os.path.join(FDROID_REPO_DIR, fn)
                    if os.path.exists(full):
                        size = os.path.getsize(full)
                versions.append({
                    "versionCode": vc,
                    "versionName": idx_v.get('versionName') if idx_v else None,
                    "apkName": fn,
                    "size": size,
                    "minSdkVersion": idx_v.get('minSdkVersion') if idx_v else None,
                    "signer": idx_v.get('signer') if idx_v else None,
                    "published": idx_v is not None,
                })

            signers = {v['signer'] for v in versions if v.get('signer')}
            loc = index_entry.get('localized') or {}
            loc = loc.get('en-US') or next(iter(loc.values()), {}) if isinstance(loc, dict) else {}
            icon_url = None
            if isinstance(loc, dict) and loc.get('icon'):
                icon_url = f"/fdroid/repo/{package}/en-US/{loc['icon']}"
            elif index_entry.get('icon'):
                icon_url = f"/fdroid/repo/icons-640/{index_entry['icon']}"
            pending = marker_pending or any(not v['published'] for v in versions)
            apps.append({
                "package": package,
                "name": name,
                "summary": summary,
                "description": meta.get('Description', ''),
                "authorName": meta.get('AuthorName', ''),
                "license": meta.get('License', ''),
                "website": meta.get('WebSite', ''),
                "sourceCode": meta.get('SourceCode', ''),
                "categories": meta.get('Categories') or [],
                "versions": versions,
                "pending": pending,
                "mixed_signers": len(signers) > 1,
                "icon": icon_url,
            })
        return apps

    def status(self, sync_url=False):
        if sync_url and self._sync_repo_config_url():
            self.request_update()
        configured = os.path.exists(FDROID_FINGERPRINT)
        fingerprint = None
        if configured:
            try:
                with open(FDROID_FINGERPRINT, 'r') as f:
                    fingerprint = f.read().strip() or None
            except Exception as e:
                logging.error(f"Error reading fingerprint.txt: {str(e)}")
                fingerprint = None
            configured = fingerprint is not None

        base = _safe_base_url()
        if base:
            repo_url = base.rstrip('/') + '/fdroid/repo'
        else:
            repo_url = self.repo_config().get('repo_url', '')

        subscribe_url = None
        if configured and fingerprint and repo_url:
            subscribe_url = f"{repo_url}?fingerprint={fingerprint}"

        last_update = None
        if os.path.exists(FDROID_LAST_UPDATE):
            try:
                with open(FDROID_LAST_UPDATE, 'r') as f:
                    last_update = json.load(f)
            except Exception as e:
                logging.error(f"Error reading last-update.json: {str(e)}")
                last_update = None

        index = self.load_index()
        index_timestamp = (index.get('repo') or {}).get('timestamp') if index else None
        cfg = self.repo_config()

        return {
            "configured": configured,
            "fingerprint": fingerprint,
            "repo_url": repo_url,
            "subscribe_url": subscribe_url,
            "pending": os.path.exists(FDROID_UPDATE_MARKER),
            "last_update": last_update,
            "index_timestamp": index_timestamp,
            # For the admin UI, not part of the plan's contract sketch. They
            # come from repo_config() so the Android tab can pre-fill its
            # name/description fields without a second route.
            "name": cfg.get("name", ""),
            "description": cfg.get("description", ""),
        }

    def repo_config(self):
        """repo-config.json or defaults {'name': 'Feather Android', 'description': ''}"""
        if os.path.exists(FDROID_REPO_CONFIG):
            try:
                with open(FDROID_REPO_CONFIG, 'r') as f:
                    return json.load(f)
            except Exception as e:
                logging.error(f"Error reading repo-config.json: {str(e)}")
        return {"name": "Feather Android", "description": ""}

    # --- writes (all under self._lock, all end with request_update) --------
    def _write_repo_config_file(self, cfg):
        os.makedirs(FDROID_DIR, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=FDROID_DIR, prefix=".repo-config-", suffix=".json.tmp")
        try:
            with os.fdopen(fd, 'w') as f:
                json.dump(cfg, f, indent=2)
            os.replace(tmp_path, FDROID_REPO_CONFIG)
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

    REPO_NAME_MAX = 100
    REPO_DESCRIPTION_MAX = 2000

    def write_repo_config(self, name, description):
        """Validated, because the values end up in fdroidserver's config.yml,
        and one it cannot parse makes every later rebuild fail."""
        for field, value, limit in (("name", name, self.REPO_NAME_MAX),
                                    ("description", description, self.REPO_DESCRIPTION_MAX)):
            if not isinstance(value, str):
                raise ValueError(f"{field} must be a string")
            if len(value) > limit:
                raise ValueError(f"{field} must be at most {limit} characters")
            if any(ord(c) < 32 and c not in "\n\t" or ord(c) == 127 for c in value):
                raise ValueError(f"{field} contains control characters")
        name = name.strip() or "Feather Android"
        description = description.strip()
        base = _safe_base_url()
        repo_url = (base.rstrip('/') + '/fdroid/repo') if base else self.repo_config().get('repo_url', '')
        cfg = {"name": name, "description": description, "repo_url": repo_url}
        with self._lock:
            self._write_repo_config_file(cfg)
        self.request_update()

    def _sync_repo_config_url(self):
        """Persist the request/config-derived public URL when it changes."""
        base = _safe_base_url()
        if not base:
            if not self.repo_config().get('repo_url'):
                logging.warning(
                    "Android repo URL is unknown; the sidecar will advertise its "
                    "localhost fallback until PUBLIC_BASE_URL is set"
                )
            return False
        want = base.rstrip('/') + '/fdroid/repo'
        cfg = self.repo_config()
        if cfg.get('repo_url') == want:
            return False
        cfg = {
            "name": cfg.get("name") or "Feather Android",
            "description": cfg.get("description") or "",
            "repo_url": want,
        }
        with self._lock:
            self._write_repo_config_file(cfg)
        return True

    def validate_metadata(self, fields):
        """Validate and normalize API metadata without mutating storage."""
        normalized = {}
        for key, value in fields.items():
            if key not in self.METADATA_KEYS or value is None:
                continue
            if key == "Categories":
                if isinstance(value, str):
                    value = [category.strip() for category in value.split(',') if category.strip()]
                if (
                    not isinstance(value, list)
                    or not value
                    or any(not isinstance(category, str) or not category.strip() for category in value)
                ):
                    raise ValueError("Categories must be a non-empty list of strings")
                normalized[key] = [category.strip() for category in value]
                continue
            if not isinstance(value, str):
                raise ValueError(f"{key} must be a string")
            limit = self._LIMITS.get(key)
            if limit is not None and len(value) > limit:
                raise ValueError(f"{key} must be at most {limit} characters")
            normalized[key] = value
        return normalized

    def write_metadata(self, package, fields):
        """fields is a subset of METADATA_KEYS, merged into the existing yml.
        Enforces Name <= 50, Summary <= 80, Description <= 4000, and
        Categories as a list (default ['Feather'])."""
        if not ANDROID_PACKAGE_RE.match(package or ""):
            raise ValueError(f"Invalid package name: {package!r}")
        fields = self.validate_metadata(fields)

        with self._lock:
            data = self._read_metadata(package) or {}
            for key in self.METADATA_KEYS:
                if key not in fields or fields[key] is None:
                    continue
                if key == "Categories":
                    data[key] = list(fields[key])
                else:
                    data[key] = fields[key]
            if not data.get("Categories"):
                data["Categories"] = ["Feather"]

            os.makedirs(FDROID_METADATA_DIR, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=FDROID_METADATA_DIR, prefix=f".{package}-", suffix=".yml.tmp")
            try:
                with os.fdopen(fd, 'w') as f:
                    yaml.safe_dump(data, f, sort_keys=True, allow_unicode=True, default_flow_style=False)
                os.replace(tmp_path, self.metadata_path(package))
            except Exception:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
                raise
        self.request_update()

    def add_apk(self, src_path, expected_package=None):
        """Inspect src_path with _inspect_apk. If expected_package is given and
        differs, raise ValueError. If the destination APK already exists,
        return (False, info_dict) without overwriting. Otherwise move
        src to dest, create the metadata yml if missing (using app_name as
        Name), and return (True, info_dict)."""
        info = _inspect_apk(src_path)
        package = info["package"]
        if expected_package and expected_package != package:
            raise ValueError(
                f"APK package {package!r} does not match expected package {expected_package!r}"
            )
        # Every ingest path (admin upload, Telegram, release importers,
        # /api/publish) lands here, so the opt-in refusal lives here too.
        if info.get("debuggable") and APK_REJECT_DEBUGGABLE:
            raise ValueError("APK is debuggable (android:debuggable=true); upload a release build")

        dest = self.apk_path(package, info["version_code"])
        with self._lock:
            if os.path.exists(dest):
                return False, info
            os.makedirs(FDROID_REPO_DIR, exist_ok=True)
            try:
                os.replace(src_path, dest)
            except OSError as e:
                # UPLOAD_FOLDER and FDROID_REPO_DIR are usually on the same
                # filesystem (both under DATA_DIR), but compose.yml mounts
                # ./data/fdroid as its own bind mount beside ./data, the same
                # layout as ipas/ and icons/. Some Docker storage/mount
                # configurations present it to the container as a different
                # device, so a plain rename crosses devices. Only in that case,
                # fall back to copy and remove.
                if e.errno != errno.EXDEV:
                    raise
                tmp_dest = os.path.join(FDROID_REPO_DIR, f".{os.path.basename(dest)}.part")
                try:
                    shutil.copy2(src_path, tmp_dest)
                    with open(tmp_dest, 'rb') as copied:
                        os.fsync(copied.fileno())
                    os.replace(tmp_dest, dest)
                finally:
                    if os.path.exists(tmp_dest):
                        try:
                            os.remove(tmp_dest)
                        except OSError:
                            pass
                os.remove(src_path)

        if not os.path.exists(self.metadata_path(package)):
            # The label is the APK's own, unvalidated: one over the Name limit
            # used to raise here, after the APK was already in repo/, leaving
            # it with no metadata, no index rebuild and no icon.
            name = (info.get("app_name") or package).strip() or package
            limit = self._LIMITS["Name"]
            if len(name) > limit:
                name = name[:limit - 1].rstrip() + "…"
            self.write_metadata(package, {"Name": name})
        if apk_storage is not None and not apk_storage.put(dest):
            logging.warning("APK %s kept on local disk only; Rebuild index retries the Garage upload",
                            os.path.basename(dest))
        newest = self._newest_apk(package)
        if newest and newest[1] == dest:
            try:
                self.refresh_icon(package, dest)
            except Exception as e:
                logging.warning("could not extract icon for %s: %s", package, e)
        info = {**info, "pruned": self._prune_after_add(package, info)}
        self._sync_repo_config_url()
        self.request_update()
        return True, info

    def _releases(self, package, known=None):
        """This package's APKs on disk as releases, newest first:
        [(versionName, [versionCode, ...]), ...]. A release is every APK that
        shares a versionName, so the per-ABI APKs of one version count once;
        releases rank by their highest versionCode, F-Droid's own notion of
        newer. versionName comes from `known` (an APK just inspected), then
        the published index, then the APK itself. An APK whose versionName
        cannot be read is left out, so it is never counted or pruned."""
        names = {}
        index = self.load_index() or {}
        for entry in (index.get('packages') or {}).get(package) or []:
            if isinstance(entry, dict) and isinstance(entry.get('versionCode'), int) \
                    and isinstance(entry.get('versionName'), str):
                names[entry['versionCode']] = entry['versionName']
        names.update(known or {})
        groups = {}
        if os.path.isdir(FDROID_REPO_DIR):
            for fn in os.listdir(FDROID_REPO_DIR):
                match = ANDROID_APK_FILENAME_RE.match(fn)
                if not match or match.group(1) != package:
                    continue
                code = int(match.group(2))
                name = names.get(code)
                if name is None:
                    try:
                        name = _inspect_apk(os.path.join(FDROID_REPO_DIR, fn)).get("version_name")
                    except Exception as e:
                        logging.warning("retention: cannot read the versionName of %s: %s", fn, e)
                if isinstance(name, str) and name:
                    groups.setdefault(name, []).append(code)
        releases = [(name, sorted(codes, reverse=True)) for name, codes in groups.items()]
        return sorted(releases, key=lambda release: release[1][0], reverse=True)

    def _remove_releases(self, package, releases):
        removed = []
        with self._lock:
            for name, codes in releases:
                for code in codes:
                    try:
                        os.remove(self.apk_path(package, code))
                    except FileNotFoundError:
                        continue
                    removed.append({"versionCode": code, "versionName": name})
        if apk_storage is not None:
            for item in removed:
                apk_storage.delete(self.apk_filename(package, item["versionCode"]))
        if removed:
            labels = sorted({f"{item['versionName']}" for item in removed})
            logging.info("Retention removed %s versions %s", package, ", ".join(labels))
            notify("prune_versions", f"Retention removed {package} {', '.join(labels)}")
        return removed

    def _prune_after_add(self, package, info):
        """Apply the package's retention policy once an added APK makes its
        release the newest. Adding an older build (a backport, or one ABI of
        a release whose others are still to come) prunes nothing. A failure
        here is logged, never raised, because the APK is already published."""
        keep_previous = retention_keep_previous("android", package)
        if keep_previous is None:
            return []
        try:
            name = info.get("version_name")
            releases = self._releases(package, {int(info["version_code"]): name} if name else None)
            if not releases or releases[0][0] != name:
                return []
            return self._remove_releases(package, releases[keep_previous + 1:])
        except Exception as e:
            logging.error(f"Retention pruning failed for {package}: {str(e)}")
            return []

    def prune_versions(self, package, keep_previous):
        """Apply a retention policy now rather than on the next update.
        Returns the removed APKs as [{"versionCode", "versionName"}, ...]."""
        if not ANDROID_PACKAGE_RE.match(package or ""):
            raise ValueError(f"Invalid package name: {package!r}")
        removed = self._remove_releases(package, self._releases(package)[keep_previous + 1:])
        if removed:
            self.request_update()
        return removed

    def has_app(self, package):
        return os.path.exists(self.metadata_path(package)) or self._newest_apk(package) is not None

    def delete_version(self, package, version_code):
        if not ANDROID_PACKAGE_RE.match(package or ""):
            raise ValueError(f"Invalid package name: {package!r}")
        try:
            version_code = int(version_code)
        except (TypeError, ValueError):
            raise ValueError(f"Invalid versionCode: {version_code!r}")
        path = self.apk_path(package, version_code)
        with self._lock:
            if not os.path.exists(path):
                return False
            os.remove(path)
        if apk_storage is not None:
            apk_storage.delete(os.path.basename(path))
        self.request_update()
        return True

    def delete_app(self, package):
        if not ANDROID_PACKAGE_RE.match(package or ""):
            raise ValueError(f"Invalid package name: {package!r}")
        removed_something = False
        with self._lock:
            if os.path.isdir(FDROID_REPO_DIR):
                for fn in os.listdir(FDROID_REPO_DIR):
                    match = ANDROID_APK_FILENAME_RE.match(fn)
                    if not match or match.group(1) != package:
                        continue
                    try:
                        os.remove(os.path.join(FDROID_REPO_DIR, fn))
                        removed_something = True
                    except OSError:
                        pass
                    if apk_storage is not None:
                        apk_storage.delete(fn)
            meta_path = self.metadata_path(package)
            if os.path.exists(meta_path):
                os.remove(meta_path)
                removed_something = True
            meta_dir = os.path.join(FDROID_METADATA_DIR, package)
            if os.path.isdir(meta_dir):
                shutil.rmtree(meta_dir, ignore_errors=True)
        _forget_retention("android", package)
        self.request_update()
        return removed_something

    def request_update(self):
        os.makedirs(FDROID_DIR, exist_ok=True)
        self.ensure_repo_icon()
        open(FDROID_UPDATE_MARKER, 'a').close()


# Initialize source manager
source_manager = SourceManager(SOURCE_FILE)

# Plan 073: the Android / F-Droid repository manager. It has its own directory
# tree under DATA_DIR/fdroid and never touches source_manager's data.
android_repo = AndroidRepoManager()

# Initialize the IPA storage backend. STORAGE_BACKEND defaults to "local", so
# nothing changes until an operator sets it to "garage". See
# _require_garage_config for the refuse-to-start check.
if STORAGE_BACKEND == "garage":
    ipa_storage = GarageIpaStorage()
else:
    ipa_storage = LocalIpaStorage()

# APK download mirror (APK_STORAGE_BACKEND, defaults to STORAGE_BACKEND).
apk_storage = GarageApkMirror() if APK_STORAGE_BACKEND == "garage" else None

# Icon storage backend (ICON_STORAGE_BACKEND, defaults to STORAGE_BACKEND).
# It is separate so icons can stay on local disk while IPAs are on Garage.
if ICON_STORAGE_BACKEND == "garage":
    icon_storage = GarageIconStorage()
else:
    icon_storage = LocalIconStorage()


_FDROID_REPO_CSP = (
    "sandbox; default-src 'none'; img-src 'self' data:; style-src 'self' 'unsafe-inline'"
)


@app.after_request
def _security_headers(response):
    """Baseline headers. /fdroid/repo/ holds pages fdroidserver generates
    (index.html interpolates the repo name and description unescaped). A
    sandboxing CSP gives them an opaque origin, so nothing there can reach
    the admin session or API, whatever fdroidserver writes."""
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if request.path.startswith("/fdroid/repo/"):
        response.headers["Content-Security-Policy"] = _FDROID_REPO_CSP
    else:
        response.headers.setdefault("X-Frame-Options", "DENY")
    return response


@app.before_request
def _reject_malformed_json():
    """Every JSON API here takes an object. Reject anything else up front
    with a 400 instead of letting a list/str/None or pathological nesting
    surface as an AttributeError/RecursionError 500 deep in a handler."""
    if request.method != "POST" or not request.is_json:
        return None
    raw = request.get_data(cache=True)
    if not raw.strip():
        return None
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        return jsonify({"success": False, "error": "Request body is not valid JSON"}), 400
    if not isinstance(body, dict):
        return jsonify({"success": False, "error": "Request body must be a JSON object"}), 400
    return None


# Failed-login throttle, per client address, over a sliding window, kept
# in-process (the app is single-process by design). Behind a reverse proxy
# every client shares the proxy's address, so this becomes a global limit.
# It still allows LOGIN_MAX_FAILURES per window, and a success clears it.
LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 60
_login_failures = {}
_login_failures_lock = threading.Lock()


def _login_retry_after(addr, now):
    with _login_failures_lock:
        recent = [t for t in _login_failures.get(addr, []) if now - t < LOGIN_WINDOW_SECONDS]
        _login_failures[addr] = recent
        if len(recent) >= LOGIN_MAX_FAILURES:
            return max(1, int(LOGIN_WINDOW_SECONDS - (now - recent[0])) + 1)
        return 0


def _record_login_failure(addr, now):
    with _login_failures_lock:
        _login_failures.setdefault(addr, []).append(now)
        if len(_login_failures) > 10000:           # bound memory under address spraying
            _login_failures.clear()


def _password_fingerprint():
    return hmac.new(app.secret_key if isinstance(app.secret_key, bytes) else app.secret_key.encode(),
                    ADMIN_PASSWORD.encode(), hashlib.sha256).hexdigest()[:32]


def _session_authed():
    """A signed session cookie is stateless, so it used to outlive a password
    change. It now carries a fingerprint of ADMIN_PASSWORD: changing the
    password (or SECRET_KEY) signs every existing session out."""
    if not session.get('authed'):
        return False
    return hmac.compare_digest(str(session.get('pw', '')), _password_fingerprint())


def requires_auth(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not _session_authed():
            return jsonify({"success": False, "error": "Authentication required"}), 401
        return f(*args, **kwargs)
    return wrapper


# API tokens for agents and CI. A token can publish IPAs/APKs and read the
# catalogue (requires_publish) but never manage tokens, delete apps, or change
# settings, which stay session-only (requires_auth). Only a SHA-256 of each
# token is stored; the plaintext is shown once, at creation.
API_TOKENS_FILE = os.path.join(DATA_DIR, "api-tokens.json")
API_TOKEN_PREFIX = "ftr_"
_api_tokens_lock = threading.Lock()


def _hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _load_api_tokens():
    try:
        with open(API_TOKENS_FILE, "r") as f:
            data = json.load(f)
        return [t for t in data if isinstance(t, dict) and t.get("hash")] if isinstance(data, list) else []
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:
        logging.error(f"Could not read {API_TOKENS_FILE}: {e}")
        return []


def _save_api_tokens(tokens):
    tmp = API_TOKENS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(tokens, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, API_TOKENS_FILE)


def _public_token(t):
    # Tokens from before plan 088 have no kind: they publish.
    return {**{k: t.get(k) for k in ("id", "name", "prefix", "created", "lastUsed", "apps", "expires")},
            "kind": t.get("kind") or "publish"}


def _bearer_token():
    """The live token entry for `Authorization: Bearer ftr_...`, else None.
    Expired tokens are refused like revoked ones."""
    header = request.headers.get("Authorization", "")
    scheme, _, supplied = header.partition(" ")
    supplied = supplied.strip()
    if scheme.lower() != "bearer" or not supplied.startswith(API_TOKEN_PREFIX):
        return None
    digest = _hash_token(supplied)
    with _api_tokens_lock:
        tokens = _load_api_tokens()
        match = next((t for t in tokens if hmac.compare_digest(t["hash"], digest)), None)
        if match is None:
            return None
        now = datetime.now(timezone.utc).replace(microsecond=0)
        if match.get("expires") and _parse_utc(match["expires"]) <= now:
            return None
        last = match.get("lastUsed")
        # Record use at most once a minute so a busy agent is not a write storm.
        if not last or (now - _parse_utc(last)).total_seconds() >= 60:
            match["lastUsed"] = _utc_iso(now)
            try:
                _save_api_tokens(tokens)
            except OSError as e:
                logging.warning(f"Could not record API token use: {e}")
    return match


def _utc_iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def _parse_utc(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _token_may_touch(app_id):
    """Sessions may touch anything; a token limited to `apps` only those IDs."""
    token = g.get("api_token")
    if token is None or not token.get("apps"):
        return True
    return app_id in token["apps"]


def _scope_refusal(app_id):
    return jsonify({"success": False, "id": app_id,
                    "error": f"This token may only publish: {', '.join(g.api_token['apps'])}"}), 403


def requires_publish(f):
    """Admin session OR a valid API token."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        g.api_token = None
        if not _session_authed():
            g.api_token = _bearer_token()
            if g.api_token is None:
                return jsonify({"success": False, "error": "Authentication required"}), 401
            if g.api_token.get("kind") == "backup":
                # A phone holds this token. It may keep settings here, not ship apps.
                return jsonify({"success": False, "error": "This token may only reach device backups"}), 403
        return f(*args, **kwargs)
    return wrapper


def requires_backup(f):
    """Admin session OR a backup-kind API token, while DEVICE_BACKUPS is on.
    A publish token is refused. A token that ships apps has no business
    reading a phone's settings, and a phone's token can't ship one."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not DEVICE_BACKUPS:
            return jsonify({"success": False, "error": "Device backups are turned off"}), 404
        g.api_token = None
        if not _session_authed():
            token = _bearer_token()
            if token is None:
                return jsonify({"success": False, "error": "Authentication required"}), 401
            if token.get("kind") != "backup" or not token.get("apps"):
                return jsonify({"success": False, "error": "This token may not reach device backups"}), 403
            g.api_token = token
        return f(*args, **kwargs)
    return wrapper


# Routes
@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/version')
def version():
    """Public. The commit the running image was built from (CI passes it as
    FEATHER_VERSION). Use it to check a deploy, because route probes stop
    working once the probed route exists in both images."""
    return jsonify({"version": _env("FEATHER_VERSION", "dev")})

@app.route('/store')
def store_preview():
    """Public read-only storefront. Renders client-side from the same public
    documents subscribers fetch (/source.json, /fdroid/repo/index-v1.json),
    so it can never show more than a phone already sees."""
    return render_template('store.html')

@app.route('/api/login', methods=['POST'])
def login():
    addr = request.remote_addr or "unknown"
    now = time.monotonic()
    retry_after = _login_retry_after(addr, now)
    if retry_after:
        resp = jsonify({"success": False, "error": f"Too many failed attempts; try again in {retry_after}s"})
        resp.headers["Retry-After"] = str(retry_after)
        return resp, 429
    data = request.get_json(silent=True) or {}
    supplied = data.get('password', '')
    if not isinstance(supplied, str):
        supplied = ''
    if hmac.compare_digest(supplied.encode(), ADMIN_PASSWORD.encode()):
        with _login_failures_lock:
            _login_failures.pop(addr, None)
        session['authed'] = True
        session['pw'] = _password_fingerprint()
        session.permanent = True
        return jsonify({"success": True})
    _record_login_failure(addr, now)
    logging.warning("Failed login attempt from %s", request.remote_addr)
    return jsonify({"success": False, "error": "Invalid password"}), 401

@app.route('/api/logout', methods=['POST'])
def logout():
    session.clear()
    return jsonify({"success": True})

@app.route('/api/session')
def session_status():
    return jsonify({"authed": _session_authed()})

@app.route('/source.json')
def serve_source():
    try:
        source_data = source_manager.load_source()
        if source_data is None:
            return send_file(SOURCE_FILE, mimetype='application/json')
        return jsonify(normalize_source(source_data))
    except Exception as e:
        logging.error(f"Error serving source: {str(e)}")
        return jsonify({"error": "Source unavailable"}), 404

@app.route('/ipas/<bundle_id>/<filename>')
def serve_ipa(bundle_id, filename):
    """Serve IPA files.

    The catalog URL stays the same whatever the storage backend (plan 011).
    ipa_storage.public_url() returns None for the local backend (send_file
    below) or a Garage web-endpoint URL for the garage backend (302
    redirect). exists() is checked first, so a missing object still gives
    a clean 404 rather than a redirect to a Garage NoSuchKey page.
    """
    try:
        # Security: ensure both URL segments are safe
        safe_bundle_id = secure_filename(bundle_id)
        safe_filename = secure_filename(filename)
        version = safe_filename[:-4] if safe_filename.lower().endswith('.ipa') else safe_filename

        if not ipa_storage.exists(safe_bundle_id, version):
            return jsonify({"error": "IPA file not found"}), 404

        url = ipa_storage.public_url(safe_bundle_id, version)
        if url:
            return redirect(url, code=302)

        filepath = os.path.join(IPA_FOLDER, safe_bundle_id, safe_filename)
        return send_file(filepath, mimetype='application/octet-stream', as_attachment=True, download_name=filename)
    except Exception as e:
        logging.error(f"Error serving IPA: {str(e)}")
        return jsonify({"error": "IPA unavailable"}), 500

@app.route('/icons/<bundle_id>/icon.<ext>')
def serve_icon(bundle_id, ext):
    """Serve app icons through the configured storage backend."""
    try:
        # Security: ensure bundle_id and extension are safe
        safe_bundle_id = secure_filename(bundle_id)
        safe_ext = secure_filename(ext)

        if not safe_bundle_id or safe_bundle_id != bundle_id or not safe_ext or safe_ext != ext:
            return jsonify({"error": "Invalid icon path"}), 400
        
        if safe_ext not in ALLOWED_ICON_EXTENSIONS:
            return jsonify({"error": "Invalid icon format"}), 400
        
        if not icon_storage.exists(safe_bundle_id, safe_ext):
            return jsonify({"error": "Icon file not found"}), 404

        url = icon_storage.public_url(safe_bundle_id, safe_ext)
        if url:
            return redirect(url, code=302)

        filepath = os.path.join(ICON_FOLDER, safe_bundle_id, f"icon.{safe_ext}")
        mimetype = ICON_MIME_TYPES.get(safe_ext, 'image/png')
        
        return send_file(filepath, mimetype=mimetype)
    except Exception as e:
        logging.error(f"Error serving icon: {str(e)}")
        return jsonify({"error": "Icon unavailable"}), 500

@app.route('/qr')
def generate_qr():
    try:
        # Use feather:// URL scheme for QR code
        source_url = resolve_base_url() + '/source.json'
        feather_url = source_url.replace('https://', 'feather://').replace('http://', 'feather://')
        
        qr = qrcode.QRCode(version=1, box_size=10, border=5)
        qr.add_data(feather_url)
        qr.make(fit=True)
        
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format='PNG')
        buf.seek(0)
        
        return send_file(buf, mimetype='image/png')
    except Exception as e:
        logging.error(f"QR generation error: {str(e)}")
        return jsonify({"error": "QR generation failed"}), 500

@app.route('/sw.js')
def service_worker():
    js = """
self.addEventListener('install', (e) => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));
// Network-first for navigations; never cache API or authenticated pages.
self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET') return;
  if (url.pathname.startsWith('/static/')) {
    e.respondWith(caches.open('feather-static-v1').then(async (c) => {
      const hit = await c.match(e.request);
      if (hit) return hit;
      const res = await fetch(e.request);
      if (res.ok) c.put(e.request, res.clone());
      return res;
    }));
  }
  // everything else: default network handling (no caching)
});
""".strip()
    resp = app.response_class(js, mimetype='application/javascript')
    resp.headers['Service-Worker-Allowed'] = '/'
    resp.headers['Cache-Control'] = 'no-cache'
    return resp

@app.route('/api/apps')
def get_apps():
    try:
        source_data = source_manager.load_source()
        if source_data:
            return jsonify(source_data.get('apps', []))
        return jsonify([])
    except Exception as e:
        logging.error(f"Error getting apps: {str(e)}")
        return jsonify([])

@app.route('/api/add-app', methods=['POST'])
@requires_auth
def add_app():
    try:
        base_url = resolve_base_url()
        # Check if request is form-data (file upload) or JSON
        if request.content_type and 'multipart/form-data' in request.content_type:
            # Form data request
            ipa_file = request.files.get('ipaFile')
            download_from_url = request.form.get('downloadFromUrl', 'false').lower() == 'true'
            icon_file = request.files.get('iconFile')
            download_icon_from_url = request.form.get('downloadIconFromUrl', 'false').lower() == 'true'
            data = {
                'name': request.form.get('name'),
                'bundleIdentifier': request.form.get('bundleIdentifier'),
                'developerName': request.form.get('developerName'),
                'localizedDescription': request.form.get('localizedDescription', ''),
                'iconURL': request.form.get('iconURL', ''),
                'version': request.form.get('version'),
                'buildVersion': request.form.get('buildVersion'),
                'downloadURL': request.form.get('downloadURL', ''),
                'minOSVersion': request.form.get('minOSVersion', '14.0')
            }
            privacy_raw = request.form.get('privacy')
            if privacy_raw:
                privacy = json.loads(privacy_raw)
                if not isinstance(privacy, dict):
                    raise ValueError("privacy must be a JSON object")
                data['appPermissions'] = {"entitlements": [], "privacy": privacy}
        else:
            # JSON request (backward compatibility)
            data = request.get_json() if request.is_json else {}
            ipa_file = None
            download_from_url = False
            icon_file = None
            download_icon_from_url = False

        if not data.get('bundleIdentifier'):
            return jsonify({"success": False, "error": "Bundle identifier is required"}), 400

        success, message = source_manager.add_app_manual(
            data,
            ipa_file=ipa_file if ipa_file and ipa_file.filename else None,
            download_from_url=download_from_url,
            icon_file=icon_file if icon_file and icon_file.filename else None,
            download_icon_from_url=download_icon_from_url,
            base_url=base_url,
        )

        if success:
            notify("add_app", f"New app published: {data.get('name')} ({data.get('bundleIdentifier')}) v{data.get('version')}\n{base_url}/source.json")
            return jsonify({"success": True, "message": message})
        else:
            return jsonify({"success": False, "error": message}), 400

    except Exception as e:
        logging.error(f"Error adding app: {str(e)}")
        return jsonify({"success": False, "error": str(e)}), 400

@app.route('/api/delete-app', methods=['POST'])
@requires_auth
def delete_app():
    try:
        data = request.json
        bundle_id = data.get('bundleIdentifier')
        
        if not bundle_id:
            return jsonify({"success": False, "error": "Bundle identifier is required"}), 400
        
        success, message = source_manager.delete_app(bundle_id)

        if success:
            notify("delete_app", f"App removed: {bundle_id}")
            return jsonify({"success": True, "message": message})
        else:
            return jsonify({"success": False, "error": message}), 400
            
    except Exception as e:
        logging.error(f"Error deleting app: {str(e)}")
        return jsonify({"success": False, "error": str(e)}), 400

@app.route('/api/app/<bundle_identifier>')
def get_app(bundle_identifier):
    try:
        app = source_manager.get_app(bundle_identifier)
        if app:
            return jsonify(app)
        return jsonify({"error": "App not found"}), 404
    except Exception as e:
        logging.error(f"Error getting app: {str(e)}")
        return jsonify({"error": str(e)}), 400

@app.route('/api/update-app', methods=['POST'])
@requires_auth
def update_app():
    try:
        base_url = resolve_base_url()
        # Check if request is form-data (file upload) or JSON
        if request.content_type and 'multipart/form-data' in request.content_type:
            # Form data request
            icon_file = request.files.get('iconFile')
            download_icon_from_url = request.form.get('downloadIconFromUrl', 'false').lower() == 'true'
            data = {
                'bundleIdentifier': request.form.get('bundleIdentifier'),
                'name': request.form.get('name'),
                'developerName': request.form.get('developerName'),
                'localizedDescription': request.form.get('localizedDescription', ''),
                'iconURL': request.form.get('iconURL', ''),
                'subtitle': request.form.get('subtitle'),
                'tintColor': request.form.get('tintColor'),
                'screenshotURLs': request.form.get('screenshotURLs')
            }
            bundle_id = data.get('bundleIdentifier')
        else:
            # JSON request (backward compatibility)
            data = request.get_json() if request.is_json else {}
            bundle_id = data.get('bundleIdentifier')
            icon_file = None
            download_icon_from_url = False
        
        if not bundle_id:
            return jsonify({"success": False, "error": "Bundle identifier is required"}), 400
        
        success, message = source_manager.update_app(
            bundle_id, 
            data, 
            icon_file=icon_file if icon_file and icon_file.filename else None,
            download_icon_from_url=download_icon_from_url,
            base_url=base_url
        )
        
        if success:
            return jsonify({"success": True, "message": message})
        else:
            return jsonify({"success": False, "error": message}), 400
            
    except Exception as e:
        logging.error(f"Error updating app: {str(e)}")
        return jsonify({"success": False, "error": str(e)}), 400

@app.route('/api/add-version', methods=['POST'])
@requires_auth
def add_version():
    try:
        base_url = resolve_base_url()
        # Check if request is form-data (file upload) or JSON
        if request.content_type and 'multipart/form-data' in request.content_type:
            # Form data request
            ipa_file = request.files.get('ipaFile')
            download_from_url = request.form.get('downloadFromUrl', 'false').lower() == 'true'
            bundle_id = request.form.get('bundleIdentifier')
            data = {
                'version': request.form.get('version'),
                'buildVersion': request.form.get('buildVersion'),
                'downloadURL': request.form.get('downloadURL', ''),
                'minOSVersion': request.form.get('minOSVersion', '')
            }
        else:
            # JSON request (backward compatibility)
            data = request.get_json() if request.is_json else {}
            bundle_id = data.get('bundleIdentifier')
            ipa_file = None
            download_from_url = False
        
        if not bundle_id:
            return jsonify({"success": False, "error": "Bundle identifier is required"}), 400
        
        if not data.get('version'):
            return jsonify({"success": False, "error": "Version is required"}), 400
        
        if not ipa_file and not data.get('downloadURL') and not download_from_url:
            return jsonify({"success": False, "error": "Either IPA file or download URL is required"}), 400
        
        success, message = source_manager.add_version(bundle_id, data, ipa_file=ipa_file if ipa_file and ipa_file.filename else None, download_from_url=download_from_url, base_url=base_url)

        if success:
            app_info = source_manager.get_app(bundle_id)
            app_name = app_info.get('name', bundle_id) if app_info else bundle_id
            size = app_info['versions'][0].get('size', 0) if app_info and app_info.get('versions') else 0
            notify("add_version", f"New version: {app_name} {data.get('version')} — {size} bytes\n{base_url}/source.json")
            return jsonify({"success": True, "message": message})
        else:
            return jsonify({"success": False, "error": message}), 400
            
    except Exception as e:
        logging.error(f"Error adding version: {str(e)}")
        return jsonify({"success": False, "error": str(e)}), 400

def _normalize_repo_project(raw):
    """Reduce a pasted repo URL or reference to 'Owner/Repo'."""
    p = (raw or "").strip()
    for prefix in ("https://", "http://"):
        if p.lower().startswith(prefix):
            p = p[len(prefix):]
    if p.lower().startswith("www."):
        p = p[4:]
    for host in ("github.com/", "gitlab.com/"):
        if p.lower().startswith(host):
            p = p[len(host):]
    p = p.strip("/")
    if p.endswith(".git"):
        p = p[:-4]
    return p.strip("/")

def _repo_owner(project):
    """First path segment of an owner/repo (or group/project) string."""
    return (project or "").strip("/").split("/")[0].strip()

def _clean_description(text, limit=800):
    """Trim release notes to a catalog-friendly description."""
    text = (text or "").strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def _decode_cgbi_png(data):
    """Reverse Apple's ``-iphone`` pngcrush CgBI transform back into a
    standard RGBA Pillow Image.

    CgBI PNGs store BGRA pixels with premultiplied alpha and a raw-deflate
    (no zlib header) IDAT stream. This undoes both, following the
    "pngdefry"/"iphone-png-normalizer" approach. Raises ``ValueError``, or
    lets the underlying zlib/struct error propagate, on anything that isn't
    a well-formed 8-bit RGBA CgBI PNG. Callers must catch and fall back.
    """
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")

    pos = 8
    length = len(data)
    has_cgbi = False
    ihdr = None
    idat = bytearray()
    while pos + 8 <= length:
        chunk_len = struct.unpack(">I", data[pos:pos + 4])[0]
        chunk_type = data[pos + 4:pos + 8]
        chunk_data = data[pos + 8:pos + 8 + chunk_len]
        if chunk_type == b"CgBI":
            has_cgbi = True
        elif chunk_type == b"IHDR":
            ihdr = chunk_data
        elif chunk_type == b"IDAT":
            idat += chunk_data
        elif chunk_type == b"IEND":
            break
        pos += 8 + chunk_len + 4  # data + CRC

    if not has_cgbi:
        raise ValueError("not a CgBI PNG")
    if not ihdr or len(ihdr) < 10:
        raise ValueError("missing/short IHDR")

    width, height, bit_depth, color_type = struct.unpack(">IIBB", ihdr[:10])
    if bit_depth != 8 or color_type != 6:
        raise ValueError(f"unsupported CgBI IHDR (bit_depth={bit_depth}, color_type={color_type})")
    # The pixel loops below are pure Python and run under the catalogue lock;
    # an attacker-declared 8192x8192 icon cost 76 s of CPU and 1.1 GB. Apple
    # icons are at most 1024x1024.
    if not (0 < width <= CGBI_MAX_SIDE and 0 < height <= CGBI_MAX_SIDE):
        raise ValueError(f"CgBI icon {width}x{height} exceeds {CGBI_MAX_SIDE}px")

    expected = (width * 4 + 1) * height
    raw = zlib.decompressobj(-zlib.MAX_WBITS).decompress(bytes(idat), expected + 1)

    bpp = 4
    stride = width * bpp
    if len(raw) < (stride + 1) * height:
        raise ValueError("truncated CgBI pixel data")

    out = bytearray(width * height * bpp)
    prev_row = bytearray(stride)
    read_pos = 0
    for y in range(height):
        filter_type = raw[read_pos]
        read_pos += 1
        row = bytearray(raw[read_pos:read_pos + stride])
        read_pos += stride

        if filter_type == 0:  # None
            pass
        elif filter_type == 1:  # Sub
            for x in range(bpp, stride):
                row[x] = (row[x] + row[x - bpp]) & 0xFF
        elif filter_type == 2:  # Up
            for x in range(stride):
                row[x] = (row[x] + prev_row[x]) & 0xFF
        elif filter_type == 3:  # Average
            for x in range(stride):
                a = row[x - bpp] if x >= bpp else 0
                b = prev_row[x]
                row[x] = (row[x] + ((a + b) >> 1)) & 0xFF
        elif filter_type == 4:  # Paeth
            for x in range(stride):
                a = row[x - bpp] if x >= bpp else 0
                b = prev_row[x]
                c = prev_row[x - bpp] if x >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                if pa <= pb and pa <= pc:
                    pred = a
                elif pb <= pc:
                    pred = b
                else:
                    pred = c
                row[x] = (row[x] + pred) & 0xFF
        else:
            raise ValueError(f"unsupported PNG filter type {filter_type}")

        row_offset = y * stride
        for x in range(0, stride, bpp):
            b, g, r, a = row[x], row[x + 1], row[x + 2], row[x + 3]
            if a == 0:
                rr = gg = bb = 0
            else:
                rr = min(255, (r * 255) // a)
                gg = min(255, (g * 255) // a)
                bb = min(255, (b * 255) // a)
            o = row_offset + x
            out[o] = rr
            out[o + 1] = gg
            out[o + 2] = bb
            out[o + 3] = a

        prev_row = row

    return Image.frombytes("RGBA", (width, height), bytes(out))


CGBI_MAX_SIDE = 1024
ICON_MAX_SIDE = 4096       # refuse to decode anything larger (decompression bomb)
ICON_STORED_SIDE = 512     # what is stored and served; matches the APK path


def _open_icon(raw):
    """Decode an untrusted icon image, refusing oversized dimensions before
    any pixel data is inflated (Image.open only reads the header)."""
    img = Image.open(io.BytesIO(raw))
    if img.size[0] > ICON_MAX_SIDE or img.size[1] > ICON_MAX_SIDE:
        raise ValueError(f"icon {img.size[0]}x{img.size[1]} is implausibly large")
    img.load()
    return img


def _save_temp_png(img):
    """Save a PIL Image as a standard PNG (at most ICON_STORED_SIDE square)
    to a new temp file and return its path."""
    if img.size[0] > ICON_STORED_SIDE or img.size[1] > ICON_STORED_SIDE:
        img = img.copy()
        img.thumbnail((ICON_STORED_SIDE, ICON_STORED_SIDE))
    fd, path = tempfile.mkstemp(dir=UPLOAD_FOLDER, suffix=".png")
    os.close(fd)
    img.save(path, format="PNG")
    return path


def _add_app_with_avatar_icon(new_app, fs, owner, base_url):
    """Create an app using the GitHub owner avatar as its icon. The avatar
    is cosmetic. If it cannot be fetched (404 for some org/renamed owners,
    rate limits, network), create the app without an icon, so the source
    icon is served in its place, instead of failing the whole import."""
    with_icon = dict(new_app, iconURL=f"https://github.com/{owner}.png")
    ok, message = source_manager.add_app_manual(
        with_icon, ipa_file=fs, download_icon_from_url=True, base_url=base_url)
    if ok or not str(message).startswith("Failed to download icon"):
        return ok, message
    logging.warning("import: owner avatar for %s unavailable; creating %s without an icon",
                    owner, new_app.get("bundleIdentifier"))
    fs.stream.seek(0)
    return source_manager.add_app_manual(dict(new_app, iconURL=""), ipa_file=fs, base_url=base_url)


_MAX_ICON_MEMBER_BYTES = 8 * 1024 * 1024


def _zip_read_capped(zf, name):
    """zf.read with a size cap. Icon candidates and Info.plist come from an
    untrusted archive and would otherwise be inflated whole (zip bomb)."""
    info = zf.getinfo(name)
    if info.file_size > _MAX_ICON_MEMBER_BYTES:
        raise ValueError(f"{name} is implausibly large")
    with zf.open(info) as handle:
        data = handle.read(_MAX_ICON_MEMBER_BYTES + 1)
    if len(data) > _MAX_ICON_MEMBER_BYTES:
        raise ValueError(f"{name} is implausibly large")
    return data


def _extract_ipa_icon(ipa_path):
    """Best-effort extraction of the app icon from an .ipa, normalized to a
    standard PNG. Returns a path to a new temporary PNG file (the caller
    must delete it) or ``None`` if no icon could be extracted. Never
    raises. Any failure yields ``None``, so the caller falls back.
    """
    try:
        with zipfile.ZipFile(ipa_path) as zf:
            names = zf.namelist()

            # 1. iTunesArtwork shortcut: a root-level, usually-standard PNG.
            for wanted in ("itunesartwork@2x", "itunesartwork.png", "itunesartwork"):
                for name in names:
                    if "/" not in name and name.lower() == wanted:
                        try:
                            return _save_temp_png(_open_icon(_zip_read_capped(zf, name)))
                        except Exception:
                            pass

            # 2. Find the .app directory inside Payload/.
            app_dirs = sorted({
                n.split("/", 2)[1] for n in names
                if n.startswith("Payload/") and n.count("/") >= 1
                and len(n.split("/", 2)) > 1 and n.split("/", 2)[1].endswith(".app")
            })
            if not app_dirs:
                return None
            app_prefix = f"Payload/{app_dirs[0]}/"

            # 3. Candidate icon base names from Info.plist.
            icon_bases = []
            info_plist_path = f"{app_prefix}Info.plist"
            if info_plist_path in names:
                try:
                    plist = plistlib.loads(_zip_read_capped(zf, info_plist_path))
                except Exception:
                    plist = {}
                primary = ((plist.get("CFBundleIcons") or {}).get("CFBundlePrimaryIcon") or {})
                files = primary.get("CFBundleIconFiles")
                if isinstance(files, list):
                    icon_bases.extend(b for b in files if isinstance(b, str))
                top_files = plist.get("CFBundleIconFiles")
                if isinstance(top_files, list):
                    icon_bases.extend(b for b in top_files if isinstance(b, str))
                top_file = plist.get("CFBundleIconFile")
                if isinstance(top_file, str) and top_file:
                    icon_bases.append(top_file)

            candidates = []
            seen = set()
            for base in icon_bases:
                base_noext = base[:-4] if base.lower().endswith(".png") else base
                pattern = f"{app_prefix}{base_noext}*.png"
                for name in names:
                    if name not in seen and fnmatch.fnmatch(name, pattern):
                        candidates.append(name)
                        seen.add(name)

            if not candidates:
                pattern = f"{app_prefix}AppIcon*.png"
                candidates = [n for n in names if fnmatch.fnmatch(n, pattern)]

            if not candidates:
                return None

            # 4. Pick the largest candidate (decoded pixel area, or a
            # declared/uncompressed-size proxy when it won't decode yet),
            # preferring @3x/@2x on ties.
            def scale_rank(name):
                lowered = name.lower()
                if "@3x" in lowered:
                    return 2
                if "@2x" in lowered:
                    return 1
                return 0

            best_name = None
            best_key = None
            for name in candidates:
                try:
                    raw = _zip_read_capped(zf, name)
                except Exception:
                    continue
                try:
                    probe = Image.open(io.BytesIO(raw))
                    size_measure = probe.size[0] * probe.size[1]
                except Exception:
                    try:
                        size_measure = zf.getinfo(name).file_size
                    except KeyError:
                        size_measure = len(raw)
                key = (size_measure, scale_rank(name))
                if best_key is None or key > best_key:
                    best_key = key
                    best_name = name

            if best_name is None:
                return None

            raw = _zip_read_capped(zf, best_name)

            # 5. A minority of IPAs ship standard (non-CgBI) PNGs here.
            try:
                return _save_temp_png(_open_icon(raw))
            except Exception:
                pass

            # 6. Otherwise treat it as CgBI and normalize it.
            try:
                img = _decode_cgbi_png(raw)
                return _save_temp_png(img)
            except Exception:
                return None
    except Exception:
        return None


def _inspect_apk(path):
    """Read identity and version out of an APK's binary AndroidManifest.

    Thin wrapper over scripts/apk_inspection.py (shared with the release
    importer). Returns the same dict and raises the same ValueError as
    before, so every existing caller is unaffected.
    """
    try:
        inspection = inspect_apk(path)
    except ApkInspectionError as e:
        raise ValueError(str(e))
    return {
        "package": inspection.package,
        "version_code": inspection.version_code,
        "version_name": inspection.version_name,
        "min_sdk": inspection.min_sdk,
        "target_sdk": inspection.target_sdk,
        "app_name": inspection.app_name,
        "debuggable": inspection.debuggable,
    }


def _apply_icon_to_existing(bundle_id, existing, ipa_path, *, provider, project,
                            icon_url_in="", base_url=None):
    """Best-effort: (re)apply an icon to an already-existing app during import.

    An explicit, user-supplied ``icon_url_in`` always wins. Otherwise detect an
    icon ONLY when the current one is missing or the placeholder, so a routine
    version import never replaces a good icon. The IPA's own icon comes first,
    then the GitHub owner avatar. Never raises, because a failed icon step must
    not fail the version import.
    """
    try:
        if icon_url_in:
            ok, msg = source_manager.update_app(
                bundle_id, {"iconURL": icon_url_in},
                download_icon_from_url=True, base_url=base_url)
            if not ok:
                logging.warning("import: icon URL update failed for %s: %s", bundle_id, msg)
            return
        cur_icon = (existing.get("iconURL") or "").strip()
        if cur_icon and cur_icon != SOURCE_ARTWORK_URL:
            return  # already has a real icon; leave it
        extracted_icon = _extract_ipa_icon(ipa_path)
        try:
            if extracted_icon:
                icon_fs = FileStorage(stream=open(extracted_icon, "rb"), filename="icon.png")
                source_manager.update_app(bundle_id, {}, icon_file=icon_fs, base_url=base_url)
            else:
                owner = _repo_owner(project) if provider == "github" else ""
                if owner:
                    source_manager.update_app(
                        bundle_id, {"iconURL": f"https://github.com/{owner}.png"},
                        download_icon_from_url=True, base_url=base_url)
        finally:
            if extracted_icon:
                try:
                    os.remove(extracted_icon)
                except OSError:
                    pass
    except Exception:
        logging.exception("import: applying icon to existing app %s failed", bundle_id)


# ---------------------------------------------------------------------------
# Import provenance: private, bounded operational history outside source.json.
# ---------------------------------------------------------------------------

_IMPORT_HISTORY_LOCK = threading.Lock()
_IMPORT_HISTORY_MAX = 200
_IMPORT_HISTORY_STRING_FIELDS = {
    "jobId", "provider", "project", "releaseId", "releaseTag", "assetId",
    "assetName", "bundleIdentifier", "artifactBundleIdentifier", "version",
    "buildVersion", "platform", "sha256", "message",
}


def _import_history_path():
    return os.path.join(DATA_DIR, "import-history.json")


def _clean_history_text(value, limit=256):
    if not isinstance(value, str):
        return None
    value = _redact_secret(value)
    value = ''.join(ch for ch in value if ch >= ' ' and ch != '\x7f').strip()
    return value[:limit] or None


def _normalize_import_record(raw, force_trigger=None):
    if not isinstance(raw, dict):
        raise ValueError("Import record must be an object")
    trigger = force_trigger or raw.get("trigger")
    if trigger not in ("one-off", "auto", "standalone"):
        raise ValueError("Invalid import trigger")
    status = raw.get("status")
    if status not in ("published", "skipped", "error"):
        raise ValueError("Invalid import status")
    stage = raw.get("stage")
    if stage not in ("selection", "download", "preflight", "publish"):
        raise ValueError("Invalid import stage")
    record = {
        "id": uuid.uuid4().hex,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "trigger": trigger,
        "status": status,
        "stage": stage,
    }
    duration = raw.get("durationMs")
    if isinstance(duration, int) and not isinstance(duration, bool) and 0 <= duration <= 604800000:
        record["durationMs"] = duration
    for key in _IMPORT_HISTORY_STRING_FIELDS:
        value = _clean_history_text(raw.get(key), 500 if key == "message" else 256)
        if value is not None:
            record[key] = value
    return record


def load_import_history():
    try:
        with open(_import_history_path(), 'r') as handle:
            data = json.load(handle)
        if not isinstance(data, dict) or data.get("schemaVersion") != 1 or not isinstance(data.get("records"), list):
            raise ValueError("unsupported import history schema")
        return data
    except FileNotFoundError:
        return {"schemaVersion": 1, "records": []}
    except Exception as exc:
        logging.warning("Could not load import history: %s", exc)
        return {"schemaVersion": 1, "records": []}


def append_import_record(raw, force_trigger=None):
    """Best-effort append; provenance can never determine import success."""
    try:
        record = _normalize_import_record(raw, force_trigger=force_trigger)
        with _IMPORT_HISTORY_LOCK:
            data = load_import_history()
            data["records"] = (data.get("records", []) + [record])[-_IMPORT_HISTORY_MAX:]
            path = _import_history_path()
            directory = os.path.dirname(path) or '.'
            os.makedirs(directory, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=directory, prefix='.import-history-', suffix='.tmp')
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, 'w') as handle:
                    json.dump(data, handle, indent=2)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, path)
                os.chmod(path, 0o600)
            finally:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
        return True
    except Exception:
        logging.exception("Failed to append import history")
        return False


def _candidate_history_fields(candidate):
    if candidate is None:
        return {}
    return {
        "provider": candidate.provider, "project": candidate.project,
        "releaseId": candidate.release_id, "releaseTag": candidate.release_tag,
        "assetId": candidate.asset_id, "assetName": candidate.asset_name,
    }


def _inspection_history_fields(inspection):
    if inspection is None:
        return {}
    return {
        "bundleIdentifier": inspection.bundle_identifier,
        "version": inspection.version, "buildVersion": inspection.build_version,
        "platform": inspection.platform,
    }


def _catalog_history_fields(catalog_id, inspection):
    """Provenance is looked up by catalog id (plan 090), so the record of a
    publish under an overridden catalog id carries that id as
    bundleIdentifier and keeps the IPA's own id as artifactBundleIdentifier.
    Spread it after _inspection_history_fields so it wins."""
    if inspection is None or not catalog_id or catalog_id == inspection.bundle_identifier:
        return {}
    return {"bundleIdentifier": catalog_id,
            "artifactBundleIdentifier": inspection.bundle_identifier}


# ---------------------------------------------------------------------------
# Auto-import (Plan 048). An app-managed job store and an in-process
# scheduler run the same release-ingest engine as /api/import-release above,
# on a schedule, without a host crontab or .env manifest.
# ---------------------------------------------------------------------------

_AUTO_IMPORT_WRITE_LOCK = threading.Lock()
_auto_import_run_lock = threading.Lock()
_auto_import_wake_event = threading.Event()

_AUTO_IMPORT_DEFAULT = {"enabled": False, "intervalHours": 6, "lastRunAt": None, "jobs": []}


def _auto_import_path():
    return os.path.join(DATA_DIR, "auto-import.json")


def load_auto_import():
    """Load the auto-import job store. Never raises. A missing or corrupt
    file returns the safe default, so GET /api/auto-import can never 500."""
    path = _auto_import_path()
    try:
        with open(path, 'r') as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return copy.deepcopy(_AUTO_IMPORT_DEFAULT)
        data = copy.deepcopy(_AUTO_IMPORT_DEFAULT)
        data.update(raw)
        if not isinstance(data.get('jobs'), list):
            data['jobs'] = []
        return data
    except FileNotFoundError:
        return copy.deepcopy(_AUTO_IMPORT_DEFAULT)
    except Exception as e:
        logging.error(f"Error loading auto-import store: {str(e)}")
        return copy.deepcopy(_AUTO_IMPORT_DEFAULT)


def _save_auto_import_unlocked(data):
    """Write the store while the caller owns _AUTO_IMPORT_WRITE_LOCK."""
    tmp_path = None
    try:
        path = _auto_import_path()
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".auto-import-", suffix=".json.tmp")
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        return True
    except Exception as e:
        logging.error(f"Error saving auto-import store: {str(e)}")
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return False


def save_auto_import(data):
    """Atomically replace the auto-import store."""
    with _AUTO_IMPORT_WRITE_LOCK:
        return _save_auto_import_unlocked(data)


def mutate_auto_import(fn):
    """Atomically load, mutate, and save the auto-import store."""
    with _AUTO_IMPORT_WRITE_LOCK:
        data = load_auto_import()
        result = fn(data)
        if not _save_auto_import_unlocked(data):
            raise OSError("Failed to save auto-import store")
        return result


def _validate_asset_match_mode(mode):
    """Accept only the exact strings 'glob' and 'regex'. Raises ValueError
    naming both valid values otherwise."""
    if mode not in ('glob', 'regex'):
        raise ValueError(f"assetMatchMode must be 'glob' or 'regex', got {mode!r}")
    return mode


def _validate_catalog_bundle_identifier(raw):
    """Normalize the optional catalogBundleIdentifier (plan 090). It names
    the catalog entry an imported IPA is published into when that should
    differ from the IPA's own CFBundleIdentifier. This is how the operator
    keeps patched builds that share an upstream bundle id as distinct
    catalog apps. The Telegram bot's `/add <bundleIdentifier> <version>`
    does the same, which is why check_ipa only warns about the mismatch.
    Returns None when unset; raises ValueError on a malformed value."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("catalogBundleIdentifier must be a string")
    value = raw.strip()
    if not value:
        return None
    if len(value) > 255 or not CATALOG_BUNDLE_ID_RE.match(value):
        raise ValueError(f"catalogBundleIdentifier {value!r} is not a valid bundle identifier")
    return value


def _validate_asset_pattern(field_name, pattern, mode):
    """Validate one assetGlob/assetExcludeGlob value at save time, never at
    run time inside the scheduler. In regex mode, reject patterns over
    release_ingest.ASSET_PATTERN_MAX_LENGTH characters, and report a bad
    pattern as ValueError, never a raw re.error. The length cap is a cheap
    guard against catastrophic backtracking. Python's `re` has no match
    timeout, so a pathological pattern would block the scheduler thread.
    These routes are admin-only via @requires_auth, so this is defence in
    depth rather than a boundary against untrusted input."""
    if mode != 'regex' or not pattern:
        return
    if len(pattern) > release_ingest.ASSET_PATTERN_MAX_LENGTH:
        raise ValueError(
            f"{field_name} pattern is too long "
            f"(max {release_ingest.ASSET_PATTERN_MAX_LENGTH} characters)"
        )
    try:
        re.compile(pattern)
    except re.error as e:
        raise ValueError(f"{field_name} is not a valid regular expression: {e}")


def _validate_auto_import_job(raw):
    """Normalize and validate one job dict from the API. Raises ValueError
    with a user-facing message on any problem. The rules match the engine's
    own manifest validation (see release_source_ingest.parse_manifest_dict)."""
    if not isinstance(raw, dict):
        raise ValueError("Job must be an object")

    job_id = (raw.get('id') or '').strip()
    if not job_id:
        raise ValueError("id is required")

    provider = (raw.get('provider') or '').strip().lower()
    if provider == 'telegram':
        if not TELEGRAM_CHANNEL_IMPORT:
            raise ValueError("Telegram channel import is turned off (TELEGRAM_CHANNEL_IMPORT)")
    elif provider not in ('github', 'gitlab'):
        raise ValueError("provider must be 'github', 'gitlab' or 'telegram'")

    telegram_fields = {}
    if provider == 'telegram':
        # The channel is resolved by the sidecar when the job is set up, so
        # validation stays offline: the job stores the numeric channel id
        # and keeps `project` only as the label shown in lists and history.
        telegram_fields = _validate_telegram_job_fields(raw)
        project = (raw.get('project') or '').strip()[:100] or f"c/{telegram_fields['channelId']}"
    else:
        project = _normalize_repo_project(raw.get('project') or '')
        if not project:
            raise ValueError("project is required")
        if provider == 'github' and not release_ingest._GITHUB_PROJECT_RE.match(project):
            raise ValueError("GitHub repository must be owner/repo, e.g. RyanYuuki/AnymeX")

    bundle_id = (raw.get('bundleIdentifier') or '').strip() or None
    package = (raw.get('package') or '').strip() or None
    if package is not None and not ANDROID_PACKAGE_RE.match(package):
        raise ValueError(f"package {package!r} is not a valid Android package name")
    # Neither identity field is required, because both are detected from the
    # artifact. The iOS path reads bundleIdentifier out of the IPA's
    # Info.plist (_run_auto_import_ios_candidate), and the Android path lets
    # android_repo.add_apk re-derive the package from the APK's manifest.
    # When set, they are assertions, and publish is refused if the artifact
    # disagrees. That is why they stay optional. catalogBundleIdentifier is
    # not an assertion but the catalog entry to publish the IPA into, so
    # bundleIdentifier still checks the IPA's own id while the version lands
    # under a different one.
    catalog_bundle_id = _validate_catalog_bundle_identifier(raw.get('catalogBundleIdentifier'))

    asset_glob = (raw.get('assetGlob') or '*.ipa').strip()
    if not asset_glob:
        raise ValueError("assetGlob is required")
    asset_exclude_raw = raw.get('assetExcludeGlob')
    if asset_exclude_raw is not None and not isinstance(asset_exclude_raw, str):
        raise ValueError("assetExcludeGlob must be a string")
    asset_exclude_glob = (asset_exclude_raw or '').strip() or None

    asset_match_mode = _validate_asset_match_mode(raw.get('assetMatchMode') or 'glob')
    _validate_asset_pattern('assetGlob', asset_glob, asset_match_mode)
    _validate_asset_pattern('assetExcludeGlob', asset_exclude_glob, asset_match_mode)

    hosts_in = raw.get('allowedDownloadHosts') or []
    if not isinstance(hosts_in, list):
        raise ValueError("allowedDownloadHosts must be a list of hostnames")
    hosts = [h.strip().lower() for h in hosts_in if isinstance(h, str) and h.strip()]
    if provider == 'telegram':
        hosts = []  # files come from the sidecar, never from a URL
    if provider == 'gitlab' and not hosts:
        raise ValueError("GitLab imports require at least one allowed download host")

    create_if_missing = bool(raw.get('createIfMissing'))
    name = (raw.get('name') or '').strip() or None
    developer_name = (raw.get('developerName') or '').strip() or None
    if create_if_missing and not (name and developer_name):
        raise ValueError("createIfMissing requires a name and developerName")

    return {
        "id": job_id,
        "provider": provider,
        "project": project,
        "bundleIdentifier": bundle_id,
        "catalogBundleIdentifier": catalog_bundle_id,
        "package": package,
        "assetGlob": asset_glob,
        "assetExcludeGlob": asset_exclude_glob,
        "assetMatchMode": asset_match_mode,
        "includePrereleases": bool(raw.get('includePrereleases')),
        "createIfMissing": create_if_missing,
        "name": name,
        "developerName": developer_name,
        "allowedDownloadHosts": hosts,
        "enabled": bool(raw.get('enabled', True)),
        **telegram_fields,
    }


def _validate_telegram_job_fields(raw):
    def whole(name, low, high, required=False, default=None):
        value = raw.get(name)
        if value is None or value == '':
            if required:
                raise ValueError(f"{name} is required for a Telegram job. Pick the channel again.")
            return default
        if isinstance(value, bool):
            raise ValueError(f"{name} must be a whole number")
        try:
            value = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"{name} must be a whole number")
        if not low <= value <= high:
            raise ValueError(f"{name} must be between {low} and {high}")
        return value

    return {
        "channelId": whole('channelId', 1, tg_source.CHANNEL_ID_MAX, required=True),
        "topicId": whole('topicId', 1, 2 ** 31 - 1),
        "scanLimit": whole('scanLimit', 1, tg_source.SCAN_LIMIT_MAX, default=tg_source.SCAN_LIMIT_DEFAULT),
    }


def _run_auto_import_ios_candidate(job_obj, job, base_url, session_req, tokens, candidate, run_started,
                                   download=None):
    """Download, validate, and publish one selected iOS candidate. Never
    raises. It always returns a per-platform result dict and appends its own
    import-history record. It behaves like the pre-084 single-candidate code
    path (selection now happens once, in the caller, for every platform the
    job has an identity for)."""
    tmp_path = None
    inspection = None
    digest = None
    stage = "download"
    result = None
    catalog_id = None
    try:
        fd, tmp_path = tempfile.mkstemp(dir=UPLOAD_FOLDER, suffix=".ipa")
        os.close(fd)
        # `download` lets a provider other than GitHub/GitLab (plan 092's
        # Telegram reader) supply the bytes; everything after it is shared.
        _downloaded, digest = (download or release_ingest.stream_download)(
            session_req, candidate, job_obj, tmp_path, tokens,
            release_ingest.DEFAULT_TIMEOUT, release_ingest.DEFAULT_MAX_BYTES,
        )
        stage = "preflight"
        inspection = release_ingest.inspect_ipa_metadata(
            tmp_path, candidate.asset_name, job_obj, candidate)
        bundle_id = inspection.bundle_identifier
        version = inspection.version
        # A configured bundleIdentifier is a check, as in the one-off import
        # and the cron importer: an upstream IPA claiming another app's ID
        # must not become a new version of that other app.
        if job_obj.bundle_identifier and bundle_id != job_obj.bundle_identifier:
            raise ValueError(f"IPA bundle id {bundle_id} does not match the job's bundleIdentifier "
                             f"({job_obj.bundle_identifier}); not published")
        # Publish into the job's catalog entry when it names one (plan 090).
        # bundle_id stays the IPA's own id, the one checked above.
        catalog_id = job.get('catalogBundleIdentifier') or bundle_id
        detected_name = inspection.name
        preflight = {
            "platform": inspection.platform,
            "bundleIdentifier": bundle_id,
            "name": detected_name,
            "version": version,
            "buildVersion": inspection.build_version,
            "minOSVersion": inspection.minimum_os_version,
            "deviceFamilies": list(inspection.device_families),
            "privacyKeys": sorted(inspection.privacy),
        }
        if catalog_id != bundle_id:
            preflight["catalogBundleIdentifier"] = catalog_id

        existing = source_manager.get_app(catalog_id)
        already_present = bool(existing) and any(
            isinstance(v, dict) and v.get('version') == version for v in existing.get('versions', [])
        )
        if already_present:
            result = {"status": "skipped", "version": version, "preflight": preflight}
        else:
            stage = "publish"
            ok = False
            message = ""
            fs = FileStorage(stream=open(tmp_path, "rb"), filename=f"{secure_filename(version)}.ipa")
            if existing:
                ok, message = source_manager.add_version(
                    catalog_id, {
                        "version": version,
                        "buildVersion": inspection.build_version,
                        "minOSVersion": inspection.minimum_os_version,
                    }, ipa_file=fs, base_url=base_url)
                if ok:
                    _apply_icon_to_existing(
                        catalog_id, existing, tmp_path,
                        provider=job_obj.provider, project=job_obj.project,
                        icon_url_in="", base_url=base_url,
                    )
            elif job_obj.create_if_missing:
                new_name = job_obj.name or detected_name or catalog_id
                new_developer = job_obj.developer_name or _repo_owner(job_obj.project) or "Unknown"
                new_app = {"name": new_name, "bundleIdentifier": catalog_id,
                           "developerName": new_developer, "version": version,
                           "buildVersion": inspection.build_version,
                           "minOSVersion": inspection.minimum_os_version}
                if inspection.privacy:
                    new_app["appPermissions"] = {
                        "entitlements": [], "privacy": inspection.privacy,
                    }
                description = _clean_description(getattr(candidate, "release_body", ""))
                if description:
                    new_app["localizedDescription"] = description
                extracted_icon = _extract_ipa_icon(tmp_path)
                try:
                    if extracted_icon:
                        icon_fs = FileStorage(stream=open(extracted_icon, "rb"), filename="icon.png")
                        ok, message = source_manager.add_app_manual(
                            new_app, ipa_file=fs, icon_file=icon_fs, base_url=base_url)
                    else:
                        # Fall back to the GitHub owner avatar, as import-release
                        # does. GitLab avatars need an extra API call, so GitLab
                        # auto-imports go without an icon here.
                        owner = _repo_owner(job_obj.project) if job_obj.provider == "github" else ""
                        if owner:
                            ok, message = _add_app_with_avatar_icon(new_app, fs, owner, base_url)
                        else:
                            ok, message = source_manager.add_app_manual(new_app, ipa_file=fs, base_url=base_url)
                finally:
                    if extracted_icon:
                        try:
                            os.remove(extracted_icon)
                        except OSError:
                            pass
            else:
                message = (f"App {catalog_id} is not in the catalog. Tick 'create if missing' "
                           "with a name + developer to add it.")

            if ok:
                notify("add_version",
                       f"Auto-imported {catalog_id} {version} from {job_obj.provider}:{job_obj.project}\n{base_url}/source.json")
                result = {"status": "published", "version": version, "preflight": preflight}
            else:
                result = {"status": "error", "message": message}
    except Exception as e:
        result = {"status": "error", "message": str(e), "stage": stage}
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    history = {
        "trigger": "auto", "jobId": job.get('id'),
        "status": result.get("status") if result and result.get("status") in ("published", "skipped") else "error",
        "stage": stage,
        "durationMs": int((time.monotonic() - run_started) * 1000),
        "message": result.get("message") if result else None,
        **_candidate_history_fields(candidate),
        **_inspection_history_fields(inspection),
        **_catalog_history_fields(catalog_id, inspection),
    }
    if digest:
        history["sha256"] = digest
    append_import_record(history)
    return result


def _run_auto_import_android_candidate(job_obj, job, session_req, tokens, candidate, run_started,
                                       download=None):
    """Download, validate, and publish one selected Android candidate through
    the same in-process android_repo.add_apk pair /api/android/add-apk uses,
    never a second HTTP hop through that route. Never raises. It always
    returns a per-platform result dict and appends its own import-history
    record. add_apk reporting this versionCode as already present is an
    idempotent skip, not a failure. It never notifies twice. add_apk's own
    metadata seeding runs, but this function, not the route, is the only
    place that calls `notify`, so one artifact gives one notification."""
    tmp_path = None
    inspection = None
    digest = None
    stage = "download"
    result = None
    try:
        fd, tmp_path = tempfile.mkstemp(dir=UPLOAD_FOLDER, suffix=".apk")
        os.close(fd)
        # `download` lets a provider other than GitHub/GitLab (plan 092's
        # Telegram reader) supply the bytes; everything after it is shared.
        _downloaded, digest = (download or release_ingest.stream_download)(
            session_req, candidate, job_obj, tmp_path, tokens,
            release_ingest.DEFAULT_TIMEOUT, release_ingest.DEFAULT_MAX_BYTES,
        )
        stage = "preflight"
        inspection = release_ingest.inspect_apk_metadata(
            tmp_path, candidate.asset_name, job_obj, candidate)
        preflight = {
            "platform": "android",
            "package": inspection.package,
            "versionCode": inspection.version_code,
            "versionName": inspection.version_name,
            "minSdk": inspection.min_sdk,
            "targetSdk": inspection.target_sdk,
            "appName": inspection.app_name,
        }
        stage = "publish"
        # android_repo.add_apk re-derives identity from the file itself (it
        # cannot accept a pre-computed ApkInspection). The extra pyaxmlparser
        # pass is the cost of reusing the exact route helper rather than
        # re-implementing the move-into-place and idempotency logic here.
        added, info = android_repo.add_apk(tmp_path, expected_package=job_obj.package)
        if not added:
            result = {
                "status": "skipped", "package": info["package"],
                "versionCode": info["version_code"], "versionName": info["version_name"],
                "preflight": preflight,
            }
        else:
            # Metadata (Name/Summary/...) is not part of a watcher job today.
            # android_repo.add_apk already seeds a default Name for a new
            # package, matching /api/android/add-apk's own
            # `if fields: write_metadata(...)`, which empty fields skip.
            notify("android_add_apk",
                   f"Auto-imported Android APK {info['package']} {info['version_name']} "
                   f"from {job_obj.provider}:{job_obj.project}")
            result = {
                "status": "published", "package": info["package"],
                "versionCode": info["version_code"], "versionName": info["version_name"],
                "preflight": preflight,
            }
    except Exception as e:
        result = {"status": "error", "message": str(e), "stage": stage}
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    history = {
        "trigger": "auto", "jobId": job.get('id'),
        "status": result.get("status") if result and result.get("status") in ("published", "skipped") else "error",
        "stage": stage,
        "platform": "android",
        "durationMs": int((time.monotonic() - run_started) * 1000),
        "message": result.get("message") if result else None,
        **_candidate_history_fields(candidate),
    }
    if result and result.get("package"):
        history["bundleIdentifier"] = result["package"]
    if result and result.get("versionName"):
        history["version"] = result["versionName"]
    if digest:
        history["sha256"] = digest
    append_import_record(history)
    return result


def _summarize_auto_import_platforms(platforms):
    """`platforms` is {"ios": result, "android": result} for whichever
    platforms select_candidate found a match for. Each has already run and
    appended its own import-history record. Returns the dict stored as the
    job's lastResult.

    It always carries the full per-platform breakdown under "platforms", so
    a skip or error on one platform can never hide a publish on the other.
    When exactly one platform matched, the legacy top-level
    status/version/message/preflight keys are also set, in the
    pre-084 shape. That covers every job stored before this plan and any new
    job that stays single-platform. Keys are only added, never removed, so
    existing callers reading result["status"] / result["version"] are
    unaffected."""
    if not platforms:
        return {"status": "error", "message": "No matching release asset found", "platforms": {}}
    if len(platforms) == 1:
        ((_, only),) = platforms.items()
        legacy = dict(only)
        legacy["platforms"] = platforms
        return legacy

    statuses = {r.get("status") for r in platforms.values()}
    if "published" in statuses:
        overall = "published"
    elif "error" in statuses:
        overall = "error"
    else:
        overall = "skipped"
    messages = [
        f"{platform}: {r.get('message')}" for platform, r in platforms.items()
        if r.get("status") == "error" and r.get("message")
    ]
    return {
        "status": overall,
        "message": "; ".join(messages) or None,
        "platforms": platforms,
    }


def _run_auto_import_job(job, base_url, session_req, tokens):
    """Run one auto-import job end to end for every platform it has an
    identity for (select, download, extract, publish), reusing the same
    release_ingest and source_manager/android_repo calls the
    /api/import-release route above uses. Never raises. It always returns a
    result dict (see `_summarize_auto_import_platforms`) and persists it
    onto the stored job's lastRunAt/lastResult.

    plan 083's `select_candidate` returns at most one candidate per
    platform. Each is downloaded, validated, and published on its own
    (`_run_auto_import_ios_candidate` / `_run_auto_import_android_candidate`),
    so one platform's failure or skip never blocks or hides the other."""
    run_started = time.monotonic()
    job_obj = release_ingest.Job(
        id=job.get('id') or '',
        provider=job.get('provider') or '',
        project=job.get('project') or '',
        bundle_identifier=job.get('bundleIdentifier') or None,
        package=job.get('package') or None,
        asset_glob=job.get('assetGlob') or "*.ipa",
        asset_exclude_glob=job.get('assetExcludeGlob') or None,
        asset_match_mode=job.get('assetMatchMode') or "glob",
        include_prereleases=bool(job.get('includePrereleases')),
        create_if_missing=bool(job.get('createIfMissing')),
        allowed_download_hosts=frozenset(
            h.strip().lower() for h in (job.get('allowedDownloadHosts') or []) if h.strip()
        ),
        name=job.get('name') or None,
        developer_name=job.get('developerName') or None,
    )

    if (job.get('provider') or '') == 'telegram':
        return _run_telegram_import_job(job, job_obj, base_url, session_req, tokens, run_started)

    try:
        candidates = release_ingest.select_candidate(job_obj, session_req, tokens, timeout=30)
    except Exception as e:
        result = {"status": "error", "message": str(e), "platforms": {}}
        append_import_record({
            "trigger": "auto", "jobId": job.get('id'),
            "status": "error", "stage": "selection",
            "durationMs": int((time.monotonic() - run_started) * 1000),
            "message": str(e),
        })
        _persist_auto_import_job_result(job, result)
        return result

    platforms = {}
    for candidate in candidates or []:
        if candidate.platform == "ios":
            platforms["ios"] = _run_auto_import_ios_candidate(
                job_obj, job, base_url, session_req, tokens, candidate, run_started)
        elif candidate.platform == "android":
            platforms["android"] = _run_auto_import_android_candidate(
                job_obj, job, session_req, tokens, candidate, run_started)

    result = _summarize_auto_import_platforms(platforms)
    _persist_auto_import_job_result(job, result)
    return result


def _telegram_reader():
    return tg_source.ReaderClient(TELEGRAM_READER_URL, TELEGRAM_READER_TOKEN)


def _telegram_outcome(result):
    """How a handled document is remembered, or None to try it again next
    run. A file the inspector refused stays refused, so a broken 300 MB post
    is not downloaded every few hours; a network or storage failure is
    retried."""
    status = (result or {}).get("status")
    if status in ("published", "skipped"):
        return status
    if status == "error" and result.get("stage") == "preflight":
        return "rejected"
    return None


def _persist_telegram_state(job, state):
    def stamp(data):
        for stored in data.get('jobs', []):
            if stored.get('id') == job.get('id') and stored.get('channelId') == job.get('channelId'):
                stored['telegram'] = state
                break
    try:
        mutate_auto_import(stamp)
    except Exception:
        logging.exception("Failed to persist Telegram state for job %s", job.get('id'))


def _run_telegram_import_job(job, job_obj, base_url, session_req, tokens, run_started):
    """Plan 092: one auto-import run of a Telegram channel job.

    The sidecar lists the channel's recent documents; select_candidates
    picks the newest match per platform; the shared iOS and Android runners
    then download (from the sidecar), inspect and publish exactly as for a
    GitHub asset. Identity and version still come from the binary."""
    def fail(message):
        result = {"status": "error", "message": message, "platforms": {}}
        append_import_record({
            "trigger": "auto", "jobId": job.get('id'), "provider": "telegram",
            "project": job.get('project'), "status": "error", "stage": "selection",
            "durationMs": int((time.monotonic() - run_started) * 1000), "message": message,
        })
        _persist_auto_import_job_result(job, result)
        return result

    if not TELEGRAM_CHANNEL_IMPORT:
        return fail("Telegram channel import is turned off (TELEGRAM_CHANNEL_IMPORT)")
    reader = _telegram_reader()
    channel_id = job.get('channelId')
    try:
        listing = reader.documents(channel_id, job.get('topicId'),
                                   job.get('scanLimit') or tg_source.SCAN_LIMIT_DEFAULT)
    except tg_source.ReaderError as e:
        return fail(str(e))
    channel = listing.get('channel') or {}
    if channel.get('noforwards'):
        # The owner has said the files are not to be passed on, and Feather
        # republishes them on public routes.
        return fail(f"{channel.get('title') or job.get('project')} has content protection on, "
                    "so Feather does not import its files.")

    documents = listing.get('documents') or []
    max_bytes = release_ingest.DEFAULT_MAX_BYTES
    state = job.get('telegram') or {}
    candidates, oversize = tg_source.select_candidates(job_obj, documents, state.get('seen'), max_bytes)
    platforms = {}

    for candidate in oversize:
        message = (f"{candidate.asset_name} is {candidate.declared_size} bytes, over the "
                   f"{max_bytes}-byte limit, so it was not downloaded")
        append_import_record({
            "trigger": "auto", "jobId": job.get('id'), "status": "error", "stage": "download",
            "durationMs": int((time.monotonic() - run_started) * 1000), "message": message,
            **_candidate_history_fields(candidate),
        })
        platforms[candidate.platform] = {"status": "error", "message": message}
        state = tg_source.record_seen(state, candidate, "rejected")

    def download(_session, candidate, _job, dest_path, _tokens, timeout, limit, progress_cb=None):
        return reader.download(channel_id, candidate, dest_path, limit, timeout)

    for candidate in candidates:
        if candidate.platform == "ios":
            outcome = _run_auto_import_ios_candidate(
                job_obj, job, base_url, session_req, tokens, candidate, run_started, download=download)
        else:
            outcome = _run_auto_import_android_candidate(
                job_obj, job, session_req, tokens, candidate, run_started, download=download)
        platforms[candidate.platform] = outcome
        remembered = _telegram_outcome(outcome)
        if remembered:
            state = tg_source.record_seen(state, candidate, remembered)
        if remembered in ("published", "skipped"):
            # Which app this job feeds, read from the binary. A later run
            # with nothing new has no per-platform result, and the Apps tab
            # still needs to match the job to its app.
            preflight = outcome.get("preflight") or {}
            app_id = (preflight.get("catalogBundleIdentifier") or preflight.get("bundleIdentifier")
                      if candidate.platform == "ios" else outcome.get("package") or preflight.get("package"))
            if app_id:
                state = dict(state, ids=dict(state.get("ids") or {}, **{candidate.platform: app_id}))

    _persist_telegram_state(job, state)
    if platforms:
        result = _summarize_auto_import_platforms(platforms)
    elif tg_source.has_match(job_obj, documents):
        result = {"status": "skipped", "message": "No new file since the last run", "platforms": {}}
    else:
        result = {"status": "error", "platforms": {},
                  "message": f"None of the last {len(documents)} files in the channel matches {job_obj.asset_glob}"}
    _persist_auto_import_job_result(job, result)
    return result


def _persist_auto_import_job_result(job, result):
    """Persist lastRunAt/lastResult onto the stored job. Best effort. Never
    raises, matching `_run_auto_import_job`'s own contract."""
    try:
        def stamp_job(data):
            now = datetime.now(timezone.utc).isoformat()
            for stored in data.get('jobs', []):
                if stored.get('id') == job.get('id'):
                    stored['lastRunAt'] = now
                    stored['lastResult'] = result
                    break

        mutate_auto_import(stamp_job)
    except Exception:
        logging.exception("Failed to persist auto-import job result for %s", job.get('id'))


def _run_all_enabled_jobs(base_url):
    """Run every enabled job once, isolated (one job's failure never stops
    the others), then stamp the top-level lastRunAt."""
    data = load_auto_import()
    jobs = [j for j in data.get('jobs', []) if j.get('enabled', True)]
    session_req = requests.Session()
    tokens = {"github": _env("GITHUB_TOKEN"), "gitlab": _env("GITLAB_TOKEN")}
    results = {}
    for job in jobs:
        try:
            results[job.get('id')] = _run_auto_import_job(job, base_url, session_req, tokens)
        except Exception as e:
            # _run_auto_import_job already catches internally, but guard the
            # loop itself too so one pathological job can never abort the batch.
            results[job.get('id')] = {"status": "error", "message": str(e)}

    mutate_auto_import(
        lambda data: data.__setitem__('lastRunAt', datetime.now(timezone.utc).isoformat())
    )
    return results


def _auto_import_due(data, now):
    """Return whether an enabled schedule is due at aware UTC `now`."""
    if not data.get('enabled'):
        return False
    interval_hours = data.get('intervalHours') or 6
    last_run_at = data.get('lastRunAt')
    if not last_run_at:
        return True
    try:
        last_dt = datetime.fromisoformat(last_run_at)
    except (TypeError, ValueError):
        return True
    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=timezone.utc)
    return (now - last_dt).total_seconds() >= interval_hours * 3600


def _auto_import_scheduler_cycle():
    """Run one scheduler decision cycle and return its polling interval."""
    data = load_auto_import()
    interval_hours = data.get('intervalHours') or 6
    if not _auto_import_due(data, datetime.now(timezone.utc)):
        return interval_hours
    if not _auto_import_run_lock.acquire(blocking=False):
        return interval_hours
    try:
        base_url = _safe_base_url()
        if base_url is None:
            logging.warning(
                "auto-import scheduler: PUBLIC_BASE_URL is not set and there is no "
                "request context to derive a base URL from -- skipping this cycle. "
                "Set PUBLIC_BASE_URL to enable scheduled imports."
            )
        else:
            _run_all_enabled_jobs(base_url)
    finally:
        _auto_import_run_lock.release()
    return interval_hours


def _auto_import_scheduler_loop(stop_event):
    """Daemon loop. Each cycle runs enabled jobs if intervalHours has
    elapsed since lastRunAt (or lastRunAt is unset), then waits up to a
    short poll interval so config changes (POST /api/auto-import/config)
    take effect soon. That route also sets _auto_import_wake_event to wake
    this loop early. Started ONLY from `__main__` at the bottom of this
    file; see _start_auto_import_scheduler."""
    while not stop_event.is_set():
        interval_hours = 6
        try:
            interval_hours = _auto_import_scheduler_cycle()
        except Exception:
            logging.exception("auto-import scheduler cycle failed")

        wait_s = min(max(interval_hours, 1) * 3600, 300)
        _auto_import_wake_event.wait(timeout=wait_s)
        _auto_import_wake_event.clear()


def _start_auto_import_scheduler():
    """Start the auto-import scheduler daemon thread. Call ONLY from
    `__main__`, never at module import time. The test suite imports this
    module and would otherwise spawn a background thread on every test run."""
    stop_event = threading.Event()
    thread = threading.Thread(
        target=_auto_import_scheduler_loop, args=(stop_event,),
        daemon=True, name="auto-import-scheduler",
    )
    thread.start()
    return thread, stop_event


def _stream_download_with_progress(session_req, candidate, job, tmp_path, tokens):
    """Run release_ingest.stream_download in a worker thread while yielding
    live progress, so a generator-based SSE route can `for kind, a, b in
    ...: yield event(...)` without duplicating the queue/thread code per
    platform. Yields ("downloading", downloaded, total) while in flight,
    then exactly one of ("ok", downloaded, sha256_hex) or ("err", message,
    None) and stops."""
    import queue
    q = queue.Queue()

    def cb(total, declared):
        q.put(("downloading", total, declared))

    def worker():
        try:
            downloaded_result = release_ingest.stream_download(
                session_req, candidate, job, tmp_path, tokens,
                release_ingest.DEFAULT_TIMEOUT, release_ingest.DEFAULT_MAX_BYTES,
                progress_cb=cb,
            )
            q.put(("ok", downloaded_result[0], downloaded_result[1]))
        except Exception as e:
            q.put(("err", str(e), None))

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    try:
        while True:
            kind, a, b = q.get()
            if kind == "downloading":
                yield ("downloading", a, b)
            else:
                yield (kind, a, b)
                return
    finally:
        t.join()


def _release_job_from_payload(payload, job_id="ui-import"):
    """Normalize the provider/selector fields shared by inspect and import."""
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object")
    provider = (payload.get('provider') or '').strip().lower()
    project = _normalize_repo_project(payload.get('project') or '')
    if provider not in ('github', 'gitlab'):
        raise ValueError("Provider must be github or gitlab")
    if not project:
        raise ValueError("Repository is required")
    if provider == 'github' and not release_ingest._GITHUB_PROJECT_RE.match(project):
        raise ValueError("GitHub repository must be owner/repo, e.g. RyanYuuki/AnymeX")

    package_raw = payload.get('package')
    package = (package_raw or '').strip() or None
    if package is not None and not ANDROID_PACKAGE_RE.match(package):
        raise ValueError(f"package {package!r} is not a valid Android package name")

    asset_glob_raw = payload.get('assetGlob', '*.ipa')
    if not isinstance(asset_glob_raw, str) or not asset_glob_raw.strip():
        raise ValueError("Asset glob is required")
    exclude_raw = payload.get('assetExcludeGlob')
    if exclude_raw is not None and not isinstance(exclude_raw, str):
        raise ValueError("Asset exclude glob must be a string")
    asset_match_mode = _validate_asset_match_mode(payload.get('assetMatchMode') or 'glob')
    _validate_asset_pattern('assetGlob', asset_glob_raw.strip(), asset_match_mode)
    _validate_asset_pattern(
        'assetExcludeGlob', (exclude_raw or '').strip() or None, asset_match_mode
    )
    hosts_in = payload.get('allowedDownloadHosts') or []
    if not isinstance(hosts_in, list) or any(not isinstance(h, str) for h in hosts_in):
        raise ValueError("Allowed download hosts must be a list of hostnames")
    allowed = frozenset(h.strip().lower() for h in hosts_in if h.strip())
    for host in allowed:
        release_ingest._validate_download_host(job_id, host)
    if provider == 'gitlab' and not allowed:
        raise ValueError("GitLab imports require at least one allowed download host")

    return release_ingest.Job(
        id=job_id,
        provider=provider,
        project=project,
        bundle_identifier=(payload.get('bundleIdentifier') or '').strip(),
        package=package,
        asset_glob=asset_glob_raw.strip(),
        asset_exclude_glob=(exclude_raw or '').strip() or None,
        asset_match_mode=asset_match_mode,
        include_prereleases=bool(payload.get('includePrereleases')),
        create_if_missing=bool(payload.get('createIfMissing')),
        allowed_download_hosts=allowed,
        name=(payload.get('name') or '').strip() or None,
        developer_name=(payload.get('developerName') or '').strip() or None,
    )


@app.route('/api/import-release/inspect', methods=['POST'])
@requires_auth
def inspect_import_release():
    payload = request.get_json(silent=True) or {}
    try:
        job = _release_job_from_payload(payload, job_id="ui-inspect")
        tokens = {
            "github": _env("GITHUB_TOKEN"),
            "gitlab": _env("GITLAB_TOKEN"),
        }
        releases = release_ingest.inspect_release_assets(
            job, requests.Session(), tokens, timeout=30, limit=5
        )
        # Label each asset's inferred platform for the UI. inspect_release_assets
        # itself doesn't (plan 083 scope), so tag it here with the engine's own
        # extension-inference helper rather than re-implementing it.
        for release in releases:
            for asset in release.get("assets") or []:
                asset["platform"] = release_ingest._platform_for_asset(asset.get("name"))
        return jsonify({"releases": releases})
    except (ValueError, release_ingest.ConfigError, release_ingest.ProviderError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        logging.exception("import-release inspection failed")
        return jsonify({"error": "Asset inspection failed"}), 500


@app.route('/api/import-release', methods=['POST'])
@requires_auth
def import_release():
    payload = request.get_json(silent=True) or {}

    def text(key, default=''):
        # A non-string (list, number, object) is treated as absent so the
        # validation below rejects it, instead of .strip() raising a 500.
        value = payload.get(key)
        return value.strip() if isinstance(value, str) else default

    provider = text('provider').lower()
    project = _normalize_repo_project(text('project'))
    bundle_id_in = text('bundleIdentifier')
    asset_glob = text('assetGlob') or '*.ipa'
    asset_exclude_glob = payload.get('assetExcludeGlob')
    include_pre = bool(payload.get('includePrereleases'))
    create_if_missing = bool(payload.get('createIfMissing'))
    name_in = text('name')
    developer_in = text('developerName')
    icon_url_in = text('iconURL')
    hosts_in = payload.get('allowedDownloadHosts') or []
    base_url = resolve_base_url()
    started = time.monotonic()

    def event(**kw):
        return json.dumps(kw) + "\n"

    def handle_ios(job, candidate, session_req, tokens, catalog_in=None):
        """Download, validate, and publish one selected iOS candidate as SSE
        events. It behaves like the pre-084 single-candidate code path.
        Every event carries a new "platform" field, but no existing field
        is renamed, so templates/index.html's preflight/done handlers still
        find the fields they read. Appends its own
        import-history record. `catalog_in` (plan 090) names the catalog
        entry to publish into instead of the IPA's own bundle id; the
        preflight event still reports the IPA's id."""
        tmp_path = None
        inspection = None
        digest = None
        history_stage = "download"
        history_status = "error"
        history_message = None
        catalog_id = None
        try:
            yield event(stage="resolved", platform="ios", asset=candidate.asset_name,
                        release=candidate.release_tag or candidate.release_id, size=candidate.declared_size)
            fd, tmp_path = tempfile.mkstemp(dir=UPLOAD_FOLDER, suffix=".ipa")
            os.close(fd)
            for kind, a, b in _stream_download_with_progress(session_req, candidate, job, tmp_path, tokens):
                if kind == "downloading":
                    pct = int(a * 100 / b) if b else None
                    yield event(stage="downloading", platform="ios", downloaded=a, total=b, pct=pct)
                elif kind == "ok":
                    digest = b
                else:
                    history_message = a
                    yield event(stage="error", platform="ios", error=a)
                    return
            yield event(stage="validating", platform="ios")
            history_stage = "preflight"
            inspection = release_ingest.inspect_ipa_metadata(
                tmp_path, candidate.asset_name, job, candidate)
            bundle_id = inspection.bundle_identifier
            version = inspection.version
            detected_name = inspection.name
            if bundle_id_in and bundle_id != bundle_id_in:
                yield event(stage="error", platform="ios",
                            error=f"IPA bundle id {bundle_id} does not match the id you entered ({bundle_id_in})")
                history_message = "IPA bundle identifier did not match the configured value"
                return
            catalog_id = catalog_in or bundle_id
            overridden = {"catalogBundleIdentifier": catalog_id} if catalog_id != bundle_id else {}
            yield event(
                stage="preflight",
                platform=inspection.platform,
                bundleIdentifier=bundle_id,
                name=detected_name,
                version=version,
                buildVersion=inspection.build_version,
                minOSVersion=inspection.minimum_os_version,
                deviceFamilies=list(inspection.device_families),
                privacyKeys=sorted(inspection.privacy),
                **overridden,
            )
            yield event(stage="publishing", platform="ios")
            history_stage = "publish"
            existing = source_manager.get_app(catalog_id)
            if existing and any(isinstance(v, dict) and v.get("version") == version
                                for v in existing.get("versions", [])):
                # Same rule as auto-import. Nothing is stored, so there is no
                # "Imported" notification and no 'published' record; otherwise
                # provenance would credit this download for the binary already served.
                history_status = "skipped"
                history_message = f"Version {version} already present"
                yield event(stage="done", platform="ios", success=True, skipped=True,
                            message=f"{catalog_id} {version} is already published; nothing to import",
                            bundleIdentifier=catalog_id, version=version)
                return
            fs = FileStorage(stream=open(tmp_path, "rb"), filename=f"{secure_filename(version)}.ipa")
            if existing:
                ok, message = source_manager.add_version(catalog_id, {
                    "version": version,
                    "buildVersion": inspection.build_version,
                    "minOSVersion": inspection.minimum_os_version,
                }, ipa_file=fs, base_url=base_url)
                if ok:
                    _apply_icon_to_existing(
                        catalog_id, existing, tmp_path,
                        provider=provider, project=project,
                        icon_url_in=icon_url_in, base_url=base_url,
                    )
            elif create_if_missing:
                new_name = name_in or detected_name or catalog_id
                new_developer = developer_in or _repo_owner(project) or "Unknown"
                new_app = {"name": new_name, "bundleIdentifier": catalog_id,
                           "developerName": new_developer, "version": version,
                           "buildVersion": inspection.build_version,
                           "minOSVersion": inspection.minimum_os_version}
                if inspection.privacy:
                    new_app["appPermissions"] = {
                        "entitlements": [], "privacy": inspection.privacy,
                    }
                description = _clean_description(getattr(candidate, "release_body", ""))
                if description:
                    new_app["localizedDescription"] = description
                extracted_icon = None
                if not icon_url_in:
                    extracted_icon = _extract_ipa_icon(tmp_path)
                try:
                    if icon_url_in:
                        new_app["iconURL"] = icon_url_in
                        ok, message = source_manager.add_app_manual(
                            new_app, ipa_file=fs, download_icon_from_url=True, base_url=base_url)
                    elif extracted_icon:
                        icon_fs = FileStorage(stream=open(extracted_icon, "rb"), filename="icon.png")
                        ok, message = source_manager.add_app_manual(
                            new_app, ipa_file=fs, icon_file=icon_fs, base_url=base_url)
                    else:
                        # Fall back to the GitHub owner avatar. GitLab avatars need
                        # an extra API call, so GitLab imports go without an icon here.
                        owner = _repo_owner(project) if provider == "github" else ""
                        if owner:
                            ok, message = _add_app_with_avatar_icon(new_app, fs, owner, base_url)
                        else:
                            ok, message = source_manager.add_app_manual(new_app, ipa_file=fs, base_url=base_url)
                finally:
                    if extracted_icon:
                        try:
                            os.remove(extracted_icon)
                        except OSError:
                            pass
            else:
                yield event(stage="error", platform="ios",
                            error=f"App {catalog_id} is not in the catalog. Tick 'create if missing' with a name + developer to add it.")
                return
            if ok and ALREADY_PRESENT in message:
                history_status = "skipped"          # a concurrent import stored it first
                yield event(stage="done", platform="ios", success=True, skipped=True, message=message,
                            bundleIdentifier=catalog_id, version=version)
            elif ok:
                notify("add_version", f"Imported {catalog_id} {version} from {provider}:{project}\n{base_url}/source.json")
                history_status = "published"
                yield event(stage="done", platform="ios", success=True, message=message, bundleIdentifier=catalog_id, version=version)
            else:
                history_message = message
                yield event(stage="error", platform="ios", error=message)
        except (ValueError, release_ingest.ProviderError, release_ingest.ValidationError, release_ingest.ConfigError) as e:
            history_message = str(e)
            yield event(stage="error", platform="ios", error=str(e))
        except Exception:
            logging.exception("import-release (ios) failed")
            history_message = "Import failed"
            yield event(stage="error", platform="ios", error="Import failed")
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            history = {
                "trigger": "one-off", "status": history_status,
                "stage": history_stage,
                "durationMs": int((time.monotonic() - started) * 1000),
                "provider": provider, "project": project,
                "message": history_message,
                **_candidate_history_fields(candidate),
                **_inspection_history_fields(inspection),
                **_catalog_history_fields(catalog_id, inspection),
            }
            if digest:
                history["sha256"] = digest
            append_import_record(history)

    def handle_android(job, candidate, session_req, tokens):
        """Download, validate, and publish one selected Android candidate as
        SSE events tagged platform="android". It reuses the bundleIdentifier/
        version field names (holding package/versionName), so no event field
        the frontend already reads is renamed; see handle_ios's docstring.
        Publishes through the same android_repo.add_apk/write_metadata pair
        /api/android/add-apk uses, never a second HTTP hop through that
        route. add_apk reporting this versionCode as already present is an
        idempotent skip, not a failure. Appends its own import-history
        record."""
        tmp_path = None
        inspection = None
        digest = None
        history_stage = "download"
        history_status = "error"
        history_message = None
        try:
            yield event(stage="resolved", platform="android", asset=candidate.asset_name,
                        release=candidate.release_tag or candidate.release_id, size=candidate.declared_size)
            fd, tmp_path = tempfile.mkstemp(dir=UPLOAD_FOLDER, suffix=".apk")
            os.close(fd)
            for kind, a, b in _stream_download_with_progress(session_req, candidate, job, tmp_path, tokens):
                if kind == "downloading":
                    pct = int(a * 100 / b) if b else None
                    yield event(stage="downloading", platform="android", downloaded=a, total=b, pct=pct)
                elif kind == "ok":
                    digest = b
                else:
                    history_message = a
                    yield event(stage="error", platform="android", error=a)
                    return
            yield event(stage="validating", platform="android")
            history_stage = "preflight"
            inspection = release_ingest.inspect_apk_metadata(
                tmp_path, candidate.asset_name, job, candidate)
            yield event(
                stage="preflight",
                platform="android",
                bundleIdentifier=inspection.package,
                name=inspection.app_name,
                version=inspection.version_name,
                buildVersion=str(inspection.version_code),
                minOSVersion=inspection.min_sdk,
                deviceFamilies=[],
                privacyKeys=[],
            )
            yield event(stage="publishing", platform="android")
            history_stage = "publish"
            added, info = android_repo.add_apk(tmp_path, expected_package=job.package)
            if added:
                notify("android_add_apk",
                       f"Imported Android APK {info['package']} {info['version_name']} from {provider}:{project}")
                history_status = "published"
                yield event(stage="done", platform="android", success=True,
                            message=f"Added {info['package']} version {info['version_code']}",
                            bundleIdentifier=info["package"], version=info["version_name"])
            else:
                history_status = "skipped"
                history_message = f"Already present: {info['package']} versionCode {info['version_code']}"
                yield event(stage="done", platform="android", success=True,
                            message=history_message,
                            bundleIdentifier=info["package"], version=info["version_name"])
        except (ValueError, release_ingest.ProviderError, release_ingest.ValidationError, release_ingest.ConfigError) as e:
            history_message = str(e)
            yield event(stage="error", platform="android", error=str(e))
        except Exception:
            logging.exception("import-release (android) failed")
            history_message = "Import failed"
            yield event(stage="error", platform="android", error="Import failed")
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            history = {
                "trigger": "one-off", "status": history_status,
                "stage": history_stage,
                "platform": "android",
                "durationMs": int((time.monotonic() - started) * 1000),
                "provider": provider, "project": project,
                "message": history_message,
                **_candidate_history_fields(candidate),
            }
            if inspection is not None:
                history["bundleIdentifier"] = inspection.package
                history["version"] = inspection.version_name
            if digest:
                history["sha256"] = digest
            append_import_record(history)

    def run():
        try:
            job = _release_job_from_payload(payload)
            catalog_in = _validate_catalog_bundle_identifier(payload.get('catalogBundleIdentifier'))
            tokens = {"github": _env("GITHUB_TOKEN"), "gitlab": _env("GITLAB_TOKEN")}
            session_req = requests.Session()
            yield event(stage="resolving")
            candidates = release_ingest.select_candidate(job, session_req, tokens, timeout=30)
        except (ValueError, release_ingest.ProviderError, release_ingest.ValidationError, release_ingest.ConfigError) as e:
            yield event(stage="error", error=str(e))
            append_import_record({
                "trigger": "one-off", "status": "error", "stage": "selection",
                "durationMs": int((time.monotonic() - started) * 1000),
                "provider": provider, "project": project, "message": str(e),
            })
            return
        except Exception:
            logging.exception("import-release failed")
            yield event(stage="error", error="Import failed")
            append_import_record({
                "trigger": "one-off", "status": "error", "stage": "selection",
                "durationMs": int((time.monotonic() - started) * 1000),
                "provider": provider, "project": project, "message": "Import failed",
            })
            return

        for candidate in candidates or []:
            if candidate.platform == "ios":
                yield from handle_ios(job, candidate, session_req, tokens, catalog_in)
            elif candidate.platform == "android":
                yield from handle_android(job, candidate, session_req, tokens)

    return app.response_class(run(), mimetype="application/x-ndjson")


@app.route('/api/import-history/record', methods=['POST'])
@requires_auth
def record_import_history():
    payload = request.get_json(silent=True)
    try:
        normalized = _normalize_import_record(payload, force_trigger="standalone")
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    if not append_import_record(normalized, force_trigger="standalone"):
        return jsonify({"success": False, "error": "Could not record import history"}), 500
    return jsonify({"success": True})


@app.route('/api/import-history', methods=['GET'])
@requires_auth
def get_import_history():
    try:
        limit = int(request.args.get('limit', '20'))
    except ValueError:
        return jsonify({"error": "limit must be an integer"}), 400
    if limit < 1 or limit > 50:
        return jsonify({"error": "limit must be between 1 and 50"}), 400
    filters = {
        "bundleIdentifier": request.args.get('bundleIdentifier'),
        "version": request.args.get('version'),
        "jobId": request.args.get('jobId'),
    }
    for value in filters.values():
        if value is not None and (not value or len(value) > 256 or any(ord(ch) < 32 for ch in value)):
            return jsonify({"error": "Invalid history filter"}), 400
    records = load_import_history().get('records', [])
    records = [
        record for record in reversed(records)
        if all(value is None or record.get(key) == value for key, value in filters.items())
    ][:limit]
    return jsonify({"records": records})


@app.route('/api/import-provenance/<bundle_id>/<version>', methods=['GET'])
@requires_auth
def get_import_provenance(bundle_id, version):
    for record in reversed(load_import_history().get('records', [])):
        if (record.get('status') == 'published'
                and record.get('bundleIdentifier') == bundle_id
                and record.get('version') == version):
            return jsonify(record)
    return jsonify({"error": "Import provenance not found"}), 404


@app.route('/api/auto-import', methods=['GET'])
@requires_auth
def get_auto_import():
    return jsonify(load_auto_import())


@app.route('/api/auto-import/config', methods=['POST'])
@requires_auth
def auto_import_config():
    payload = request.get_json(silent=True) or {}
    interval = None
    if 'intervalHours' in payload:
        try:
            interval = int(payload['intervalHours'])
        except (TypeError, ValueError):
            return jsonify({"success": False, "error": "intervalHours must be an integer"}), 400
        if interval < 1 or interval > 168:
            return jsonify({"success": False, "error": "intervalHours must be between 1 and 168"}), 400

    def update_config(data):
        if interval is not None:
            data['intervalHours'] = interval
        if 'enabled' in payload:
            data['enabled'] = bool(payload['enabled'])
        return copy.deepcopy(data)

    data = mutate_auto_import(update_config)
    _auto_import_wake_event.set()
    return jsonify(data)


@app.route('/api/auto-import/job', methods=['POST'])
@requires_auth
def auto_import_upsert_job():
    payload = request.get_json(silent=True) or {}
    try:
        job = _validate_auto_import_job(payload)
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400

    def upsert(data):
        jobs = data.setdefault('jobs', [])
        existing_idx = next((i for i, stored in enumerate(jobs) if stored.get('id') == job['id']), None)
        stored_job = dict(job)
        if existing_idx is not None:
            previous = jobs[existing_idx]
            stored_job['lastRunAt'] = previous.get('lastRunAt')
            stored_job['lastResult'] = previous.get('lastResult')
            # The runner owns a Telegram job's seen-documents state; keep it
            # unless the job now points at a different channel.
            if (stored_job.get('provider') == 'telegram' and previous.get('telegram')
                    and previous.get('channelId') == stored_job.get('channelId')):
                stored_job['telegram'] = previous['telegram']
            jobs[existing_idx] = stored_job
        else:
            stored_job['lastRunAt'] = None
            stored_job['lastResult'] = None
            jobs.append(stored_job)
        return stored_job

    stored_job = mutate_auto_import(upsert)
    return jsonify({"success": True, "job": stored_job})


@app.route('/api/auto-import/job/delete', methods=['POST'])
@requires_auth
def auto_import_delete_job():
    payload = request.get_json(silent=True) or {}
    job_id = (payload.get('id') or '').strip()
    def delete(data):
        jobs = data.get('jobs', [])
        remaining = [job for job in jobs if job.get('id') != job_id]
        if len(remaining) == len(jobs):
            return False
        data['jobs'] = remaining
        return True

    if not mutate_auto_import(delete):
        return jsonify({"success": False, "error": "Job not found"}), 404
    return jsonify({"success": True})


@app.route('/api/auto-import/run', methods=['POST'])
@requires_auth
def auto_import_run():
    if not _auto_import_run_lock.acquire(blocking=False):
        return jsonify({"status": "busy"})
    try:
        payload = request.get_json(silent=True) or {}
        job_id = (payload.get('id') or '').strip()
        base_url = resolve_base_url()
        tokens = {"github": _env("GITHUB_TOKEN"), "gitlab": _env("GITLAB_TOKEN")}
        if job_id:
            data = load_auto_import()
            job = next((j for j in data.get('jobs', []) if j.get('id') == job_id), None)
            if not job:
                return jsonify({"success": False, "error": "Job not found"}), 404
            session_req = requests.Session()
            result = _run_auto_import_job(job, base_url, session_req, tokens)
            return jsonify({"status": "done", "results": {job_id: result}})
        else:
            results = _run_all_enabled_jobs(base_url)
            return jsonify({"status": "done", "results": results})
    finally:
        _auto_import_run_lock.release()


# ---------------------------------------------------------------------------
# Telegram account for channel imports (plan 092). Admin session only: a
# publish or backup token never reaches these, because the session behind
# them is the operator's whole Telegram account. Every route answers 404
# while TELEGRAM_CHANNEL_IMPORT is off. The app only relays to the
# telegram-reader sidecar; it never holds the session itself.
# ---------------------------------------------------------------------------

def requires_telegram_import(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not TELEGRAM_CHANNEL_IMPORT:
            return jsonify({"success": False, "error": "Telegram channel import is turned off"}), 404
        return f(*args, **kwargs)
    return wrapper


# Sidecar error codes to HTTP statuses. Never 401: the admin UI treats a 401
# as "your Feather session expired" and shows the sign-in dialog.
_TELEGRAM_ERROR_STATUS = {"unreachable": 502, "flood": 429, "not_member": 404, "not_found": 404}


def _telegram_error(e):
    body = {"success": False, "error": str(e), "code": e.code}
    if e.retry_after:
        body["retryAfter"] = e.retry_after
    return jsonify(body), _TELEGRAM_ERROR_STATUS.get(e.code, 400)


def _telegram_relay(method, path, body=None, transform=None):
    if not TELEGRAM_READER_TOKEN:
        return jsonify({"success": False, "error": "TELEGRAM_READER_TOKEN is not set", "code": "config"}), 503
    try:
        data = _telegram_reader().call(method, path, body)
    except tg_source.ReaderError as e:
        return _telegram_error(e)
    return jsonify(transform(data) if transform else data)


def _json_body_required():
    # A JSON content type cannot be sent by a cross-site form, which matters
    # because these routes sign Feather in to a Telegram account.
    if not request.is_json:
        return jsonify({"success": False, "error": "Send JSON"}), 415
    return None


def _qr_transform(data):
    """Draw the sidecar's tg://login URL as a PNG data URI. The URL itself
    is not passed on: the browser needs only the picture to show."""
    url = data.pop("url", None)
    if url:
        img = qrcode.make(url, box_size=8, border=2)
        buf = io.BytesIO()
        img.save(buf, format='PNG')
        data["qrImage"] = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    return data


@app.route('/api/telegram/status')
@requires_telegram_import
@requires_auth
def telegram_status():
    if not TELEGRAM_READER_TOKEN:
        return jsonify({"success": True, "enabled": True, "reachable": False,
                        "error": "TELEGRAM_READER_TOKEN is not set"})
    try:
        data = _telegram_reader().call("GET", "/status")
    except tg_source.ReaderError as e:
        return jsonify({"success": True, "enabled": True, "reachable": False, "error": str(e)})
    data.update({"enabled": True, "reachable": True})
    return jsonify(data)


@app.route('/api/telegram/login/qr', methods=['GET', 'POST'])
@requires_telegram_import
@requires_auth
def telegram_login_qr():
    if request.method == 'POST':
        refused = _json_body_required()
        if refused:
            return refused
        return _telegram_relay("POST", "/login/qr", {}, transform=_qr_transform)
    return _telegram_relay("GET", "/login/qr", transform=_qr_transform)


@app.route('/api/telegram/login/<step>', methods=['POST'])
@requires_telegram_import
@requires_auth
def telegram_login_step(step):
    field = {"phone": "phone", "code": "code", "password": "password"}.get(step)
    if field is None:
        return jsonify({"success": False, "error": "Unknown login step"}), 404
    refused = _json_body_required()
    if refused:
        return refused
    value = (request.get_json(silent=True) or {}).get(field)
    if not isinstance(value, str) or not value.strip():
        return jsonify({"success": False, "error": f"{field} is required"}), 400
    # The value goes straight to the sidecar and is never logged here.
    return _telegram_relay("POST", f"/login/{step}", {field: value})


@app.route('/api/telegram/logout', methods=['POST'])
@requires_telegram_import
@requires_auth
def telegram_logout():
    refused = _json_body_required()
    if refused:
        return refused
    return _telegram_relay("POST", "/logout", {})


@app.route('/api/telegram/channels')
@requires_telegram_import
@requires_auth
def telegram_channels():
    return _telegram_relay("GET", "/channels")


@app.route('/api/telegram/resolve', methods=['POST'])
@requires_telegram_import
@requires_auth
def telegram_resolve():
    refused = _json_body_required()
    if refused:
        return refused
    try:
        ref = tg_source.parse_channel_ref((request.get_json(silent=True) or {}).get('ref'))
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400

    def transform(data):
        channel = data.get("channel") or {}
        data["label"] = tg_source.channel_label(channel)
        data["topicId"] = ref.get("topicId")
        return data

    return _telegram_relay("POST", "/resolve", {"kind": ref["kind"], "value": ref["value"]}, transform=transform)


@app.route('/api/update-version', methods=['POST'])
@requires_auth
def update_version():
    try:
        base_url = resolve_base_url()
        # Check if request is form-data (file upload) or JSON
        if request.content_type and 'multipart/form-data' in request.content_type:
            # Form data request
            ipa_file = request.files.get('ipaFile')
            download_from_url = request.form.get('downloadFromUrl', 'false').lower() == 'true'
            bundle_id = request.form.get('bundleIdentifier')
            version = request.form.get('version')
            data = {
                'downloadURL': request.form.get('downloadURL', ''),
                'minOSVersion': request.form.get('minOSVersion', '')
            }
        else:
            # JSON request (backward compatibility)
            data = request.get_json() if request.is_json else {}
            bundle_id = data.get('bundleIdentifier')
            version = data.get('version')
            ipa_file = None
            download_from_url = False
        
        if not bundle_id:
            return jsonify({"success": False, "error": "Bundle identifier is required"}), 400
        
        if not version:
            return jsonify({"success": False, "error": "Version is required"}), 400
        
        # Allow updating only the URL without requiring file upload
        if not ipa_file and not data.get('downloadURL') and not download_from_url:
            return jsonify({"success": False, "error": "Download URL is required"}), 400
        
        success, message = source_manager.update_version(bundle_id, version, data, ipa_file=ipa_file if ipa_file and ipa_file.filename else None, download_from_url=download_from_url, base_url=base_url)
        
        if success:
            return jsonify({"success": True, "message": message})
        else:
            return jsonify({"success": False, "error": message}), 400
            
    except Exception as e:
        logging.error(f"Error updating version: {str(e)}")
        return jsonify({"success": False, "error": str(e)}), 400

@app.route('/api/delete-version', methods=['POST'])
@requires_auth
def delete_version():
    try:
        data = request.json
        bundle_id = data.get('bundleIdentifier')
        version = data.get('version')

        if not bundle_id:
            return jsonify({"success": False, "error": "Bundle identifier is required"}), 400

        if not version:
            return jsonify({"success": False, "error": "Version is required"}), 400

        success, message = source_manager.delete_version(bundle_id, version)

        if success:
            notify("delete_version", f"Version removed: {bundle_id} {version}")
            return jsonify({"success": True, "message": message})
        else:
            return jsonify({"success": False, "error": message}), 400

    except Exception as e:
        logging.error(f"Error deleting version: {str(e)}")
        return jsonify({"success": False, "error": str(e)}), 400


def _retention_target(data):
    """(platform, app id) of an existing app, from a retention request.
    Raises ValueError for a malformed request, LookupError for no such app."""
    platform = data.get('platform')
    if platform not in RETENTION_PLATFORMS:
        raise ValueError("platform must be 'ios' or 'android'")
    app_id = data.get('id')
    if not isinstance(app_id, str) or not app_id.strip():
        raise ValueError("id is required")
    app_id = app_id.strip()
    if platform == "ios":
        if source_manager.get_app(app_id) is None:
            raise LookupError(f"{app_id} is not in the catalog")
    else:
        if not ANDROID_PACKAGE_RE.match(app_id):
            raise ValueError(f"Invalid package name: {app_id!r}")
        if not android_repo.has_app(app_id):
            raise LookupError(f"{app_id} is not in the repo")
    return platform, app_id


@app.route('/api/retention', methods=['GET'])
@requires_auth
def get_retention():
    data = _read_retention()
    return jsonify({"success": True, "retention": {p: data[p] for p in RETENTION_PLATFORMS},
                    "default": data["default"], "maxPrevious": RETENTION_MAX_PREVIOUS})


# Retention deletes binaries, so setting and applying it are admin-session
# only. A token's publish can still trigger a policy an admin set; that
# deletion is the admin's decision, made here.
@app.route('/api/retention', methods=['POST'])
@requires_auth
def set_app_retention():
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        platform, app_id = _retention_target(data)
        keep = data.get('keepPreviousVersions')
        if keep == "":
            keep = None
        if keep is not None and not _valid_app_policy(keep):
            raise ValueError(f"keepPreviousVersions must be a whole number from 0 to {RETENTION_MAX_PREVIOUS}, "
                             f'"{RETENTION_KEEP_ALL}" to keep every version, or null to follow the default')
        set_retention(platform, app_id, keep)
        default = retention_default()
        if keep == RETENTION_KEEP_ALL or (keep is None and default is None):
            message = f"{app_id} keeps every version"
        else:
            n = keep if keep is not None else default
            message = (f"{app_id} keeps its newest version and {n} before it"
                       f"{' (the default)' if keep is None else ''}; older ones are removed on the next update")
        return jsonify({"success": True, "platform": platform, "id": app_id,
                        "keepPreviousVersions": keep, "message": message})
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except LookupError as e:
        return jsonify({"success": False, "error": str(e)}), 404
    except Exception as e:
        logging.error(f"Error saving retention policy: {str(e)}")
        return jsonify({"success": False, "error": "Failed to save the retention policy"}), 500


@app.route('/api/retention/apply', methods=['POST'])
@requires_auth
def apply_app_retention():
    """Prune one app to its policy now instead of on its next update."""
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        platform, app_id = _retention_target(data)
        keep = retention_keep_previous(platform, app_id)
        if keep is None:
            raise ValueError(f"{app_id} keeps every version; set a retention policy or a default first")
        if platform == "ios":
            ok, message, removed = source_manager.prune_versions(app_id, keep)
            if not ok:
                return jsonify({"success": False, "error": message}), 500
            pruned = [{"version": v} for v in removed]
        else:
            pruned = android_repo.prune_versions(app_id, keep)
            labels = sorted({item["versionName"] for item in pruned})
            message = _pruned_note(labels) or "Nothing to remove"
        return jsonify({"success": True, "platform": platform, "id": app_id,
                        "pruned": pruned, "message": message or "Nothing to remove"})
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except LookupError as e:
        return jsonify({"success": False, "error": str(e)}), 404
    except Exception as e:
        logging.error(f"Error applying retention policy: {str(e)}")
        return jsonify({"success": False, "error": "Failed to apply the retention policy"}), 500

@app.route('/api/retention/default', methods=['POST'])
@requires_auth
def set_default_retention():
    """The policy of every app on both platforms that has none of its own."""
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        keep = data.get('keepPreviousVersions')
        if keep == "":
            keep = None
        if keep is not None and not _valid_keep_previous(keep):
            raise ValueError(f"keepPreviousVersions must be a whole number from 0 to {RETENTION_MAX_PREVIOUS}, "
                             "or null to keep every version")
        set_retention_default(keep)
        message = ("Apps without their own policy keep every version" if keep is None else
                   f"Apps without their own policy keep their newest version and {keep} before it; "
                   "older ones are removed on each app's next update")
        return jsonify({"success": True, "keepPreviousVersions": keep, "message": message})
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        logging.error(f"Error saving the default retention policy: {str(e)}")
        return jsonify({"success": False, "error": "Failed to save the default retention policy"}), 500


@app.route('/api/retention/apply-all', methods=['POST'])
@requires_auth
def apply_all_retention():
    """Prune every app on both platforms to its policy now, instead of on
    each app's next update. Apps that keep every version are left alone."""
    try:
        apps, failed = [], []
        for app_entry in (source_manager.load_source() or {}).get('apps', []):
            bundle_id = app_entry.get('bundleIdentifier') if isinstance(app_entry, dict) else None
            keep = retention_keep_previous("ios", bundle_id) if bundle_id else None
            if keep is None:
                continue
            ok, message, removed = source_manager.prune_versions(bundle_id, keep)
            if not ok:
                failed.append(f"{bundle_id}: {message}")
            elif removed:
                apps.append({"platform": "ios", "id": bundle_id, "removed": removed})
        for entry in android_repo.list_apps():
            package = entry.get("package")
            keep = retention_keep_previous("android", package)
            if keep is None:
                continue
            try:
                pruned = android_repo.prune_versions(package, keep)
            except Exception as e:
                logging.error(f"Error pruning {package}: {e}")
                failed.append(f"{package}: prune failed")
                continue
            if pruned:
                apps.append({"platform": "android", "id": package,
                             "removed": sorted({item["versionName"] for item in pruned})})
        removed_count = sum(len(a["removed"]) for a in apps)
        message = (f"Removed {removed_count} older version{'s' if removed_count != 1 else ''} "
                   f"from {len(apps)} app{'s' if len(apps) != 1 else ''}" if apps else "Nothing to remove")
        if failed:
            return jsonify({"success": False, "apps": apps, "failed": failed,
                            "error": f"{message}; {len(failed)} failed: {'; '.join(failed)}"}), 500
        return jsonify({"success": True, "apps": apps, "message": message})
    except Exception as e:
        logging.error(f"Error applying retention to every app: {str(e)}")
        return jsonify({"success": False, "error": "Failed to apply retention"}), 500


@app.route('/api/app-links', methods=['GET'])
@requires_auth
def get_app_links():
    return jsonify({"success": True, "links": load_app_links()})


@app.route('/api/app-links', methods=['POST'])
@requires_auth
def link_apps():
    """Pair an iOS app with its Android build when their IDs differ."""
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        ios, android = data.get('ios'), data.get('android')
        if not isinstance(ios, str) or not ios.strip() or not isinstance(android, str) or not android.strip():
            raise ValueError("ios and android are required")
        ios, android = ios.strip(), android.strip()
        if not ANDROID_PACKAGE_RE.match(android):
            raise ValueError(f"Invalid package name: {android!r}")
        if ios == android:
            raise ValueError("Apps with the same ID on both platforms are paired already")
        if source_manager.get_app(ios) is None:
            return jsonify({"success": False, "error": f"{ios} is not in the iOS catalog"}), 404
        if not android_repo.has_app(android):
            return jsonify({"success": False, "error": f"{android} is not in the Android repo"}), 404
        # An app with a same-ID partner is paired already.
        if android_repo.has_app(ios) or source_manager.get_app(android) is not None:
            return jsonify({"success": False, "error": "One of these apps is paired by ID already"}), 409

        # A restore or a hand-removed APK can drop an app without the delete
        # route, leaving its link behind. The list shows no pair to unlink,
        # so a link to a missing app must not block a new one.
        stale = [l for l in load_app_links()
                 if source_manager.get_app(l["ios"]) is None or not android_repo.has_app(l["android"])]

        def mutate(links):
            links[:] = [l for l in links if l not in stale]
            if any(l["ios"] == ios or l["android"] == android for l in links):
                return "taken"
            links.append({"ios": ios, "android": android})
        if _write_app_links(mutate) == "taken":
            return jsonify({"success": False,
                            "error": "One of these apps is linked already; unlink it first"}), 409
        return jsonify({"success": True, "ios": ios, "android": android,
                        "message": f"{ios} and {android} show as one app"})
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        logging.error(f"Error linking apps: {str(e)}")
        return jsonify({"success": False, "error": "Failed to link the apps"}), 500


@app.route('/api/app-links/delete', methods=['POST'])
@requires_auth
def unlink_apps():
    """Split a linked pair back into two entries. Either side names it."""
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        side = next((p for p in ("ios", "android") if isinstance(data.get(p), str) and data[p].strip()), None)
        if side is None:
            raise ValueError("ios or android is required")
        app_id = data[side].strip()

        def mutate(links):
            kept = [l for l in links if l[side] != app_id]
            if len(kept) == len(links):
                return False
            links[:] = kept
        if _write_app_links(mutate) is False:
            return jsonify({"success": False, "error": f"{app_id} is not linked"}), 404
        return jsonify({"success": True, "message": f"Unlinked {app_id}"})
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        logging.error(f"Error unlinking apps: {str(e)}")
        return jsonify({"success": False, "error": "Failed to unlink the apps"}), 500


@app.route('/api/update-source', methods=['POST'])
@requires_auth
def update_source():
    try:
        data = request.json
        success, message = source_manager.update_source_info(data)
        
        if success:
            return jsonify({"success": True, "message": message})
        else:
            return jsonify({"success": False, "error": message}), 400
            
    except Exception as e:
        logging.error(f"Error updating source: {str(e)}")
        return jsonify({"success": False, "error": str(e)}), 400


@app.route('/api/editorial', methods=['GET'])
@requires_auth
def get_editorial():
    try:
        source_data = source_manager.load_source()
        if not isinstance(source_data, dict) or not isinstance(source_data.get('apps'), list):
            raise ValueError("invalid catalog")
        featured = source_data.get('featuredApps', [])
        news = source_data.get('news', [])
        if not isinstance(featured, list) or not isinstance(news, list):
            raise ValueError("invalid editorial data")
        apps = [
            {"bundleIdentifier": entry.get('bundleIdentifier'), "name": entry.get('name')}
            for entry in source_data['apps'] if isinstance(entry, dict)
        ]
        news = sorted(news, key=lambda entry: entry.get('date', '') if isinstance(entry, dict) else '', reverse=True)
        return jsonify({"success": True, "apps": apps, "featuredApps": featured, "news": news})
    except Exception:
        logging.exception("Failed to load editorial data")
        return jsonify({"success": False, "error": "Editorial data is unavailable"}), 500


@app.route('/api/featured-apps', methods=['POST'])
@requires_auth
def update_featured_apps():
    try:
        success, message, values = source_manager.update_featured_apps(request.get_json(silent=True))
        return jsonify({"success": success, "message" if success else "error": message,
                        "featuredApps": values}), 200 if success else 400
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400


@app.route('/api/news', methods=['POST'])
@requires_auth
def upsert_news():
    try:
        success, message, item = source_manager.upsert_news_item(request.get_json(silent=True))
        return jsonify({"success": success, "message" if success else "error": message,
                        "item": item}), 200 if success else 400
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400


@app.route('/api/news/delete', methods=['POST'])
@requires_auth
def delete_news():
    payload = request.get_json(silent=True) or {}
    identifier = payload.get('identifier')
    if not isinstance(identifier, str) or not identifier:
        return jsonify({"success": False, "error": "identifier is required"}), 400
    success, message = source_manager.delete_news_item(identifier)
    status = 200 if success else (404 if message == "News item not found" else 400)
    return jsonify({"success": success, "message" if success else "error": message}), status


_HEALTH_MONITOR_LOCK = threading.Lock()
_health_monitor_wake_event = threading.Event()
_HEALTH_MONITOR_DEFAULT = {
    "schemaVersion": 1, "enabled": False, "intervalHours": 6,
    "lastRunAt": None, "lastState": None, "snapshots": [],
}


def _health_monitor_path():
    return os.path.join(DATA_DIR, 'health-monitor.json')


def load_health_monitor():
    try:
        with open(_health_monitor_path(), 'r') as handle:
            data = json.load(handle)
        if not isinstance(data, dict) or data.get('schemaVersion') != 1 or not isinstance(data.get('snapshots'), list):
            raise ValueError("unsupported health monitor schema")
        return data
    except FileNotFoundError:
        return copy.deepcopy(_HEALTH_MONITOR_DEFAULT)
    except Exception as exc:
        logging.warning("Could not load health monitor: %s", exc)
        return copy.deepcopy(_HEALTH_MONITOR_DEFAULT)


def _save_health_monitor_unlocked(data):
    path = _health_monitor_path()
    directory = os.path.dirname(path) or '.'
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix='.health-monitor-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as handle:
            json.dump(data, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def _record_health_snapshot(issues, trigger):
    counts = {"error": 0, "warning": 0, "info": 0}
    identities = []
    for issue in issues:
        severity = issue.get('severity')
        if severity in counts:
            counts[severity] += 1
        identities.append({
            key: issue.get(key) for key in
            ('kind', 'severity', 'bundleIdentifier', 'version')
        })
    state = 'degraded' if counts['error'] or counts['warning'] else 'healthy'
    now = datetime.now(timezone.utc).isoformat()
    snapshot = {
        "timestamp": now, "trigger": trigger, "state": state,
        "counts": counts, "issues": identities,
    }
    previous = None
    try:
        with _HEALTH_MONITOR_LOCK:
            data = load_health_monitor()
            previous = data.get('lastState')
            data['lastRunAt'] = now
            data['lastState'] = state
            data['snapshots'] = (data.get('snapshots', []) + [snapshot])[-30:]
            _save_health_monitor_unlocked(data)
    except Exception:
        logging.exception("Failed to persist health snapshot")
        return snapshot
    if previous and previous != state:
        notify('health_transition', f"Catalog health changed from {previous} to {state}")
    return snapshot


_BACKUP_NAME_RE = re.compile(r'^source-\d{8}T\d{6}Z(?:\.\d{3})?\.json$')
_SOURCE_DIFF_FIELDS = (
    'name', 'subtitle', 'description', 'website', 'iconURL', 'headerURL',
    'tintColor', 'featuredApps', 'news',
)


def _resolve_backup_path(filename):
    if (not isinstance(filename, str) or not _BACKUP_NAME_RE.fullmatch(filename)
            or secure_filename(filename) != filename):
        raise ValueError("Invalid backup filename")
    backup_root = os.path.realpath(BACKUP_FOLDER)
    path = os.path.join(backup_root, filename)
    if os.path.islink(path) or os.path.realpath(os.path.dirname(path)) != backup_root:
        raise ValueError("Invalid backup filename")
    if not os.path.isfile(path):
        raise FileNotFoundError("Backup not found")
    return path


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_catalog_snapshot(candidate):
    if not isinstance(candidate, dict):
        return "Catalog root must be an object"
    if not isinstance(candidate.get('name'), str) or not candidate['name'].strip():
        return "Catalog name is required"
    if not isinstance(candidate.get('apps'), list) or not isinstance(candidate.get('news'), list):
        return "Catalog apps and news must be lists"
    bundles = set()
    for app_entry in candidate['apps']:
        if not isinstance(app_entry, dict):
            return "Every app must be an object"
        bundle = app_entry.get('bundleIdentifier')
        if not isinstance(bundle, str) or not bundle or bundle in bundles:
            return "App bundle identifiers must be non-empty and unique"
        bundles.add(bundle)
        versions = app_entry.get('versions')
        if not isinstance(versions, list):
            return "Every app must contain a versions list"
        seen = set()
        for version_entry in versions:
            if not isinstance(version_entry, dict):
                return "Every version must be an object"
            version = version_entry.get('version')
            if not isinstance(version, str) or not version or version in seen:
                return "Versions must be non-empty and unique within each app"
            seen.add(version)
    return None


def _load_catalog_snapshot(path):
    try:
        with open(path, 'r') as handle:
            candidate = json.load(handle)
    except Exception:
        return None, "Snapshot is not valid JSON"
    error = _validate_catalog_snapshot(candidate)
    return (None, error) if error else (candidate, None)


def _catalog_structural_diff(current, candidate):
    current = current if isinstance(current, dict) else {}
    def app_versions(catalog):
        return {
            app.get('bundleIdentifier'): {
                version.get('version') for version in app.get('versions', [])
                if isinstance(version, dict) and isinstance(version.get('version'), str)
            }
            for app in catalog.get('apps', []) if isinstance(app, dict)
            and isinstance(app.get('bundleIdentifier'), str)
        }
    current_apps = app_versions(current if isinstance(current, dict) else {})
    candidate_apps = app_versions(candidate)
    common = sorted(set(current_apps) & set(candidate_apps))
    return {
        "changedSourceFields": [field for field in _SOURCE_DIFF_FIELDS if current.get(field) != candidate.get(field)],
        "appsAdded": sorted(set(candidate_apps) - set(current_apps)),
        "appsRemoved": sorted(set(current_apps) - set(candidate_apps)),
        "versions": {
            bundle: {
                "added": sorted(candidate_apps[bundle] - current_apps[bundle]),
                "removed": sorted(current_apps[bundle] - candidate_apps[bundle]),
            }
            for bundle in common
            if candidate_apps[bundle] != current_apps[bundle]
        },
    }


def _scan_catalog_health(source_data=None, base_url=None):
    """Read-only scan of the live catalog and storage for known problem
    classes (plan 038): duplicate versions, zero/missing sizes, empty or
    non-public downloadURLs, missing icons, missing IPAs, and (local
    backend only) IPA files that exist but aren't valid ZIPs, the
    gzip-HTML corruption class.

    Never mutates anything. Tolerates a malformed catalog shape (missing
    'apps', a non-dict app/version, a non-string bundleIdentifier) the
    same way normalize_source() does on the /source.json path, by
    skipping the offending element instead of raising, because this backs
    a GET route that must never 500.

    Returns a list of {"bundleIdentifier", "version", "kind", "detail",
    "severity"} dicts. "version" is None for app-level issues (and for
    the one Garage limitation note, "bundleIdentifier" is None too).
    """
    issues = []
    if source_data is None:
        source_data = source_manager.load_source()
    if not isinstance(source_data, dict):
        return issues

    apps = source_data.get('apps')
    if not isinstance(apps, list):
        return issues

    try:
        resolved = base_url or resolve_base_url()
        this_host = urlparse(resolved).netloc.lower() if resolved else None
    except Exception:
        this_host = None

    public_host = None
    if PUBLIC_BASE_URL:
        try:
            public_host = urlparse(PUBLIC_BASE_URL).netloc.lower()
        except Exception:
            public_host = None

    is_local_backend = STORAGE_BACKEND != "garage"

    def add(bundle_id, version, kind, detail, severity):
        issues.append({
            "bundleIdentifier": bundle_id,
            "version": version,
            "kind": kind,
            "detail": detail,
            "severity": severity,
        })

    for app_entry in apps:
        if not isinstance(app_entry, dict):
            continue
        bundle_id = app_entry.get('bundleIdentifier')
        if not (isinstance(bundle_id, str) and bundle_id):
            continue

        # missing-icon: empty iconURL, or (best-effort, only when the URL
        # points at this host's /icons/ path) the hosted icon is absent.
        icon_url = app_entry.get('iconURL')
        if not (isinstance(icon_url, str) and icon_url.strip()):
            add(bundle_id, None, "missing-icon", "iconURL is empty", "warning")
        else:
            try:
                parsed_icon = urlparse(icon_url)
                if this_host and parsed_icon.netloc.lower() == this_host and parsed_icon.path.startswith('/icons/'):
                    filename = parsed_icon.path.rsplit('/', 1)[-1]
                    if filename.startswith('icon.') and len(filename) > len('icon.'):
                        icon_ext = filename[len('icon.'):]
                        if not icon_storage.exists(bundle_id, icon_ext):
                            add(bundle_id, None, "missing-icon",
                                f"hosted icon not found for {icon_url}", "warning")
            except Exception:
                pass

        versions = app_entry.get('versions')
        if not isinstance(versions, list):
            continue

        seen_versions = set()
        for version_entry in versions:
            if not isinstance(version_entry, dict):
                continue
            raw_version = version_entry.get('version')
            version_label = raw_version if isinstance(raw_version, str) and raw_version else None

            # duplicate-version
            if version_label is not None:
                if version_label in seen_versions:
                    add(bundle_id, version_label, "duplicate-version",
                        f"version '{version_label}' appears more than once", "error")
                else:
                    seen_versions.add(version_label)

            # zero-size: missing, 0, or not an int. bool is excluded explicitly
            # because it is an int subtype but never a real size.
            size = version_entry.get('size')
            if isinstance(size, bool) or not isinstance(size, int) or size == 0:
                add(bundle_id, version_label, "zero-size", f"size is {size!r}", "error")

            # empty-or-nonpublic-downloadURL and missing-ipa
            download_url = version_entry.get('downloadURL')
            if not (isinstance(download_url, str) and download_url.strip()):
                add(bundle_id, version_label, "empty-or-nonpublic-downloadURL",
                    "downloadURL is empty", "error")
            else:
                try:
                    parsed = urlparse(download_url)
                    if public_host and parsed.netloc.lower() != public_host:
                        add(bundle_id, version_label, "empty-or-nonpublic-downloadURL",
                            f"downloadURL host '{parsed.netloc}' does not match "
                            f"PUBLIC_BASE_URL host '{public_host}'", "info")
                    if (this_host and version_label and parsed.netloc.lower() == this_host
                            and parsed.path.startswith('/ipas/')
                            and not ipa_storage.exists(bundle_id, version_label)):
                        add(bundle_id, version_label, "missing-ipa",
                            f"hosted IPA not found for {download_url}", "error")
                except Exception:
                    pass

            # not-a-zip, local backend only. Checking a Garage object's
            # content would mean downloading it, which this scan never does.
            if is_local_backend and version_label:
                try:
                    path = source_manager.get_ipa_path(bundle_id, version_label)
                    if os.path.exists(path) and not zipfile.is_zipfile(path):
                        add(bundle_id, version_label, "not-a-zip",
                            f"local IPA is not a valid ZIP: {path}", "error")
                except Exception:
                    pass

    return issues


def _catalog_health_notes():
    """Facts about what the scan could not check. They are not findings, so
    they stay out of `issues`: a source-level line under "not-a-zip" read as
    a failed check on every Garage deployment, with nothing to fix."""
    if STORAGE_BACKEND == "garage":
        return ["IPAs are stored in Garage, so the scan checks that each one "
                "exists but does not open it to check that it is a valid ZIP."]
    return []


@app.route('/api/health')
@requires_auth
def catalog_health():
    """Read-only diagnostics. Scan the live catalog and storage for known
    problem classes and report them. Never mutates anything and never 500s
    (plan 038). A scan failure returns an empty report rather than a broken
    response, because this route exists to surface problems, not add one.
    """
    try:
        issues = _scan_catalog_health()
        _record_health_snapshot(issues, 'manual')
        return jsonify({"issues": issues, "notes": _catalog_health_notes()})
    except Exception as e:
        logging.error(f"Health scan error: {str(e)}")
        return jsonify({"issues": [], "error": "scan failed"}), 200


@app.route('/api/health-monitor', methods=['GET'])
@requires_auth
def get_health_monitor():
    data = load_health_monitor()
    response = dict(data)
    response['snapshots'] = list(reversed(data.get('snapshots', [])))
    return jsonify(response)


@app.route('/api/health-monitor/config', methods=['POST'])
@requires_auth
def configure_health_monitor():
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload.get('enabled'), bool):
        return jsonify({"success": False, "error": "enabled must be a boolean"}), 400
    interval = payload.get('intervalHours')
    if isinstance(interval, bool) or not isinstance(interval, int) or not 1 <= interval <= 168:
        return jsonify({"success": False, "error": "intervalHours must be between 1 and 168"}), 400
    with _HEALTH_MONITOR_LOCK:
        data = load_health_monitor()
        data['enabled'] = payload['enabled']
        data['intervalHours'] = interval
        _save_health_monitor_unlocked(data)
    _health_monitor_wake_event.set()
    return jsonify({"success": True})


def _health_monitor_cycle(now=None):
    data = load_health_monitor()
    if not data.get('enabled'):
        return
    now = now or datetime.now(timezone.utc)
    last = data.get('lastRunAt')
    if last:
        try:
            last_dt = datetime.fromisoformat(last)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            if (now - last_dt).total_seconds() < data.get('intervalHours', 6) * 3600:
                return
        except (TypeError, ValueError):
            pass
    issues = _scan_catalog_health(base_url=PUBLIC_BASE_URL)
    _record_health_snapshot(issues, 'scheduled')


def _health_monitor_loop(stop_event):
    while not stop_event.is_set():
        try:
            _health_monitor_cycle()
        except Exception:
            logging.exception("health monitor cycle failed")
        _health_monitor_wake_event.wait(timeout=300)
        _health_monitor_wake_event.clear()


def _start_health_monitor():
    stop_event = threading.Event()
    thread = threading.Thread(
        target=_health_monitor_loop, args=(stop_event,), daemon=True,
        name='health-monitor',
    )
    thread.start()
    return thread, stop_event


@app.route('/api/catalog-backups', methods=['GET'])
@requires_auth
def catalog_backups():
    snapshots = []
    try:
        names = sorted(
            (name for name in os.listdir(BACKUP_FOLDER) if _BACKUP_NAME_RE.fullmatch(name)),
            reverse=True,
        )[:20]
    except FileNotFoundError:
        names = []
    for name in names:
        try:
            path = _resolve_backup_path(name)
            candidate, error = _load_catalog_snapshot(path)
            stat = os.stat(path)
            snapshots.append({
                "filename": name, "size": stat.st_size, "sha256": _sha256_file(path),
                "valid": error is None, "error": error,
                "sourceName": candidate.get('name') if candidate else None,
                "appCount": len(candidate.get('apps', [])) if candidate else None,
                "versionCount": sum(len(app.get('versions', [])) for app in candidate.get('apps', [])) if candidate else None,
                "mtime": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            })
        except Exception:
            snapshots.append({"filename": name, "valid": False, "error": "Snapshot could not be read"})
    return jsonify({"backups": snapshots})


@app.route('/api/catalog-backups/<filename>/download', methods=['GET'])
@requires_auth
def download_catalog_backup(filename):
    try:
        path = _resolve_backup_path(filename)
    except (ValueError, FileNotFoundError):
        return jsonify({"error": "Backup not found"}), 404
    return send_file(path, as_attachment=True, download_name=filename, mimetype='application/json')


@app.route('/api/catalog-backups/preview', methods=['POST'])
@requires_auth
def preview_catalog_backup():
    payload = request.get_json(silent=True) or {}
    try:
        path = _resolve_backup_path(payload.get('filename'))
    except (ValueError, FileNotFoundError):
        return jsonify({"error": "Backup not found"}), 404
    candidate, error = _load_catalog_snapshot(path)
    if error:
        return jsonify({"error": error}), 400
    return jsonify({
        "filename": payload['filename'], "sha256": _sha256_file(path),
        "diff": _catalog_structural_diff(source_manager.load_source() or {}, candidate),
        "issues": _scan_catalog_health(candidate),
    })


@app.route('/api/catalog-backups/restore', methods=['POST'])
@requires_auth
def restore_catalog_backup():
    payload = request.get_json(silent=True) or {}
    filename = payload.get('filename')
    if payload.get('confirm') != filename or not filename:
        return jsonify({"success": False, "error": "Type the exact backup filename to confirm"}), 400
    try:
        success, message, summary = source_manager.restore_backup(
            filename, payload.get('expectedSha256'),
            allow_missing_artifacts=payload.get('allowMissingArtifacts') is True,
        )
    except (ValueError, FileNotFoundError):
        return jsonify({"success": False, "error": "Backup not found"}), 404
    if not success:
        return jsonify({"success": False, "error": message}), 400
    logging.info("Restored catalog snapshot %s (%s)", filename, str(payload.get('expectedSha256'))[:12])
    return jsonify({"success": True, "message": message, **summary})


def _reconcile_icons(apply=False):
    """Scan ICON_FOLDER for on-disk icons and upload any missing from the
    active backend (plan 040). It runs scripts/migrate_icons_to_garage.py's
    logic inside the app, so an operator without a repo checkout can repair
    icons that were never migrated after an icon backend switch.

    Dry run by default (apply=False). It reports what would be uploaded
    without writing anything. apply=True uploads only icons missing from
    the active backend. Never deletes or modifies local icon files.

    For the local backend this is a no-op, because on-disk icons ARE what's
    served.
    """
    if ICON_STORAGE_BACKEND != "garage":
        return {
            "backend": "local",
            "uploaded": 0,
            "note": "local backend serves on-disk icons directly; nothing to reconcile",
        }

    checked = 0
    would_upload = 0
    uploaded = 0
    skipped_existing = 0
    failed = 0
    items = []

    if os.path.isdir(ICON_FOLDER):
        try:
            bundles = sorted(os.listdir(ICON_FOLDER))
        except OSError as e:
            logging.error(f"Could not read icon folder for reconcile: {e}")
            return {
                "backend": "garage",
                "checked": 0,
                "would_upload": 0,
                "uploaded": 0,
                "skipped_existing": 0,
                "failed": 0,
                "items": [],
                "note": "Could not read the local icon folder; nothing was reconciled.",
            }
        for bundle in bundles:
            safe_bundle = secure_filename(bundle)
            if not safe_bundle or safe_bundle != bundle:
                continue
            bundle_dir = os.path.join(ICON_FOLDER, bundle)
            if not os.path.isdir(bundle_dir):
                continue
            try:
                filenames = sorted(os.listdir(bundle_dir))
            except OSError as e:
                logging.error(f"Could not read icon dir for {bundle}: {e}")
                failed += 1
                items.append({"bundleIdentifier": bundle, "ext": None, "status": "scan_failed"})
                continue
            for filename in filenames:
                path = os.path.join(bundle_dir, filename)
                if not os.path.isfile(path) or not filename.startswith("icon."):
                    continue
                ext = filename.rsplit(".", 1)[1].lower() if "." in filename else ""
                safe_ext = secure_filename(ext)
                if filename != f"icon.{ext}" or not safe_ext or safe_ext != ext or ext not in ALLOWED_ICON_EXTENSIONS:
                    continue

                checked += 1
                try:
                    already_exists = icon_storage.exists(bundle, ext)
                except Exception as e:
                    logging.error(f"Error checking icon existence ({bundle}/{ext}): {str(e)}")
                    failed += 1
                    items.append({"bundleIdentifier": bundle, "ext": ext, "status": "failed"})
                    continue

                if already_exists:
                    skipped_existing += 1
                    items.append({"bundleIdentifier": bundle, "ext": ext, "status": "skipped_existing"})
                    continue

                if not apply:
                    would_upload += 1
                    items.append({"bundleIdentifier": bundle, "ext": ext, "status": "would_upload"})
                    continue

                try:
                    ok = icon_storage.put(path, bundle, ext)
                except Exception as e:
                    logging.error(f"Error uploading icon ({bundle}/{ext}): {str(e)}")
                    ok = False
                if ok:
                    uploaded += 1
                    items.append({"bundleIdentifier": bundle, "ext": ext, "status": "uploaded"})
                else:
                    failed += 1
                    items.append({"bundleIdentifier": bundle, "ext": ext, "status": "failed"})

    result = {
        "backend": "garage",
        "checked": checked,
        "would_upload": would_upload,
        "uploaded": uploaded,
        "skipped_existing": skipped_existing,
        "failed": failed,
        "items": items,
    }
    if checked == 0 and "note" not in result:
        result["note"] = ("No local icon files found to reconcile. Icons missing from "
                          "Garage that have no local copy must be re-uploaded from the Edit app dialog.")
    return result


@app.route('/api/icons/backfill', methods=['POST'])
@requires_auth
def backfill_icons():
    """Fill missing icons from the binaries: iOS apps from their newest
    hosted IPA, Android packages from their newest APK."""
    try:
        ios = source_manager.backfill_icons(base_url=resolve_base_url())
        android = android_repo.backfill_icons()
        return jsonify({"success": True, "ios": ios, "android": android})
    except Exception as e:
        logging.error(f"Error backfilling icons: {str(e)}")
        return jsonify({"success": False, "error": "Icon backfill failed"}), 400


@app.route('/api/icons/from-ipa', methods=['POST'])
@requires_auth
def icon_from_ipa():
    """Replace an iOS app's icon with the one in its newest IPA; later
    versions then keep it current. Admin only: it overrides an icon the
    operator chose."""
    try:
        bundle_id = ((request.get_json(silent=True) or {}).get('bundleIdentifier') or '').strip()
        if not bundle_id:
            return jsonify({"success": False, "error": "bundleIdentifier is required"}), 400
        ok, message = source_manager.icon_from_ipa(bundle_id, base_url=resolve_base_url())
        if ok is None:
            return jsonify({"success": False, "error": message}), 404
        if not ok:
            return jsonify({"success": False, "error": message}), 400
        return jsonify({"success": True, "message": message,
                        "iconURL": (source_manager.get_app(bundle_id) or {}).get('iconURL')})
    except Exception as e:
        logging.error(f"Error taking icon from IPA: {str(e)}")
        return jsonify({"success": False, "error": "Could not take the icon from the IPA"}), 500


@app.route('/api/reconcile-icons', methods=['POST'])
@requires_auth
def reconcile_icons():
    apply = bool((request.get_json(silent=True) or {}).get('apply'))
    try:
        return jsonify(_reconcile_icons(apply=apply))
    except Exception as e:
        logging.error(f"Icon reconcile error: {str(e)}")
        return jsonify({"error": "reconcile failed"}), 500


@app.route('/api/storage-selftest', methods=['POST'])
@requires_auth
def storage_selftest():
    """Write-read-delete round-trip against the active storage backend
    for both icon_storage and ipa_storage (plan 050). Distinguishes a 403
    ("forbidden") from a real 404/missing object, which exists()'s bool
    contract cannot do; each storage backend's selftest() docstring says
    how. Only touches a dedicated probe key, which is always deleted, and
    never mutates a real catalog object.
    """
    try:
        return jsonify({"icon": icon_storage.selftest(), "ipa": ipa_storage.selftest()})
    except Exception as e:
        logging.error(f"Storage self-test error: {str(e)}")
        return jsonify({"error": "self-test failed"}), 500


@app.route('/api/diagnostics', methods=['GET'])
@requires_auth
def diagnostics():
    # newest first, capped
    return jsonify({"entries": list(_DIAG_BUFFER)[::-1]})


# ---------------------------------------------------------------------------
# Certificate inspection (plans/086 section 8e).
#
# Validate and display only. The operator uploads a .p12 and .mobileprovision
# pair and gets back what it is, when it expires, which devices it covers, and
# whether the two files belong together. It reports two expiry dates, because
# the certificate and the profile expire independently. Nothing is signed or
# written, and the passphrase is never persisted or logged. plans/086 section
# 7 rejected server-side signing; this route answers the question that was
# being asked, which is whether a certificate is usable.
# ---------------------------------------------------------------------------

@app.route('/api/certificate/inspect', methods=['POST'])
@requires_auth
def inspect_certificate():
    p12_file = request.files.get('p12File')
    provision_file = request.files.get('provisionFile')
    if not p12_file or not p12_file.filename or not provision_file or not provision_file.filename:
        return jsonify({
            "ok": False,
            "reason": "MISSING_FILE",
            "error": "Both a .p12 and a .mobileprovision file are required.",
        }), 400

    # Read into memory: both files are small by definition, and a temp file
    # would leave key material on disk for no gain.
    p12_data = p12_file.read(certificate_inspection.MAX_P12_BYTES + 1)
    provision_data = provision_file.read(certificate_inspection.MAX_PROFILE_BYTES + 1)
    passphrase = request.form.get('p12Password') or ''
    try:
        inspection = certificate_inspection.inspect_pair(p12_data, provision_data, passphrase)
    except certificate_inspection.CertificateInspectionError as e:
        # The reason, never the exception chain: a crypto error message can
        # carry file structure the operator did not ask us to publish.
        return jsonify({"ok": False, "reason": e.reason, "error": e.message}), 400
    except Exception:
        logging.error("Certificate inspection failed", exc_info=False)
        return jsonify({
            "ok": False,
            "reason": "NOT_A_PKCS12",
            "error": "That certificate pair could not be inspected.",
        }), 400

    return jsonify(certificate_inspection.as_payload(inspection))


# ---------------------------------------------------------------------------
# Plan 073: Android / F-Droid repository routes.
#
# /fdroid/repo/<path> and /fdroid/qr are PUBLIC by contract, like the four
# iOS routes (/source.json, /ipas/..., /icons/..., /qr), because the F-Droid
# client sends no credentials. /api/android/status and /api/android/apps
# accept a session or an API token. The rest of /api/android/* is
# session-gated, like the rest of the admin API.
# ---------------------------------------------------------------------------

FDROID_REPO_MIME_TYPES = {
    'apk': 'application/vnd.android.package-archive',
    'jar': 'application/java-archive',
    'json': 'application/json',
}

# Maps the lowerCamel keys the UI/API accept to AndroidRepoManager's
# METADATA_KEYS (fdroidserver's own YAML key casing).
ANDROID_METADATA_FIELD_MAP = {
    "name": "Name",
    "summary": "Summary",
    "description": "Description",
    "authorName": "AuthorName",
    "website": "WebSite",
    "sourceCode": "SourceCode",
    "license": "License",
    "categories": "Categories",
}


def _android_metadata_fields_from(source):
    """Pick out and rename whichever metadata fields were supplied."""
    fields = {}
    for api_key, meta_key in ANDROID_METADATA_FIELD_MAP.items():
        val = source.get(api_key)
        if val:
            fields[meta_key] = val
    return fields


def _download_to_temp(url, suffix):
    """Stream a URL to a temp file under UPLOAD_FOLDER, honoring
    MAX_CONTENT_LENGTH. Returns the temp file path; raises ValueError on
    any failure (the temp file is removed first). It copies
    SourceManager.download_ipa_from_url's streaming logic but stays
    separate, because Android downloads are not IPAs and do not go through
    ipa_storage."""
    os.makedirs(UPLOAD_FOLDER, exist_ok=True)
    fd, filepath = tempfile.mkstemp(dir=UPLOAD_FOLDER, suffix=suffix)
    os.close(fd)
    try:
        logging.info(f"Downloading from: {url}")
        response = requests.get(url, stream=True, timeout=300)
        response.raise_for_status()
        total = 0
        limit = app.config.get("MAX_CONTENT_LENGTH") or (2 * 1024 * 1024 * 1024)
        deadline = time.monotonic() + DOWNLOAD_DEADLINE_SECONDS
        with open(filepath, 'wb') as f:
            for chunk in response.iter_content(chunk_size=1 << 20):
                if not chunk:
                    continue
                total += len(chunk)
                if time.monotonic() > deadline:
                    raise ValueError(f"Download took longer than {DOWNLOAD_DEADLINE_SECONDS}s")
                if total > limit:
                    raise ValueError(f"Download exceeded size limit of {limit} bytes")
                f.write(chunk)
        return filepath
    except Exception as e:
        if os.path.exists(filepath):
            try:
                os.remove(filepath)
            except OSError:
                pass
        raise ValueError(f"Failed to download from {url}: {e}")


# ---------------------------------------------------------------------------
# API tokens (session-only management) and the agent publish endpoint
# ---------------------------------------------------------------------------

@app.route('/api/tokens')
@requires_auth
def list_api_tokens():
    with _api_tokens_lock:
        return jsonify([_public_token(t) for t in _load_api_tokens()])


@app.route('/api/tokens', methods=['POST'])
@requires_auth
def create_api_token():
    data = request.get_json(silent=True) or {}
    name = data.get('name')
    name = name.strip() if isinstance(name, str) else ""
    if not name or len(name) > 80:
        return jsonify({"success": False, "error": "name is required (at most 80 characters)"}), 400
    apps = data.get('apps') or []
    if isinstance(apps, str):
        apps = [a.strip() for a in apps.replace('\n', ',').split(',') if a.strip()]
    if (not isinstance(apps, list) or len(apps) > 100
            or any(not isinstance(a, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,255}", a) for a in apps)):
        return jsonify({"success": False, "error": "apps must be a list of bundle IDs / package names"}), 400
    kind = data.get('kind') or "publish"
    if kind not in ("publish", "backup"):
        return jsonify({"success": False, "error": "kind must be publish or backup"}), 400
    if kind == "backup" and not apps:
        return jsonify({"success": False, "error": "A backup token must be limited to the apps it backs up"}), 400
    days = data.get('expiresInDays')
    expires = None
    if days not in (None, ""):
        try:
            days = int(days)
        except (TypeError, ValueError):
            days = 0
        if not 1 <= days <= 3650:
            return jsonify({"success": False, "error": "expiresInDays must be 1-3650"}), 400
        expires = _utc_iso(datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=days))
    token = API_TOKEN_PREFIX + secrets.token_urlsafe(32)
    entry = {
        "id": uuid.uuid4().hex[:12],
        "name": name,
        "hash": _hash_token(token),
        "prefix": token[:len(API_TOKEN_PREFIX) + 6],
        "created": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "lastUsed": None,
        "apps": sorted(set(apps)) or None,
        "expires": expires,
        "kind": kind,
    }
    with _api_tokens_lock:
        tokens = _load_api_tokens()
        if len(tokens) >= 100:
            return jsonify({"success": False, "error": "Too many tokens; revoke some first"}), 400
        tokens.append(entry)
        _save_api_tokens(tokens)
    return jsonify({"success": True, "token": token, **_public_token(entry)})


@app.route('/api/tokens/revoke', methods=['POST'])
@requires_auth
def revoke_api_token():
    data = request.get_json(silent=True) or {}
    token_id = data.get('id')
    with _api_tokens_lock:
        tokens = _load_api_tokens()
        kept = [t for t in tokens if t.get("id") != token_id]
        if len(kept) == len(tokens):
            return jsonify({"success": False, "error": "Token not found"}), 404
        _save_api_tokens(kept)
    return jsonify({"success": True})


# ---------------------------------------------------------------------------
# Device backups (plan 088) are settings that an app on the operator's own phone
# keeps here. The layout is device-backups/<app>/<device>/<UTC stamp>[.NNN].zip,
# each with a .sha256 beside it, plus device.json for the device's label. The
# archive's contents are up to the app. The server only checks that it is a zip
# that unpacks within bounds, so a phone restoring it can't be handed a path
# that escapes.
# ---------------------------------------------------------------------------

_BACKUP_APP_RE = re.compile(r'^[A-Za-z0-9_-][A-Za-z0-9._-]{0,254}$')
_BACKUP_DEVICE_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')
_BACKUP_SNAPSHOT_RE = re.compile(r'^(\d{8}T\d{6}Z)(?:\.(\d{3}))?\.zip$')
DEVICE_BACKUP_MAX_ENTRIES = 20000
DEVICE_BACKUP_MAX_UNPACKED = 1024 * 1024 * 1024
_device_backups_lock = threading.Lock()


class _BackupTooLarge(Exception):
    pass


def _device_backup_dir(app_id, device_id=None):
    """The folder for an app, or one of its devices. The patterns admit no
    separators and no leading dot, so the result stays inside the root."""
    if not _BACKUP_APP_RE.fullmatch(app_id or ""):
        raise ValueError("Invalid app ID")
    parts = [os.path.realpath(DEVICE_BACKUP_FOLDER), app_id]
    if device_id is not None:
        if not _BACKUP_DEVICE_RE.fullmatch(device_id or ""):
            raise ValueError("Invalid device ID: letters, digits, '.', '_' or '-', at most 64")
        parts.append(device_id)
    return os.path.join(*parts)


def _backup_scope_refusal(app_id):
    return jsonify({"success": False, "id": app_id,
                    "error": f"This token may only back up: {', '.join(g.api_token['apps'])}"}), 403


def _snapshot_created(name):
    stamp = _BACKUP_SNAPSHOT_RE.fullmatch(name).group(1)
    return _utc_iso(datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc))


def _snapshot_order(name):
    m = _BACKUP_SNAPSHOT_RE.fullmatch(name)
    return (m.group(1), int(m.group(2) or 0))


def _device_snapshots(device_dir):
    """Newest first. A missing .sha256 (a hand-copied file) is recomputed."""
    try:
        names = [n for n in os.listdir(device_dir) if _BACKUP_SNAPSHOT_RE.fullmatch(n)]
    except FileNotFoundError:
        return []
    snapshots = []
    for name in sorted(names, key=_snapshot_order, reverse=True):
        path = os.path.join(device_dir, name)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            with open(path + ".sha256") as f:
                digest = f.read().strip()
        except OSError:
            digest = ""
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            digest = _sha256_file(path)
        snapshots.append({"name": name, "created": _snapshot_created(name),
                          "size": os.path.getsize(path), "sha256": digest})
    return snapshots


def _read_device_info(device_dir):
    try:
        with open(os.path.join(device_dir, "device.json")) as f:
            info = json.load(f)
        return info if isinstance(info, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_device_info(device_dir, label):
    info = _read_device_info(device_dir)
    if label:
        info["label"] = label
    info["lastSeen"] = _utc_iso(datetime.now(timezone.utc).replace(microsecond=0))
    tmp = os.path.join(device_dir, ".device.json.tmp")
    with open(tmp, "w") as f:
        json.dump(info, f, indent=2)
    os.replace(tmp, os.path.join(device_dir, "device.json"))


def _clean_backup_label(value):
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", "", value)).strip()[:80]


def _device_summaries(app_dir):
    try:
        names = sorted(os.listdir(app_dir))
    except FileNotFoundError:
        return []
    devices = []
    for name in names:
        device_dir = os.path.join(app_dir, name)
        if not _BACKUP_DEVICE_RE.fullmatch(name) or os.path.islink(device_dir) or not os.path.isdir(device_dir):
            continue
        snapshots = _device_snapshots(device_dir)
        devices.append({
            "id": name,
            "label": _read_device_info(device_dir).get("label") or name,
            "snapshots": len(snapshots),
            "lastBackup": snapshots[0]["created"] if snapshots else None,
            "size": sum(s["size"] for s in snapshots),
        })
    return devices


def _check_backup_zip(path):
    """A zip that a phone can unpack without a path escaping its target."""
    try:
        with zipfile.ZipFile(path) as z:
            infos = z.infolist()
    except (zipfile.BadZipFile, OSError):
        raise ValueError("The backup is not a zip archive")
    if len(infos) > DEVICE_BACKUP_MAX_ENTRIES:
        raise ValueError(f"The backup has more than {DEVICE_BACKUP_MAX_ENTRIES} entries")
    if sum(i.file_size for i in infos) > DEVICE_BACKUP_MAX_UNPACKED:
        raise ValueError("The backup unpacks to more than 1 GiB")
    for info in infos:
        name = info.filename
        if (not name or name.startswith("/") or "\\" in name or "\x00" in name
                or any(part == ".." for part in name.split("/"))):
            raise ValueError(f"Unsafe path in the backup: {name[:80]!r}")


def _save_backup_upload(upload):
    """Stream the upload to a temp file beside the backups, refusing it past
    DEVICE_BACKUP_MAX_BYTES. Returns (path, sha256, size)."""
    os.makedirs(DEVICE_BACKUP_FOLDER, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=DEVICE_BACKUP_FOLDER, prefix=".upload-", suffix=".zip")
    digest, total = hashlib.sha256(), 0
    try:
        with os.fdopen(fd, "wb") as out:
            for chunk in iter(lambda: upload.stream.read(1 << 20), b""):
                total += len(chunk)
                if total > DEVICE_BACKUP_MAX_BYTES:
                    raise _BackupTooLarge()
                digest.update(chunk)
                out.write(chunk)
        if total == 0:
            raise ValueError("The backup is empty")
        _check_backup_zip(temp_path)
    except BaseException:
        os.remove(temp_path)
        raise
    return temp_path, digest.hexdigest(), total


@app.route('/api/device-backups')
@requires_auth
def device_backups_overview():
    """Session only: every app's devices, for the admin UI."""
    if not DEVICE_BACKUPS:
        return jsonify({"success": True, "enabled": False, "apps": []})
    root = os.path.realpath(DEVICE_BACKUP_FOLDER)
    try:
        names = sorted(os.listdir(root))
    except FileNotFoundError:
        names = []
    apps = [{"id": name, "devices": _device_summaries(os.path.join(root, name))}
            for name in names
            if _BACKUP_APP_RE.fullmatch(name) and os.path.isdir(os.path.join(root, name))
            and not os.path.islink(os.path.join(root, name))]
    return jsonify({"success": True, "enabled": True, "apps": apps})


@app.route('/api/device-backups/<app_id>')
@requires_backup
def list_backup_devices(app_id):
    if not _token_may_touch(app_id):
        return _backup_scope_refusal(app_id)
    try:
        return jsonify({"success": True, "id": app_id, "devices": _device_summaries(_device_backup_dir(app_id))})
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400


@app.route('/api/device-backups/<app_id>/<device_id>')
@requires_backup
def list_device_backups(app_id, device_id):
    if not _token_may_touch(app_id):
        return _backup_scope_refusal(app_id)
    try:
        device_dir = _device_backup_dir(app_id, device_id)
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    return jsonify({"success": True, "id": device_id,
                    "label": _read_device_info(device_dir).get("label") or device_id,
                    "snapshots": _device_snapshots(device_dir)})


@app.route('/api/device-backups/<app_id>/<device_id>', methods=['POST'])
@requires_backup
def upload_device_backup(app_id, device_id):
    """Multipart `file` (a zip) and an optional `label`. The same bytes as the
    newest snapshot are not stored again (a daily backup of unchanged settings
    is a no-op). Beyond DEVICE_BACKUP_KEEP, the oldest are deleted."""
    if not _token_may_touch(app_id):
        return _backup_scope_refusal(app_id)
    temp_path = None
    try:
        device_dir = _device_backup_dir(app_id, device_id)
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            return jsonify({"success": False, "error": "Send the backup as a multipart `file`"}), 400
        label = _clean_backup_label(request.form.get("label"))
        temp_path, digest, size = _save_backup_upload(upload)
        with _device_backups_lock:
            app_dir = os.path.dirname(device_dir)
            if (not os.path.isdir(device_dir)
                    and len(_device_summaries(app_dir)) >= DEVICE_BACKUP_MAX_DEVICES):
                raise ValueError(f"{app_id} already backs up {DEVICE_BACKUP_MAX_DEVICES} devices; "
                                 "delete one in the admin UI first")
            os.makedirs(device_dir, exist_ok=True)
            snapshots = _device_snapshots(device_dir)
            if snapshots and snapshots[0]["sha256"] == digest:
                _write_device_info(device_dir, label)
                return jsonify({"success": True, "unchanged": True, "snapshot": snapshots[0]})
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            name = f"{stamp}.zip"
            # Newer than the newest even within one second, so order follows upload order.
            if snapshots and _snapshot_order(snapshots[0]["name"])[0] >= stamp:
                stamp, seq = _snapshot_order(snapshots[0]["name"])
                if seq >= 999:
                    raise ValueError("Too many backups this second")
                name = f"{stamp}.{seq + 1:03d}.zip"
            path = os.path.join(device_dir, name)
            with open(path + ".sha256", "w") as f:
                f.write(digest + "\n")
            os.replace(temp_path, path)
            temp_path = None
            for stale in _device_snapshots(device_dir)[DEVICE_BACKUP_KEEP:]:
                for leftover in (stale["name"], stale["name"] + ".sha256"):
                    try:
                        os.remove(os.path.join(device_dir, leftover))
                    except OSError as e:
                        logging.warning(f"Could not prune device backup {leftover}: {e}")
            _write_device_info(device_dir, label)
        snapshot = {"name": name, "created": _snapshot_created(name), "size": size, "sha256": digest}
        return jsonify({"success": True, "unchanged": False, "snapshot": snapshot})
    except _BackupTooLarge:
        return jsonify({"success": False,
                        "error": f"The backup is larger than DEVICE_BACKUP_MAX_BYTES ({DEVICE_BACKUP_MAX_BYTES} bytes)"}), 413
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        logging.error(f"Error storing a device backup: {e}")
        return jsonify({"success": False, "error": "Backup failed"}), 500
    finally:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)


@app.route('/api/device-backups/<app_id>/<device_id>/<name>')
@requires_backup
def download_device_backup(app_id, device_id, name):
    if not _token_may_touch(app_id):
        return _backup_scope_refusal(app_id)
    try:
        device_dir = _device_backup_dir(app_id, device_id)
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    snapshot = next((s for s in _device_snapshots(device_dir) if s["name"] == name), None)
    if snapshot is None:
        return jsonify({"success": False, "error": "Backup not found"}), 404
    response = send_file(os.path.join(device_dir, name), mimetype="application/zip", as_attachment=True,
                         download_name=f"{app_id}-{device_id}-{name}")
    response.headers["X-Content-SHA256"] = snapshot["sha256"]
    return response


@app.route('/api/device-backups/<app_id>/<device_id>/<name>', methods=['DELETE'])
@requires_auth
def delete_device_backup(app_id, device_id, name):
    """Session only, like every delete."""
    if not DEVICE_BACKUPS:
        return jsonify({"success": False, "error": "Device backups are turned off"}), 404
    try:
        device_dir = _device_backup_dir(app_id, device_id)
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    with _device_backups_lock:
        if not any(s["name"] == name for s in _device_snapshots(device_dir)):
            return jsonify({"success": False, "error": "Backup not found"}), 404
        os.remove(os.path.join(device_dir, name))
        try:
            os.remove(os.path.join(device_dir, name + ".sha256"))
        except FileNotFoundError:
            pass
    return jsonify({"success": True})


@app.route('/api/device-backups/<app_id>/<device_id>', methods=['DELETE'])
@requires_auth
def delete_backup_device(app_id, device_id):
    """Session only: a device and every snapshot it kept."""
    if not DEVICE_BACKUPS:
        return jsonify({"success": False, "error": "Device backups are turned off"}), 404
    try:
        device_dir = _device_backup_dir(app_id, device_id)
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    with _device_backups_lock:
        if os.path.islink(device_dir) or not os.path.isdir(device_dir):
            return jsonify({"success": False, "error": "Device not found"}), 404
        shutil.rmtree(device_dir)
    return jsonify({"success": True})


def _sniff_platform(path, filename):
    """'ios' / 'android' from the archive layout, falling back to the
    extension (an unreadable archive is then rejected by the inspector)."""
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
    except (zipfile.BadZipFile, OSError, ValueError):
        names = []
    if "AndroidManifest.xml" in names:
        return "android"
    if any(n.startswith("Payload/") and ".app/" in n for n in names):
        return "ios"
    ext = filename.lower().rsplit('.', 1)[-1] if '.' in filename else ''
    return {"apk": "android", "ipa": "ios"}.get(ext)


def _truthy(value, default):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("false", "0", "no", "off")


# App-level fields an agent may set: (request key, max length). URLs are
# checked separately. Categories may be a list or a comma-separated string.
_DETAIL_FIELDS = (("name", 50), ("developerName", 100), ("summary", 80), ("description", 4000),
                  ("license", 100), ("website", 2048), ("sourceCode", 2048))


def _read_details(src):
    """Validated app-detail fields present in a form or JSON body. Absent or
    blank fields are left out, so an update never blanks what it wasn't sent."""
    out = {}
    for key, limit in _DETAIL_FIELDS:
        value = src.get(key)
        value = value.strip() if isinstance(value, str) else ""
        if not value:
            continue
        if len(value) > limit:
            raise ValueError(f"{key} must be at most {limit} characters")
        if key in ("website", "sourceCode") and urlparse(value).scheme not in ("http", "https"):
            raise ValueError(f"{key} must be an http(s) URL")
        out[key] = value
    cats = src.getlist("categories") if hasattr(src, "getlist") else src.get("categories")
    if isinstance(cats, list) and len(cats) == 1 and isinstance(cats[0], str):
        cats = cats[0]
    if isinstance(cats, str):
        cats = [c.strip() for c in cats.split(",") if c.strip()]
    if cats:
        if not isinstance(cats, list) or any(not isinstance(c, str) or len(c) > 50 for c in cats) or len(cats) > 10:
            raise ValueError("categories must be up to 10 names of at most 50 characters")
        out["categories"] = cats
    return out


def _derived_summary(details):
    """F-Droid lists show Summary, not Description; an app created with only a
    description would otherwise show a blank line under its name."""
    if details.get("summary") or not details.get("description"):
        return details.get("summary", "")
    first = details["description"].strip().splitlines()[0].strip()
    return first if len(first) <= 80 else first[:79].rstrip() + "…"


def _android_fields(details):
    mapping = {"name": "Name", "summary": "Summary", "description": "Description", "developerName": "AuthorName",
               "website": "WebSite", "sourceCode": "SourceCode", "license": "License", "categories": "Categories"}
    return {meta: details[key] for key, meta in mapping.items() if details.get(key)}


def _ios_fields(details):
    mapping = {"name": "name", "developerName": "developerName", "description": "localizedDescription",
               "summary": "subtitle"}
    return {meta: details[key] for key, meta in mapping.items() if details.get(key)}


def _already_present_ios(result, inspection, name):
    """The version is published already, so nothing is stored. Its binary
    still states the permissions it needs, so declare any the app lacks.
    Sending the same IPA again then fixes a source published before
    Feather read entitlements."""
    bundle_id, version = result["id"], result["version"]
    ok, added = source_manager.declare_permissions(bundle_id, inspection)
    if not ok:
        return jsonify({**result, "success": False,
                        "error": f"Failed to declare the permissions of {bundle_id} {version}"}), 503
    body = {**result, "success": True, "added": False, "permissionsAdded": added,
            "message": f"Already present: {bundle_id} {version}"
                       + (f"; declared {', '.join(added)}" if added else "")}
    if name is not None:
        body["name"] = name
    return jsonify(body), 200


def _publish_ios(tmp_path, opts, base_url):
    try:
        inspection = inspect_ipa(tmp_path, "IPA")
    except IpaInspectionError as e:
        raise ValueError(str(e))
    bundle_id, version = inspection.bundle_identifier, inspection.version
    if not _token_may_touch(bundle_id):
        return _scope_refusal(bundle_id)
    result = {"platform": "ios", "id": bundle_id, "version": version,
              "build": inspection.build_version, "created": False, "warnings": []}
    existing = source_manager.get_app(bundle_id)
    if existing and any(isinstance(v, dict) and v.get('version') == version for v in existing.get('versions', [])):
        return _already_present_ios(result, inspection, existing.get("name"))
    if not existing and not opts["createIfMissing"]:
        return jsonify({**result, "success": False,
                        "error": f"{bundle_id} is not in the catalogue and createIfMissing is false"}), 404
    details = opts["details"]
    ignored = [k for k in details if k not in ("name", "developerName", "summary", "description")]
    if ignored:
        result["warnings"].append(f"iOS sources have no {', '.join(ignored)}; ignored")

    with open(tmp_path, "rb") as fh:
        fs = FileStorage(stream=fh, filename="app.ipa")
        if existing:
            ok, message = source_manager.add_version(bundle_id, {
                "version": version,
                "buildVersion": inspection.build_version,
                "minOSVersion": inspection.minimum_os_version,
                "localizedDescription": opts["whatsNew"],
            }, ipa_file=fs, base_url=base_url)
        else:
            new_app = {
                "name": details.get("name") or inspection.name or bundle_id,
                "bundleIdentifier": bundle_id,
                "developerName": details.get("developerName") or "Unknown",
                "localizedDescription": details.get("description", ""),
                "subtitle": _derived_summary(details),
                "version": version,
                "buildVersion": inspection.build_version,
                "minOSVersion": inspection.minimum_os_version,
                "versionDescription": opts["whatsNew"],
            }
            if inspection.privacy:
                new_app["appPermissions"] = {"entitlements": [], "privacy": inspection.privacy}
            ok, message = source_manager.add_app_manual(new_app, ipa_file=fs, base_url=base_url)
            result["created"] = ok
    if ok and ALREADY_PRESENT in message:
        # A concurrent retry stored it first; give the same answer as the early check.
        return _already_present_ios({**result, "created": False}, inspection, None)
    if not ok:
        # Save/load failures are the server's (disk, Garage). Saying so makes
        # a client retry instead of treating it as a bad upload.
        server_side = message.startswith(("Failed to save", "Failed to load", "Failed to download"))
        return jsonify({**result, "success": False, "error": message}), 503 if server_side else 400
    if existing and details:
        result["warnings"].append("App details are only set when an app is created; use update_app / "
                                  "POST /api/app-details to change them")

    app_info = source_manager.get_app(bundle_id) or {}
    entry = next((v for v in app_info.get("versions", []) if v.get("version") == version), {})
    notify("add_version" if existing else "add_app",
           f"Published via API: {app_info.get('name', bundle_id)} ({bundle_id}) {version}\n{base_url}/source.json")
    pruned = [{"version": v} for v in (getattr(source_manager, "pruned_versions", None) or [])] if existing else []
    return jsonify({**result, "success": True, "added": True, "name": app_info.get("name"),
                    "downloadURL": entry.get("downloadURL"), "size": entry.get("size"), "pruned": pruned,
                    "message": message}), 200


def _publish_android(tmp_path, opts, base_url):
    info = _inspect_apk(tmp_path)
    package = info["package"]
    if not _token_may_touch(package):
        return _scope_refusal(package)
    result = {"platform": "android", "id": package, "version": info["version_name"],
              "build": info["version_code"], "created": False, "warnings": []}
    if info.get("debuggable"):
        if APK_REJECT_DEBUGGABLE:
            return jsonify({**result, "success": False,
                            "error": "APK is debuggable (android:debuggable=true); upload a release build"}), 400
        result["warnings"].append(
            "APK is debuggable (android:debuggable=true): anyone with the device can read the app's private "
            "data over adb. Publish a release build.")
    known = os.path.exists(android_repo.metadata_path(package))
    if not known and not opts["createIfMissing"]:
        return jsonify({**result, "success": False,
                        "error": f"{package} is not in the repo and createIfMissing is false"}), 404
    details = opts["details"]
    fields = {}
    if not known:
        fields = android_repo.validate_metadata(_android_fields({**details, "summary": _derived_summary(details)}))
    already = os.path.exists(android_repo.apk_path(package, info["version_code"]))
    if opts["whatsNew"] and not already:
        # Written before the APK lands so the rebuild that publishes the
        # version already sees its notes.
        android_repo.write_changelog(package, info["version_code"], opts["whatsNew"])
    added, stored = android_repo.add_apk(tmp_path, expected_package=package)
    url = f"{base_url}/fdroid/repo/{android_repo.apk_filename(package, info['version_code'])}"
    if not added:
        return jsonify({**result, "success": True, "added": False, "downloadURL": url,
                        "message": f"Already present: {package} versionCode {info['version_code']}"}), 200
    if fields:
        android_repo.write_metadata(package, fields)
    elif details:
        result["warnings"].append("App details are only set when an app is created; use update_app / "
                                  "POST /api/app-details to change them")
    notify("android_add_apk", f"Published via API: {package} {info['version_name']}")
    return jsonify({**result, "success": True, "added": True, "created": not known, "downloadURL": url,
                    "pending": True, "name": details.get("name") or info.get("app_name"),
                    "pruned": stored.get("pruned", []),
                    "message": f"Added {package} versionCode {info['version_code']}; "
                               "the F-Droid index rebuilds on the sidecar's next pass"}), 200


def _request_fields():
    is_multipart = bool(request.content_type and 'multipart/form-data' in request.content_type)
    src = request.form if is_multipart else (request.get_json(silent=True) or {})
    if not hasattr(src, "get"):
        raise ValueError("Expected a JSON object or multipart form")
    return is_multipart, src


@app.route('/api/publish', methods=['POST'])
@requires_publish
def publish():
    """One call for agents and CI: upload (multipart `file`) or point at a
    `url` of an .ipa or .apk. Platform, bundle ID / package, and version come
    from the file itself. New apps are created unless createIfMissing=false;
    app details apply only when an app is created (see /api/app-details)."""
    temp_path = None
    try:
        is_multipart, src = _request_fields()
        whats_new = src.get("whatsNew")
        whats_new = whats_new.strip() if isinstance(whats_new, str) else ""
        if len(whats_new) > 4000:
            raise ValueError("whatsNew must be at most 4000 characters")
        opts = {
            "details": _read_details(src),
            "whatsNew": whats_new,
            "createIfMissing": _truthy(src.get("createIfMissing"), True),
        }
        upload = None
        if is_multipart:
            upload = next((request.files[k] for k in ("file", "ipaFile", "apkFile")
                           if k in request.files and request.files[k].filename), None)
        url = src.get("url")
        url = url.strip() if isinstance(url, str) else ""

        os.makedirs(UPLOAD_FOLDER, exist_ok=True)
        if upload is not None:
            filename = upload.filename
            fd, temp_path = tempfile.mkstemp(dir=UPLOAD_FOLDER, suffix=".upload")
            os.close(fd)
            upload.save(temp_path)
        elif url:
            if g.get("api_token") is not None:
                # A server-side fetch on a token's behalf would let any token
                # holder, including an app-scoped one, reach hosts only the
                # server can see (LAN, localhost, metadata endpoints) and read
                # back what answered. Tokens upload; the MCP server downloads
                # `url` on the agent's machine and uploads it.
                return jsonify({"success": False, "error": "url is not accepted with an API token; "
                                "download the file and upload it (the MCP server does this for you)"}), 400
            if len(url) > 2048 or urlparse(url).scheme not in ("http", "https"):
                return jsonify({"success": False, "error": "url must be an http(s) URL"}), 400
            filename = os.path.basename(urlparse(url).path)
            temp_path = _download_to_temp(url, ".upload")
        else:
            return jsonify({"success": False, "error": "Send a multipart `file` or a `url`"}), 400

        platform = _sniff_platform(temp_path, filename)
        if platform is None:
            return jsonify({"success": False, "error": "Not an .ipa or .apk"}), 400
        publisher = _publish_ios if platform == "ios" else _publish_android
        return publisher(temp_path, opts, resolve_base_url())
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except HTTPException:
        raise                    # e.g. 413 RequestEntityTooLarge keeps its own status
    except Exception as e:
        logging.error(f"Error publishing via API: {e}")
        return jsonify({"success": False, "error": "Publish failed"}), 500
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


@app.route('/api/app-details', methods=['POST'])
@requires_publish
def update_app_details():
    """Change an existing app's details (iOS or Android, found by `id`).
    Only the fields sent are changed."""
    try:
        _is_multipart, src = _request_fields()
        app_id = src.get("id")
        app_id = app_id.strip() if isinstance(app_id, str) else ""
        if not app_id:
            return jsonify({"success": False, "error": "id is required"}), 400
        if not _token_may_touch(app_id):
            return _scope_refusal(app_id)
        details = _read_details(src)
        whats_new = src.get("whatsNew")
        whats_new = whats_new.strip() if isinstance(whats_new, str) else ""
        notes_version = src.get("version")
        notes_version = str(notes_version).strip() if notes_version not in (None, "") else ""
        if len(whats_new) > 4000:
            raise ValueError("whatsNew must be at most 4000 characters")
        if whats_new and not notes_version:
            raise ValueError("version is required with whatsNew (iOS version string or Android versionCode)")
        if not details and not whats_new:
            return jsonify({"success": False, "error": "Nothing to update"}), 400
        warnings = []
        platform = src.get("platform")
        platform = platform.strip().lower() if isinstance(platform, str) else ""
        if platform not in ("", "ios", "android"):
            raise ValueError("platform must be 'ios' or 'android'")
        on_ios = bool(source_manager.get_app(app_id))
        on_android = bool(ANDROID_PACKAGE_RE.match(app_id)) and os.path.exists(android_repo.metadata_path(app_id))
        if not platform and on_ios and on_android:
            # Cross-platform apps often share one reverse-DNS ID; guessing
            # silently sent every Android update to the iOS entry.
            return jsonify({"success": False, "id": app_id,
                            "error": f"{app_id} exists on iOS and Android; send platform 'ios' or 'android'"}), 409
        if platform == "ios" and not on_ios or platform == "android" and not on_android:
            return jsonify({"success": False, "error": f"No {platform} app with id {app_id!r}"}), 404
        if on_ios and platform != "android":
            if whats_new:
                ok, message = source_manager.set_version_notes(app_id, notes_version, whats_new)
                if not ok:
                    return jsonify({"success": False, "error": message}), 404
            if not details:
                return jsonify({"success": True, "platform": "ios", "id": app_id, "warnings": warnings,
                                "app": source_manager.get_app(app_id)})
            ignored = [k for k in details if k not in ("name", "developerName", "summary", "description")]
            if ignored:
                warnings.append(f"iOS sources have no {', '.join(ignored)}; ignored")
            ok, message = source_manager.update_app(app_id, _ios_fields(details), base_url=resolve_base_url())
            if not ok:
                return jsonify({"success": False, "error": message}), 400
            return jsonify({"success": True, "platform": "ios", "id": app_id, "warnings": warnings,
                            "app": source_manager.get_app(app_id)})
        if on_android:
            if whats_new:
                if not notes_version.isdigit() or not os.path.exists(android_repo.apk_path(app_id, int(notes_version))):
                    return jsonify({"success": False,
                                    "error": f"versionCode {notes_version} of {app_id} is not published"}), 404
                android_repo.write_changelog(app_id, int(notes_version), whats_new)
            if details:
                android_repo.write_metadata(app_id, _android_fields(details))
            else:
                android_repo.request_update()
            return jsonify({"success": True, "platform": "android", "id": app_id, "warnings": warnings,
                            "pending": True, "metadata": android_repo.read_metadata(app_id)})
        return jsonify({"success": False, "error": f"No app with id {app_id!r}"}), 404
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except HTTPException:
        raise                    # e.g. 413 RequestEntityTooLarge keeps its own status
    except Exception as e:
        logging.error(f"Error updating app details via API: {e}")
        return jsonify({"success": False, "error": "Update failed"}), 500


@app.route('/fdroid/repo/<path:filename>')
def fdroid_repo_file(filename):
    """Serve the F-Droid repo (index, jars, APKs, icons) that the
    fdroid-index sidecar builds. It must stay public, because the F-Droid
    client sends no credentials. send_from_directory rejects path traversal on
    its own (safe_join), so a crafted "../..." filename 404s here too."""
    try:
        if (apk_storage is not None and ANDROID_APK_FILENAME_RE.match(filename) and "/" not in filename
                and os.path.exists(os.path.join(FDROID_REPO_DIR, filename)) and apk_storage.exists(filename)):
            return redirect(apk_storage.public_url(filename), code=302)
        ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
        mimetype = FDROID_REPO_MIME_TYPES.get(ext)
        if mimetype:
            return send_from_directory(FDROID_REPO_DIR, filename, mimetype=mimetype)
        return send_from_directory(FDROID_REPO_DIR, filename)
    except Exception as e:
        logging.error(f"Error serving fdroid repo file: {str(e)}")
        return jsonify({"error": "Not found"}), 404


@app.route('/fdroid/qr')
def fdroid_qr():
    try:
        subscribe_url = android_repo.status().get('subscribe_url')
        if not subscribe_url:
            return jsonify({"error": "F-Droid repo not initialised — start the fdroid-index service"}), 503

        if subscribe_url.startswith('https://'):
            qr_url = 'fdroidrepos://' + subscribe_url[len('https://'):]
        elif subscribe_url.startswith('http://'):
            qr_url = 'fdroidrepo://' + subscribe_url[len('http://'):]
        else:
            qr_url = subscribe_url

        qr = qrcode.QRCode(version=1, box_size=10, border=5)
        qr.add_data(qr_url)
        qr.make(fit=True)

        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format='PNG')
        buf.seek(0)

        return send_file(buf, mimetype='image/png')
    except Exception as e:
        logging.error(f"Android QR generation error: {str(e)}")
        return jsonify({"error": "QR generation failed"}), 500


@app.route('/api/android/status')
@requires_publish
def android_status():
    try:
        return jsonify(android_repo.status(sync_url=True))
    except Exception as e:
        logging.error(f"Error getting Android repo status: {str(e)}")
        return jsonify({"error": "Android repo status unavailable"}), 500


@app.route('/api/android/apps')
@requires_publish
def android_apps():
    try:
        return jsonify(android_repo.list_apps())
    except Exception as e:
        logging.error(f"Error listing Android apps: {str(e)}")
        return jsonify({"error": "Android apps unavailable"}), 500


@app.route('/api/android/add-apk', methods=['POST'])
@requires_auth
def android_add_apk():
    temp_path = None
    try:
        apk_file = request.files.get('apkFile')
        download_from_url = request.form.get('downloadFromUrl', 'false').lower() == 'true'
        download_url = request.form.get('downloadURL', '')
        package_hint = request.form.get('package') or None

        if apk_file and apk_file.filename:
            if not apk_file.filename.lower().endswith('.apk'):
                return jsonify({"success": False, "error": "File must be a .apk"}), 400
            os.makedirs(UPLOAD_FOLDER, exist_ok=True)
            fd, temp_path = tempfile.mkstemp(dir=UPLOAD_FOLDER, suffix='.apk')
            os.close(fd)
            apk_file.save(temp_path)
        elif download_from_url:
            if not download_url:
                return jsonify({"success": False, "error": "downloadURL is required when downloadFromUrl is set"}), 400
            if not download_url.lower().split('?')[0].endswith('.apk'):
                return jsonify({"success": False, "error": "downloadURL must point to a .apk"}), 400
            temp_path = _download_to_temp(download_url, '.apk')
        else:
            return jsonify({"success": False, "error": "Either an APK file or downloadFromUrl is required"}), 400

        fields = _android_metadata_fields_from(request.form)
        fields = android_repo.validate_metadata(fields)
        success, result = android_repo.add_apk(temp_path, expected_package=package_hint)

        if not success:
            return jsonify({
                "success": True,
                "added": False,
                "message": f"Already present: {result['package']} versionCode {result['version_code']}",
                "package": result["package"],
                "versionCode": result["version_code"],
            })

        if fields:
            android_repo.write_metadata(result["package"], fields)

        notify("android_add_apk", f"New Android APK published: {result['package']} {result['version_name']}")
        return jsonify({
            "success": True,
            "added": True,
            "message": f"Added {result['package']} version {result['version_code']}",
            "package": result["package"],
            "versionCode": result["version_code"],
            "pending": True,
            "warnings": ["APK is debuggable (android:debuggable=true): publish a release build"]
                        if result.get("debuggable") else [],
        })
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        logging.error(f"Error adding APK: {str(e)}")
        return jsonify({"success": False, "error": "Failed to add APK"}), 400
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


@app.route('/api/android/update-app', methods=['POST'])
@requires_auth
def android_update_app():
    try:
        data = request.get_json() if request.is_json else {}
        package = data.get('package')
        if not package:
            return jsonify({"success": False, "error": "package is required"}), 400
        fields = _android_metadata_fields_from(data)
        android_repo.write_metadata(package, fields)
        return jsonify({"success": True, "message": f"Updated metadata for {package}"})
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        logging.error(f"Error updating Android app metadata: {str(e)}")
        return jsonify({"success": False, "error": "Failed to update Android app"}), 400


@app.route('/api/android/delete-version', methods=['POST'])
@requires_auth
def android_delete_version():
    try:
        data = request.get_json() if request.is_json else {}
        package = data.get('package')
        version_code = data.get('versionCode')
        if not package or version_code is None:
            return jsonify({"success": False, "error": "package and versionCode are required"}), 400
        removed = android_repo.delete_version(package, version_code)
        if not removed:
            return jsonify({"success": False, "error": "Version not found"}), 404
        return jsonify({"success": True, "message": f"Deleted {package} version {version_code}"})
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        logging.error(f"Error deleting Android version: {str(e)}")
        return jsonify({"success": False, "error": "Failed to delete Android version"}), 400


@app.route('/api/android/delete-app', methods=['POST'])
@requires_auth
def android_delete_app():
    try:
        data = request.get_json() if request.is_json else {}
        package = data.get('package')
        if not package:
            return jsonify({"success": False, "error": "package is required"}), 400
        removed = android_repo.delete_app(package)
        if not removed:
            return jsonify({"success": False, "error": "App not found"}), 404
        _forget_app_links("android", package)
        return jsonify({"success": True, "message": f"Deleted {package}"})
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        logging.error(f"Error deleting Android app: {str(e)}")
        return jsonify({"success": False, "error": "Failed to delete Android app"}), 400


@app.route('/api/android/repo-config', methods=['POST'])
@requires_auth
def android_repo_config():
    try:
        data = request.get_json() if request.is_json else {}
        name = data.get('name') or 'Feather Android'
        description = data.get('description', '')
        android_repo.write_repo_config(name, description)
        return jsonify({"success": True, "message": "Repository configuration updated"})
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        logging.error(f"Error updating Android repo config: {str(e)}")
        return jsonify({"success": False, "error": "Failed to update Android repo configuration"}), 400


@app.route('/api/android/request-update', methods=['POST'])
@requires_auth
def android_request_update():
    try:
        icons = android_repo.backfill_icons()
        mirror = android_repo.mirror_apks()
        android_repo.request_update()
        message = "Index rebuild requested"
        if mirror["uploaded"]:
            message += f"; uploaded {mirror['uploaded']} APK(s) to Garage"
        if mirror["failed"]:
            message += f"; Garage upload failed for {len(mirror['failed'])} APK(s)"
        if icons["added"]:
            message += f"; extracted {icons['added']} missing icon(s)"
        if icons["missing"]:
            message += f"; no icon found in: {', '.join(icons['missing'][:5])}"
        return jsonify({"success": True, "message": message, "icons": icons, "garage": mirror})
    except Exception as e:
        logging.error(f"Error requesting Android index update: {str(e)}")
        return jsonify({"success": False, "error": "Failed to request Android index update"}), 400


# Operator pages. Files the operator puts in DATA_DIR/site are served at the
# same path, for what has to sit at a fixed URL on this host, such as an
# Android app's /.well-known/assetlinks.json or a small static share page at
# /w/. Nothing ships there. They're looked up only once no route matches
# (see not_found), so a file there can never shadow the catalogue, the repo
# or the API, and a route's own 404 stays a 404.
SITE_DIR = os.path.join(DATA_DIR, "site")

# The pages would share the admin UI's origin. A sandbox gives them an opaque
# one, as /fdroid/repo/ has, so a page here runs its own inline script but
# can't read the admin session or call the API. It may still download what
# it makes (a blob), open links, and hand off to an app (an intent: link).
_SITE_CSP = (
    "sandbox allow-scripts allow-downloads allow-popups allow-popups-to-escape-sandbox "
    "allow-top-navigation-by-user-activation allow-top-navigation-to-custom-protocols; "
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:"
)


def _in_site(path):
    """path, resolved, is inside SITE_DIR, so a symlink there can't serve
    what's beside it in data/ (the catalogue, the F-Droid keystore) or
    elsewhere."""
    site = os.path.realpath(SITE_DIR)
    return os.path.realpath(path).startswith(site + os.sep)


def _site_page(url_path):
    """The response for url_path from SITE_DIR, or None if there's nothing
    there. A directory serves its index.html, after a redirect to its path
    with a slash, as static hosts do (a fragment survives it). Hidden files
    and directories aren't served (a checkout's .git/), but .well-known is."""
    relative = url_path.lstrip("/")
    parts = [part for part in relative.split("/") if part]
    # realpath raises on a NUL; such a path does not exist.
    if not parts or "\x00" in relative or any(part.startswith(".") for part in (parts[1:] if parts[0] == ".well-known" else parts)):
        return None
    path = safe_join(SITE_DIR, relative)
    if path is None or not _in_site(path):
        return None
    if os.path.isdir(path):
        index = os.path.join(path, "index.html")
        if not os.path.isfile(index) or not _in_site(index):
            return None
        if not url_path.endswith("/"):
            # Built from the cleaned path, never the raw one: "//x" mustn't become a link to another host.
            query = request.query_string.decode("latin-1")
            return redirect("/" + "/".join(parts) + "/" + ("?" + query if query else ""), code=301)
        relative = "/".join(parts) + "/index.html"
    elif not os.path.isfile(path):
        return None
    response = send_from_directory(SITE_DIR, relative)
    response.headers["Content-Security-Policy"] = _SITE_CSP
    return response


@app.errorhandler(413)
def too_large(error):
    return jsonify({"success": False,
                    "error": f"Upload is larger than MAX_CONTENT_LENGTH ({MAX_CONTENT_LENGTH} bytes)"}), 413

@app.errorhandler(404)
def not_found(error):
    # No route matched (not a route's own 404); try an operator page.
    if request.url_rule is None and request.method in ("GET", "HEAD"):
        page = _site_page(request.path)
        if page is not None:
            return page
    return jsonify({"error": "Endpoint not found"}), 404

@app.errorhandler(500)
def internal_error(error):
    return jsonify({"error": "Internal server error"}), 500

if __name__ == '__main__':
    logging.info("Starting AltStore Source Manager (Waitress)...")
    _start_auto_import_scheduler()
    _start_health_monitor()
    # One process, many threads. SourceManager's in-process lock and the
    # auto-import scheduler thread both assume exactly one process. Do NOT
    # scale this out to multiple Waitress/gunicorn/uWSGI worker processes
    # until the lock is external and only one process owns the scheduler.
    from waitress import serve
    serve(app, host='0.0.0.0', port=PORT, threads=int(_env("WAITRESS_THREADS", "8")),
          # Waitress's own default (1 GiB) silently undercut MAX_CONTENT_LENGTH
          # (2 GiB documented). Leave headroom for multipart framing; Flask
          # enforces the real limit and answers 413 JSON.
          max_request_body_size=MAX_CONTENT_LENGTH + 16 * 1024 * 1024)
