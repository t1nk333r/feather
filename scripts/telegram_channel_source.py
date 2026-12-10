"""Telegram channels as an auto-import source (plan 092). App side only.

The MTProto client and the operator's Telegram session live in the
`telegram-reader` sidecar (scripts/telegram_reader.py), never in the app
process. This module holds what the app needs and nothing that touches
Telegram directly:

  * `parse_channel_ref`: turn whatever the operator pasted (@name, a t.me
    link, a private t.me/c/ link, a Bot API -100 id, an invite link) into
    a structured reference the sidecar can resolve. It is pure, so it can
    be tested offline.
  * `select_candidates`: pick at most one document per platform from a
    channel's recent posts, the same contract as the GitHub and GitLab
    selectors. The binary still decides identity and version later.
  * `ReaderClient`: the HTTP client for the sidecar, including a download
    that enforces the same size and length rules as `stream_download`.

Nothing here imports Telethon, so the main image gains no new pins.
"""

import hashlib
import re
from datetime import datetime, timezone

import requests

import release_source_ingest as release_ingest

# The largest channel id the Bot API's -100 form can express
# (https://core.telegram.org/api/bots/ids).
CHANNEL_ID_MAX = 997852516352
_BOT_API_CHANNEL_OFFSET = 1000000000000

SCAN_LIMIT_DEFAULT = 50
SCAN_LIMIT_MAX = 100
# Bounded like the import history, so a busy channel can't grow the job.
SEEN_LIMIT = 200

# A Telegram username: 5-32 characters, starting with a letter
# (https://core.telegram.org/method/account.checkUsername).
_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_INVITE_HASH_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
# t.me paths that are not chats. A username can't take these.
_RESERVED_PATHS = {
    "joinchat", "addstickers", "addemoji", "addtheme", "addlist", "share",
    "proxy", "socks", "login", "confirmphone", "setlanguage", "bg", "boost",
    "invoice", "giftcode", "contact", "iv", "s",
}


class ReaderError(Exception):
    """The sidecar refused a request or could not be reached. The message
    is safe to show the operator: it never carries a secret."""

    def __init__(self, message, code=None, retry_after=None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


def parse_channel_ref(text):
    """Return {"kind": "username"|"id"|"invite", "value": ..., "topicId": int|None}.

    Raises ValueError with a message for the operator when the input is not
    a channel reference. Resolution (does it exist, is the account a member,
    is it a channel) happens in the sidecar."""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("Enter a channel: @name, a t.me link or an invite link")
    topic = None

    if re.fullmatch(r"-100\d+", raw):
        channel_id = -int(raw) - _BOT_API_CHANNEL_OFFSET
        return {"kind": "id", "value": _checked_channel_id(channel_id), "topicId": None}
    if re.fullmatch(r"\d+", raw):
        return {"kind": "id", "value": _checked_channel_id(int(raw)), "topicId": None}
    if raw.startswith("@"):
        name = raw[1:]
        if not _USERNAME_RE.match(name):
            raise ValueError(f"{raw!r} is not a valid Telegram username")
        return {"kind": "username", "value": name.lower(), "topicId": None}

    link = re.sub(r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/", "", raw, flags=re.I)
    if link == raw:
        if _USERNAME_RE.match(raw):
            return {"kind": "username", "value": raw.lower(), "topicId": None}
        raise ValueError(f"{raw!r} is not a channel link, @name or invite link")
    link = link.split("?", 1)[0].split("#", 1)[0].strip("/")
    parts = [p for p in link.split("/") if p]
    if not parts:
        raise ValueError("The link names no channel")

    head = parts[0]
    if head.startswith("+"):
        code = head[1:]
        # t.me/+<digits> is a phone number link, not an invite.
        if code.isdigit():
            raise ValueError("That is a phone number link, not a channel")
        return {"kind": "invite", "value": _checked_invite(code), "topicId": None}
    if head.lower() == "joinchat" and len(parts) >= 2:
        return {"kind": "invite", "value": _checked_invite(parts[1]), "topicId": None}
    if head.lower() == "c" and len(parts) >= 2 and parts[1].isdigit():
        # t.me/c/<channel>/<message> or t.me/c/<channel>/<thread>/<message>
        # (https://core.telegram.org/api/links#message-links).
        if len(parts) >= 4 and parts[2].isdigit():
            topic = int(parts[2])
        return {"kind": "id", "value": _checked_channel_id(int(parts[1])), "topicId": topic}
    if head.lower() == "s" and len(parts) >= 2:
        head, parts = parts[1], parts[1:]
    if head.lower() in _RESERVED_PATHS or not _USERNAME_RE.match(head):
        raise ValueError(f"{raw!r} is not a channel link")
    if len(parts) >= 3 and parts[1].isdigit() and parts[2].isdigit():
        topic = int(parts[1])
    return {"kind": "username", "value": head.lower(), "topicId": topic}


def _checked_channel_id(value):
    if not 1 <= value <= CHANNEL_ID_MAX:
        raise ValueError("That channel id is out of range")
    return value


def _checked_invite(code):
    if not _INVITE_HASH_RE.match(code or ""):
        raise ValueError("That invite link is malformed")
    return code


def channel_label(channel):
    """How a channel appears in the jobs list and import history."""
    username = (channel or {}).get("username")
    if username:
        return f"@{username}"
    return f"c/{(channel or {}).get('id')}"


def select_candidates(job, documents, seen, max_bytes):
    """Pick the newest matching document per platform.

    Returns (candidates, oversize). Only the newest match per platform is
    considered, seen or not: once it has been handled, older posts never
    become "new" by elimination, and a first run imports only the newest
    file. A post edited to carry a different file has a new document id, so
    it counts as unseen. A newest match larger than `max_bytes` goes to
    `oversize` so the caller can record it as rejected without downloading
    a byte. File names only select; the binary decides identity later."""
    seen = seen or {}
    newest = {}
    for doc in documents or []:
        name = doc.get("fileName") or ""
        if not release_ingest._asset_match_state(job, name)["matched"]:
            continue
        platform = release_ingest._platform_for_asset(name)
        if platform is None:
            continue
        current = newest.get(platform)
        if current is None or _post_order(doc) > _post_order(current):
            newest[platform] = doc

    candidates, oversize = [], []
    for platform in ("ios", "android"):
        doc = newest.get(platform)
        if doc is None or str(doc.get("documentId")) in seen:
            continue
        candidate = _candidate(job, doc, platform)
        size = doc.get("size")
        if isinstance(size, int) and size > max_bytes:
            oversize.append(candidate)
        else:
            candidates.append(candidate)
    return candidates, oversize


def has_match(job, documents):
    """True when any listed document matches the job's pattern and is an
    IPA or APK, handled before or not. Lets a run tell "nothing new" from
    "the pattern matches nothing"."""
    return any(
        release_ingest._asset_match_state(job, doc.get("fileName") or "")["matched"]
        and release_ingest._platform_for_asset(doc.get("fileName") or "") is not None
        for doc in documents or []
    )


def _post_order(doc):
    return (int(doc.get("messageId") or 0), str(doc.get("editDate") or ""))


def _candidate(job, doc, platform):
    message_id = str(doc.get("messageId"))
    return release_ingest.ReleaseCandidate(
        provider="telegram",
        project=job.project,
        release_id=message_id,
        release_tag=f"message {message_id}",
        release_time=doc.get("date") or "",
        asset_id=str(doc.get("documentId")),
        asset_name=doc.get("fileName") or "",
        declared_size=doc.get("size") if isinstance(doc.get("size"), int) else None,
        download_url="",
        auth_host="",
        release_body=doc.get("caption") or "",
        platform=platform,
    )


def record_seen(state, candidate, outcome):
    """Remember a handled document in the job's runner-owned state."""
    state = dict(state or {})
    seen = dict(state.get("seen") or {})
    message_id = int(candidate.release_id)
    seen[candidate.asset_id] = {
        "messageId": message_id,
        "outcome": outcome,
        "at": datetime.now(timezone.utc).isoformat(),
    }
    if len(seen) > SEEN_LIMIT:
        keep = sorted(seen.items(), key=lambda kv: kv[1].get("messageId") or 0)[-SEEN_LIMIT:]
        seen = dict(keep)
    state["seen"] = seen
    state["lastMessageId"] = max(message_id, int(state.get("lastMessageId") or 0))
    return state


class ReaderClient:
    """HTTP client for the telegram-reader sidecar on the compose network."""

    def __init__(self, base_url, token, session=None, timeout=30):
        self.base_url = (base_url or "").rstrip("/")
        self.token = token or ""
        self.session = session or requests.Session()
        self.timeout = timeout

    def _headers(self):
        return {"Authorization": f"Bearer {self.token}"}

    def call(self, method, path, body=None, params=None, timeout=None):
        """One JSON request. Returns the decoded body, or raises ReaderError."""
        try:
            resp = self.session.request(
                method, f"{self.base_url}{path}", json=body, params=params,
                headers=self._headers(), timeout=timeout or self.timeout,
            )
        except requests.RequestException:
            raise ReaderError("The Telegram reader is unreachable. Is the telegram-reader service running?",
                              code="unreachable")
        return _decode(resp)

    def documents(self, channel_id, topic_id=None, limit=SCAN_LIMIT_DEFAULT):
        body = {"channelId": channel_id, "limit": limit}
        if topic_id:
            body["topicId"] = topic_id
        return self.call("POST", "/documents", body)

    def download(self, channel_id, candidate, dest_path, max_bytes, timeout):
        """Stream one document to `dest_path`. Returns (size, sha256_hex).

        The same rules as `stream_download`: refuse a declared size over the
        cap before reading, stop past the cap, and require the streamed
        length to equal the declared size."""
        declared = candidate.declared_size
        if declared is not None and declared > max_bytes:
            raise release_ingest.ValidationError(
                f"{candidate.asset_name}: {declared} bytes exceeds the maximum of {max_bytes}")
        params = {"channelId": channel_id, "messageId": candidate.release_id,
                  "documentId": candidate.asset_id}
        try:
            resp = self.session.get(f"{self.base_url}/download", params=params,
                                    headers=self._headers(), stream=True, timeout=timeout)
        except requests.RequestException:
            raise ReaderError("The Telegram reader is unreachable. Is the telegram-reader service running?",
                              code="unreachable")
        if resp.status_code != 200:
            _decode(resp)  # raises with the sidecar's message
        digest = hashlib.sha256()
        total = 0
        try:
            with open(dest_path, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=1024 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise release_ingest.ValidationError(
                            f"{candidate.asset_name}: download exceeded the maximum of {max_bytes} bytes")
                    digest.update(chunk)
                    fh.write(chunk)
        except requests.RequestException:
            raise ReaderError("The download from Telegram was interrupted", code="interrupted")
        finally:
            resp.close()
        if declared is not None and total != declared:
            raise release_ingest.ValidationError(
                f"{candidate.asset_name}: downloaded {total} bytes but Telegram declared {declared}")
        return total, digest.hexdigest()


def _decode(resp):
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code == 200 and isinstance(data, dict):
        return data
    message = (data.get("error") if isinstance(data, dict) else None) \
        or f"The Telegram reader answered HTTP {resp.status_code}"
    raise ReaderError(message, code=(data.get("code") if isinstance(data, dict) else None),
                      retry_after=(data.get("retryAfter") if isinstance(data, dict) else None))
