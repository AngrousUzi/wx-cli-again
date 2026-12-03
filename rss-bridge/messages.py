"""messages.py - wx-cli messages bridge
======================================
The WeChat adapter of the website's `messages` app. It holds a Server-Sent-Events
connection open to `{MESSAGES_URL}/api/bridge/events`; when the server rings it
with a `messages-request` frame it runs the matching `wx` command and answers
with one POST to `{MESSAGES_URL}/api/bridge/answer`. An `attachment` request is
answered with the raw bytes in one POST to `{MESSAGES_URL}/api/bridge/file`
instead (errors still go to the answer endpoint). The server stores nothing.

A second thread runs `wx watch --json --interval N` as a child process and
reports each poll cycle's new incoming messages (never the account's own) with
one POST to `{MESSAGES_URL}/api/bridge/event`, where the server decides what
notifies. The bridge applies no rules. MESSAGES_WATCH=0 turns the watcher off;
a watcher failure is logged and restarted, never taking the bridge down.

Opens connections only, never listens. Standard library only.

    python messages.py            run the daemon
    python messages.py --check    validate config, derive the account, run `wx --version`; exit 1 on problems
"""

from __future__ import annotations

import argparse
import base64
import codecs
import hashlib
import json
import logging
import mimetypes
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from bridge import (BACKOFF_INITIAL, BACKOFF_MAX, PushError, FrameParser,
                    TokenSource, load_env_file)

log = logging.getLogger("wx-messages")

USER_AGENT = "wx-messages/1.0"  # Cloudflare rejects the default urllib UA (error 1010)
DEFAULT_SITE_URL = "https://xxxxxxyz.xyz"
CHANNEL = "wechat"
FRAME_TYPE = "messages-request"
WX_TIMEOUT = 30  # seconds, per wx call
EXTRACT_TIMEOUT = 120  # seconds, per `wx extract` (copies and hashes files of tens of MiB)
ANSWER_TIMEOUT = 30  # seconds, per answer POST
UPLOAD_TIMEOUT = 300  # seconds of socket inactivity, per attachment upload (tens of MiB)
DEFAULT_MAX_ATTACHMENT = 64 * 1024 * 1024  # used only when a request names no max_bytes
STREAM_READ_TIMEOUT = 60  # seconds; the server pings every 25 s, so 60 s of silence is dead
WORKERS = 4  # requests answered at the same time
MAX_QUEUED = 16  # requests waiting for a worker; beyond this a frame is dropped (the reader times out anyway)
MAX_ANSWER_BYTES = 8 * 1024 * 1024 - 4096  # the server refuses bodies over 8 MiB
HERE = os.path.dirname(os.path.abspath(__file__))

MAX_TEXT = 64000
MAX_PREVIEW = 200
MAX_NAME = 200
MAX_ID = 200
MAX_URL = 2000
MAX_ERROR = 500
MAX_ATTACHMENT_NAME = 255

# new-message watcher (`wx watch`); caps of POST /api/bridge/event
EVENT_TIMEOUT = 30  # seconds, per event POST
MAX_EVENTS = 100  # events per request (server cap)
MAX_EVENT_TEXT = 4000  # characters of one event's text (server cap; longer texts are cut)
MAX_EVENT_BODY = 1536 * 1024  # bytes per request, under the server's 2 MiB
HEALTHY_RUN_SECONDS = 60  # a `wx watch` child that ran this long resets the restart backoff
MAX_STREAM_BUFFER = 16 * 1024 * 1024  # chars; a buffer this large without a complete array is garbage
DEFAULT_WATCH_INTERVAL_MS = 1500
WATCH_OFF = frozenset(("0", "off", "false", "no"))

KNOWN_KINDS = frozenset("text image voice video sticker location link file card appmsg call system revoke".split())
ACCOUNT_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,128}$")
# wire attachment id: "<kind>:<timestamp>:<local_id>" ([0-9], not \d: \d matches other digits too)
ATTACHMENT_RE = re.compile(r"^(image|file):([0-9]{1,19}):([0-9]{1,19})$")
INT64_MAX = 2 ** 63 - 1
FILE_APPMSG_TYPE = 6
IMAGE_MIME = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif",
              "webp": "image/webp", "bmp": "image/bmp", "tif": "image/tiff", "tiff": "image/tiff"}
# wx error text that means the body is not on this machine (image: no resource row or no
# .dat; file: no copy under msg/file whose checksum or size matches)
NOT_DOWNLOADED_MARKERS = ("not downloaded", "找不到本地", "message_resource.db 中找不到")
UNKNOWN_ATTACHMENT_MARKERS = ("message not found", "not a file message")


# -- config -------------------------------------------------------------------

def derive_own_wxid(db_dir: str) -> str:
    """The account's own wxid from wx's `db_dir`: a path segment shaped
    `<wxid>_<4 chars>` (the suffix is not part of the wxid), preferably the one
    right above `db_storage`. Empty when the path has no such segment."""
    segs = [s for s in re.split(r"[\\/]+", db_dir) if s]
    pattern = re.compile(r"^(.+)_[0-9A-Za-z]{4}$")
    ordered: List[str] = []
    if "db_storage" in segs:
        i = segs.index("db_storage")
        if i > 0:
            ordered.append(segs[i - 1])
    ordered += [s for s in reversed(segs) if s.startswith("wxid_")]
    for seg in ordered:
        m = pattern.match(seg)
        if m:
            return m.group(1)
    return ""


def own_wxid_from_config(path: Optional[str] = None) -> str:
    path = path or os.path.join(os.path.expanduser("~"), ".wx-cli", "config.json")
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return ""
    db_dir = data.get("db_dir") if isinstance(data, dict) else None
    return derive_own_wxid(db_dir) if isinstance(db_dir, str) else ""


@dataclass
class Config:
    site_url: str = DEFAULT_SITE_URL
    service_key: str = ""
    auth_token_url: str = DEFAULT_SITE_URL + "/auth/token"
    messages_url: str = DEFAULT_SITE_URL + "/messages"
    wx_bin: str = "wx"
    account: str = ""
    label: str = ""
    own: str = ""  # the account's own wxid, used to mark direction; defaults to the account
    watch: bool = True  # run the new-message watcher (MESSAGES_WATCH)
    interval_ms: int = DEFAULT_WATCH_INTERVAL_MS  # `wx watch --interval` (WATCH_INTERVAL_MS)
    interval_raw: str = ""  # WATCH_INTERVAL_MS as given, when it is not a number

    @classmethod
    def from_env(cls, environ=None, wx_config_path: Optional[str] = None) -> "Config":
        env = os.environ if environ is None else environ
        site = (env.get("SITE_URL") or DEFAULT_SITE_URL).strip().rstrip("/")
        base = (env.get("MESSAGES_URL") or "").strip().rstrip("/") or site + "/messages"
        derived = own_wxid_from_config(wx_config_path)
        account = (env.get("MESSAGES_ACCOUNT") or "").strip() or derived
        # the own wxid is what `sender_username` carries for the user's own group
        # messages; an explicit MESSAGES_ACCOUNT does not change it
        own = derived or account
        raw_interval = (env.get("WATCH_INTERVAL_MS") or "").strip()
        interval, interval_raw = DEFAULT_WATCH_INTERVAL_MS, ""
        if raw_interval:
            try:
                interval = int(raw_interval)
            except ValueError:
                interval_raw = raw_interval
        return cls(
            site_url=site,
            service_key=(env.get("MESSAGES_SERVICE_KEY") or "").strip(),
            # Only a completely unset variable falls back to the default; an
            # explicit empty value means "send no Authorization header".
            auth_token_url=env.get("AUTH_TOKEN_URL", site + "/auth/token").strip(),
            messages_url=base,
            wx_bin=(env.get("WX_BIN") or "wx").strip(),
            account=account,
            label=(env.get("MESSAGES_LABEL") or "").strip(),
            own=own,
            watch=(env.get("MESSAGES_WATCH") or "").strip().lower() not in WATCH_OFF,
            interval_ms=interval,
            interval_raw=interval_raw,
        )

    @property
    def answer_url(self) -> str:
        return self.messages_url + "/api/bridge/answer"

    def file_url(self, request: str) -> str:
        return self.messages_url + "/api/bridge/file?" + urllib.parse.urlencode({"request": request})

    @property
    def events_url(self) -> str:
        q = {"channel": CHANNEL, "account": self.account}
        if self.label:
            q["label"] = self.label
        return self.messages_url + "/api/bridge/events?" + urllib.parse.urlencode(q)

    @property
    def event_url(self) -> str:
        q = {"channel": CHANNEL, "account": self.account}
        return self.messages_url + "/api/bridge/event?" + urllib.parse.urlencode(q)

    def problems(self) -> List[str]:
        out = []
        if not self.messages_url:
            out.append("MESSAGES_URL is empty")
        if self.auth_token_url and not self.service_key:
            out.append("MESSAGES_SERVICE_KEY is not set (or set AUTH_TOKEN_URL= empty for an auth-off server)")
        if not self.account:
            out.append("no account: set MESSAGES_ACCOUNT or let wx's ~/.wx-cli/config.json db_dir name the own wxid")
        elif not ACCOUNT_RE.match(self.account):
            out.append("account %r does not match %s" % (self.account, ACCOUNT_RE.pattern))
        if self.watch:
            if self.interval_raw:
                out.append("invalid WATCH_INTERVAL_MS=%r" % self.interval_raw)
            elif self.interval_ms < 100:
                out.append("WATCH_INTERVAL_MS must be at least 100")
        return out


# -- running wx ------------------------------------------------------------------

class OpError(Exception):
    """A request that cannot be answered; the message goes to the reader."""


def one_line(text: str, limit: int = MAX_ERROR) -> str:
    line = " ".join(text.split())
    return line[:limit]


def run_wx(cfg: Config, args: List[str], timeout: int = WX_TIMEOUT):
    """Run `wx <args>`, return the parsed JSON. Raises OpError with a one-line message."""
    cmd = [cfg.wx_bin] + args
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise OpError("wx timed out after %d s" % timeout)
    except OSError as e:
        raise OpError(one_line("cannot run wx: %s" % e))
    if p.returncode != 0:
        err = p.stderr.decode("utf-8", errors="replace")
        raise OpError(one_line(err) or "wx exited with code %d" % p.returncode)
    try:
        return json.loads(p.stdout.decode("utf-8"))
    except ValueError:
        err = p.stderr.decode("utf-8", errors="replace")
        raise OpError(one_line(err) or "wx printed output that is not JSON")


# -- mapping ---------------------------------------------------------------------

def _s(value) -> str:
    return value if isinstance(value, str) else ""


def _i(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit]


def rfc3339(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_rfc3339(value, field: str) -> int:
    if not isinstance(value, str) or not value.strip():
        raise OpError("%s is not an RFC 3339 time" % field)
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        raise OpError("%s is not an RFC 3339 time" % field)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def clamp(params: dict, name: str, default: int, lo: int, hi: int) -> int:
    value = params.get(name)
    if value is None or value == "":
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OpError("%s must be a number" % name)
    return max(lo, min(hi, int(value)))


def kind_of_chat(chat_type: str, username: str = "") -> str:
    if chat_type == "group":
        return "group"
    if chat_type == "private":
        return "private"
    if chat_type == "official_account":
        return "official"
    if not chat_type and username:
        return kind_of_id(username)
    return "other"


def kind_of_id(username: str) -> str:
    if username.endswith("@chatroom"):
        return "group"
    if username.startswith("gh_"):
        return "official"
    return "private"


def map_session(s: dict) -> Optional[dict]:
    username = _s(s.get("username"))
    if not username or len(username) > MAX_ID:
        return None
    out = {"id": username, "name": cut(_s(s.get("chat")) or username, MAX_NAME),
           "kind": kind_of_chat(_s(s.get("chat_type")))}
    ts = _i(s.get("timestamp"))
    if ts > 0:
        out["last_at"] = rfc3339(ts)
    out["unread"] = max(_i(s.get("unread")), 0)
    preview = cut(_s(s.get("summary")), MAX_PREVIEW)
    if preview:
        out["preview"] = preview
    return out


def map_contact(c: dict) -> Optional[dict]:
    username = _s(c.get("username"))
    if not username or len(username) > MAX_ID:
        return None
    return {"id": username, "name": cut(_s(c.get("display")) or username, MAX_NAME), "kind": kind_of_id(username)}


def message_kind(type_id) -> str:
    return type_id if isinstance(type_id, str) and type_id in KNOWN_KINDS else "other"


def _common(m: dict, out: dict) -> None:
    text = cut(_s(m.get("content")), MAX_TEXT)
    if text:
        out["text"] = text
    url = _s(m.get("url"))
    if url and len(url) <= MAX_URL:
        out["url"] = url


def map_history_message(m: dict, username: str, chat_name: str, is_group: bool, own: str) -> Optional[dict]:
    """One `wx history` row. Own messages: in a group `sender_username` is the own
    wxid; in a private chat wx has no `sender_username` and fills `sender` only
    for the user's own messages."""
    ts = _i(m.get("timestamp"))
    if ts <= 0:
        return None
    sender = _s(m.get("sender")).strip() or _s(m.get("sender_contact_display")).strip()
    sender_username = _s(m.get("sender_username"))
    if is_group:
        out_dir = bool(own) and sender_username == own
        frm = {"id": sender_username, "name": sender}
    else:
        out_dir = (bool(own) and sender_username == own) or bool(_s(m.get("sender")).strip())
        frm = {"id": own, "name": sender} if out_dir else {"id": username, "name": chat_name}
    frm = {"id": cut(frm["id"], MAX_ID), "name": cut(frm["name"], MAX_NAME)}
    out = {"id": "%d:%s" % (ts, m.get("local_id", "")), "conversation": username,
           "conversation_name": cut(chat_name, MAX_NAME), "direction": "out" if out_dir else "in",
           "from": frm, "sent_at": rfc3339(ts), "kind": message_kind(m.get("type_id"))}
    _common(m, out)
    atts = attachments_of(m)
    if atts:
        out["attachments"] = atts
    return out


def _is_file_appmsg(m: dict) -> bool:
    if m.get("type_id") != "appmsg":
        return False
    at = m.get("appmsg_type")  # wx prints a number; accept "6" too
    if isinstance(at, bool):
        return False
    if isinstance(at, int):
        return at == FILE_APPMSG_TYPE
    return isinstance(at, str) and at.strip() == str(FILE_APPMSG_TYPE)


def attachments_of(m: dict) -> List[dict]:
    """The attachments of one `wx history` row: an image message carries its picture,
    a file message its file. File rows are described only from wx's structured
    `file_*` fields, never from `content`; a row from an older wx without
    `file_name` carries nothing."""
    ts = _i(m.get("timestamp"))
    local_id = m.get("local_id")
    if ts <= 0 or isinstance(local_id, bool) or not isinstance(local_id, int) or local_id < 0:
        return []
    if m.get("type_id") == "image":
        return [{"id": "image:%d:%d" % (ts, local_id), "kind": "image"}]
    if _is_file_appmsg(m):
        name = _s(m.get("file_name")).strip()
        if not name:
            return []
        att = {"id": "file:%d:%d" % (ts, local_id), "kind": "file", "name": cut(name, MAX_ATTACHMENT_NAME)}
        size = m.get("file_size")
        if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
            att["size"] = size
        return [att]
    return []


def map_search_row(r: dict) -> Optional[dict]:
    """One `wx search` row: it has neither `sender_username` nor `local_id`, so the
    id carries a hash of the row and the direction is unknown (`in`). Without a
    `local_id` no attachment can be addressed, so search messages carry none."""
    ts = _i(r.get("timestamp"))
    username = _s(r.get("username"))
    if ts <= 0 or not username:
        return None
    digest = hashlib.sha1(("%s\x00%d\x00%s\x00%s" % (username, ts, _s(r.get("sender")), _s(r.get("content"))))
                          .encode("utf-8")).hexdigest()[:10]
    out = {"id": "%d:%s" % (ts, digest), "conversation": username,
           "conversation_name": cut(_s(r.get("chat")), MAX_NAME), "direction": "in",
           "from": {"id": "", "name": cut(_s(r.get("sender")), MAX_NAME)},
           "sent_at": rfc3339(ts), "kind": message_kind(r.get("type_id"))}
    _common(r, out)
    return out


# -- ops ---------------------------------------------------------------------------

def _as_list(data, key: str) -> list:
    rows = data.get(key) if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise OpError("wx answered in an unexpected shape")
    return rows


def op_conversations(cfg: Config, params: dict) -> dict:
    limit = clamp(params, "limit", 50, 1, 500)
    query = _s(params.get("query")).strip()
    if not query:
        rows = _as_list(run_wx(cfg, ["sessions", "-n", str(limit), "--json"]), "sessions")
        out = [c for c in map(map_session, rows) if c]
        return {"conversations": out[:limit]}
    needle = query.lower()
    # Groups and official accounts are only in the session list (`wx contacts`
    # lists neither), so the whole session list is searched; contacts add the
    # people who have no session yet.
    rows = _as_list(run_wx(cfg, ["sessions", "-n", "100000", "--json"]), "sessions")
    out = [c for c in map(map_session, rows) if c and needle in c["name"].lower()]
    seen = {c["id"] for c in out}
    try:
        contacts = _as_list(run_wx(cfg, ["contacts", "-q", query, "-n", str(limit), "--json"]), "contacts")
    except OpError as e:
        log.warning("contacts lookup failed, answering from sessions only (%d chars)", len(str(e)))
        contacts = []
    for c in map(map_contact, contacts):
        if c and c["id"] not in seen and needle in c["name"].lower():
            out.append(c)
            seen.add(c["id"])
    return {"conversations": out[:limit]}


def op_read(cfg: Config, params: dict) -> dict:
    conv = _s(params.get("conversation")).strip()
    if not conv:
        raise OpError("conversation is required")
    limit = clamp(params, "limit", 200, 1, 1000)
    args = ["history", conv, "-n", str(limit + 1), "--json"]
    # wx's cursors are exclusive: --before T = only newer than T, --after T = only older than T.
    # since is inclusive (T-1), until is exclusive (T), so paging with until = first sent_at repeats nothing.
    if params.get("since"):
        args += ["--before", str(parse_rfc3339(params["since"], "since") - 1)]
    if params.get("until"):
        args += ["--after", str(parse_rfc3339(params["until"], "until"))]
    data = run_wx(cfg, args)
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        raise OpError("wx answered in an unexpected shape")
    username = _s(data.get("username"))
    if username != conv:
        # `wx history` matches names fuzzily; only an exact id is a known conversation
        raise OpError("unknown conversation")
    name = _s(data.get("chat")) or username
    chat_type = _s(data.get("chat_type"))
    is_group = chat_type == "group" or username.endswith("@chatroom") or bool(data.get("is_group"))
    rows = [m for m in data["messages"] if isinstance(m, dict)]
    rows.sort(key=lambda m: _i(m.get("timestamp")))  # ascending (stable)
    truncated = len(rows) > limit
    if truncated:
        rows = rows[len(rows) - limit:]  # drop the oldest
    msgs = [x for x in (map_history_message(m, username, name, is_group, cfg.own) for m in rows) if x]
    return {"conversation": {"id": username, "name": cut(name, MAX_NAME),
                             "kind": kind_of_chat(chat_type, username)},
            "messages": msgs, "truncated": truncated}


def _local_day(ts: int) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def op_search(cfg: Config, params: dict) -> dict:
    query = _s(params.get("query")).strip()
    if not query:
        raise OpError("query is required")
    limit = clamp(params, "limit", 50, 1, 200)
    convs = params.get("conversations")
    if convs is None:
        convs = []
    if not isinstance(convs, list) or not all(isinstance(c, str) and c for c in convs):
        raise OpError("conversations must be a list of ids")
    since = parse_rfc3339(params["since"], "since") if params.get("since") else None
    until = parse_rfc3339(params["until"], "until") if params.get("until") else None
    args = ["search", query, "-n", str(limit), "--json"]
    for c in convs:
        args += ["--in", c]
    # `wx search` takes local calendar days only (YYYY-MM-DD, inclusive); the exact
    # second window is applied to the rows afterwards.
    if since is not None:
        args += ["--since", _local_day(since)]
    if until is not None:
        args += ["--until", _local_day(until)]
    rows = _as_list(run_wx(cfg, args), "results")
    allowed = set(convs)
    msgs = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        ts = _i(r.get("timestamp"))
        if (since is not None and ts < since) or (until is not None and ts >= until):
            continue
        if allowed and _s(r.get("username")) not in allowed:
            continue
        m = map_search_row(r)
        if m:
            msgs.append(m)
    msgs.sort(key=lambda m: m["sent_at"])  # wx prints newest first; the wire is ascending
    return {"messages": msgs[-limit:]}


OPS = {"conversations": op_conversations, "read": op_read, "search": op_search}
ATTACHMENT_OP = "attachment"  # answered by upload, not by a JSON answer (see Bridge.serve_attachment)


# -- attachments ---------------------------------------------------------------------

def parse_attachment_id(value) -> Tuple[str, int, int]:
    """Wire id "<kind>:<timestamp>:<local_id>" -> (kind, timestamp, local_id).
    Anything else is OpError("unknown attachment")."""
    m = ATTACHMENT_RE.fullmatch(value) if isinstance(value, str) else None  # `$` alone lets "\n" through
    if not m:
        raise OpError("unknown attachment")
    ts, local_id = int(m.group(2)), int(m.group(3))
    if ts <= 0 or ts > INT64_MAX or local_id > INT64_MAX:
        raise OpError("unknown attachment")
    return m.group(1), ts, local_id


def wx_attachment_id(conversation: str, kind: str, ts: int, local_id: int) -> str:
    """The id `wx extract` takes: base64url without padding of its JSON payload
    (see src/attachment/attachment_id.rs)."""
    payload = {"v": 1, "chat": conversation, "local_id": local_id, "create_time": ts, "kind": kind}
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def wx_error_to_reader(text: str) -> str:
    """A `wx extract` failure -> the short error the reader sees."""
    low = text.lower()
    if any(k in low for k in NOT_DOWNLOADED_MARKERS):
        return "not downloaded on the source machine"
    if any(k in low for k in UNKNOWN_ATTACHMENT_MARKERS):
        return "unknown attachment"
    return one_line(text)


@dataclass
class Upload:
    """One extracted attachment, ready to stream to the server."""
    path: str
    size: int
    content_type: str
    name: str
    variant: str  # "full" | "preview"


def prepare_attachment(cfg: Config, params: dict, workdir: str) -> Upload:
    """Run `wx extract` for one attachment into `workdir` (a private temp directory
    the caller removes). Raises OpError with the reader's error."""
    conv = _s(params.get("conversation")).strip()
    if not conv:
        raise OpError("conversation is required")
    kind, ts, local_id = parse_attachment_id(params.get("attachment"))
    max_bytes = params.get("max_bytes")
    if max_bytes is None:
        max_bytes = DEFAULT_MAX_ATTACHMENT
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, (int, float)) or max_bytes <= 0:
        raise OpError("max_bytes must be a positive number")
    # The chat inside the wx id is always the conversation the frame asked for,
    # never anything carried by the attachment id itself. So an id can only reach
    # messages of that conversation: the server's grants rule (a key may read only
    # the conversations granted to it) checks the conversation and relies on this.
    wx_id = wx_attachment_id(conv, kind, ts, local_id)
    out = os.path.join(workdir, "body")
    try:
        result = run_wx(cfg, ["extract", wx_id, "-o", out, "--overwrite", "--json"], timeout=EXTRACT_TIMEOUT)
    except OpError as e:
        raise OpError(wx_error_to_reader(str(e)))
    if not isinstance(result, dict):
        raise OpError("wx answered in an unexpected shape")
    try:
        size = os.path.getsize(out)
    except OSError:
        raise OpError("wx extract wrote no file")
    if size > max_bytes:
        raise OpError("attachment too large")
    if kind == "image":
        fmt = _s(result.get("format")).strip().lower()
        ext = fmt if re.match(r"^[a-z0-9]{1,8}$", fmt) else "bin"
        return Upload(path=out, size=size, content_type=IMAGE_MIME.get(ext, "application/octet-stream"),
                      name="image-%d.%s" % (ts, ext),
                      variant="preview" if _s(result.get("dat_path")).endswith("_t.dat") else "full")
    name = cut(_s(result.get("name")).strip() or "file-%d" % ts, MAX_ATTACHMENT_NAME)
    return Upload(path=out, size=size, content_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
                  name=name, variant="full")


def parse_params(info: dict) -> dict:
    raw = info.get("params")
    try:
        params = json.loads(raw) if isinstance(raw, str) and raw.strip() else (raw if isinstance(raw, dict) else {})
    except ValueError:
        raise OpError("params is not JSON")
    if not isinstance(params, dict):
        raise OpError("params is not an object")
    return params


def result_count(result: dict) -> int:
    for key in ("conversations", "messages"):
        if isinstance(result.get(key), list):
            return len(result[key])
    return 0


def fit_answer(op: str, body: dict) -> bytes:
    """Encode the answer; when it exceeds the server's body cap, drop the oldest
    messages (read: `truncated` becomes true) or the tail of the list."""
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    result = body.get("result")
    while len(data) > MAX_ANSWER_BYTES and isinstance(result, dict):
        key = "messages" if isinstance(result.get("messages"), list) else "conversations"
        rows = result.get(key)
        if not isinstance(rows, list) or len(rows) < 2:
            break
        if key == "messages":
            result[key] = rows[len(rows) // 2:]
            if op == "read":
                result["truncated"] = True
        else:
            result[key] = rows[:len(rows) // 2]
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    return data


def run_op(cfg: Config, info: dict) -> Tuple[dict, int]:
    """Frame data -> (answer body, item count). Never raises."""
    request = _s(info.get("request"))
    try:
        op = _s(info.get("op"))
        handler = OPS.get(op)
        if handler is None:
            raise OpError("unknown op")
        result = handler(cfg, parse_params(info))
        return {"request": request, "ok": True, "result": result}, result_count(result)
    except OpError as e:
        return {"request": request, "ok": False, "error": one_line(str(e))}, 0
    except Exception as e:  # a bad request must never kill the daemon
        log.exception("op crashed")
        return {"request": request, "ok": False, "error": one_line("bridge error: %s" % e.__class__.__name__)}, 0


# -- new-message watcher ----------------------------------------------------------------

class StreamDecoder:
    """Incremental decoder for a stream of concatenated JSON documents (here:
    the pretty-printed arrays `wx watch --json` prints). feed() takes text
    chunks cut anywhere and returns the list of every array completed so far.
    Non-array documents and stray text between documents are skipped. (The same
    decoder as notify.py's, which goes away with notify.py.)"""

    def __init__(self) -> None:
        self._buf = ""
        self._dec = json.JSONDecoder()

    def feed(self, chunk: str) -> List[list]:
        self._buf += chunk
        out: List[list] = []
        while True:
            self._buf = self._buf.lstrip()
            if not self._buf:
                break
            if self._buf[0] not in "[{":
                # stray text: resynchronize on the next line that starts a document
                idx = -1
                for marker in ("\n[", "\n{"):
                    j = self._buf.find(marker)
                    if j != -1 and (idx == -1 or j < idx):
                        idx = j
                self._buf = self._buf[idx + 1:] if idx != -1 else ""
                continue
            try:
                doc, end = self._dec.raw_decode(self._buf)
            except ValueError:
                if len(self._buf) > MAX_STREAM_BUFFER:
                    log.warning("dropping %d chars of undecodable stream data", len(self._buf))
                    self._buf = ""
                break  # incomplete (or broken) document: wait for more data
            self._buf = self._buf[end:]
            if isinstance(doc, list):
                out.append(doc)
        return out


def is_own_message(msg: dict, own: str) -> bool:
    """Private chat: wx leaves `sender` empty for the contact and fills it for
    the account itself. Group: the account's message carries its wxid in
    `sender_username`."""
    if msg.get("is_group"):
        return bool(own) and _s(msg.get("sender_username")) == own
    return bool(_s(msg.get("sender")).strip())


def _has_control(text: str) -> bool:
    return any(unicodedata.category(c) == "Cc" for c in text)


def map_watch_message(msg, own: str, now: Optional[float] = None) -> Optional[dict]:
    """One `wx watch` message -> one event of POST /api/bridge/event, or None
    for the account's own message and for a row the server would refuse (no
    usable conversation id)."""
    if not isinstance(msg, dict):
        return None
    conversation = _s(msg.get("username"))
    if not conversation or len(conversation) > MAX_ID or _has_control(conversation):
        return None
    if is_own_message(msg, own):
        return None
    group = bool(msg.get("is_group"))
    sender = ""
    if group:
        sender = _s(msg.get("sender")).strip() or _s(msg.get("sender_username"))
    ts = _i(msg.get("timestamp"))
    if ts <= 0:
        ts = int(time.time() if now is None else now)
    return {
        "conversation": conversation,
        "conversation_name": cut(_s(msg.get("chat")), MAX_NAME),
        "group": group,
        "sender": cut(sender, MAX_NAME),
        "text": cut(_s(msg.get("content")), MAX_EVENT_TEXT),
        "sent_at": rfc3339(ts),
    }


def event_bodies(events: List[dict]) -> List[Tuple[bytes, int]]:
    """Events -> request bodies of at most MAX_EVENTS events and about
    MAX_EVENT_BODY bytes each, in order. Returns (body, event count) pairs."""
    out: List[Tuple[bytes, int]] = []
    chunk: List[bytes] = []
    size = 0
    for ev in events:
        data = json.dumps(ev, ensure_ascii=False).encode("utf-8")
        if chunk and (len(chunk) >= MAX_EVENTS or size + len(data) + 1 > MAX_EVENT_BODY):
            out.append((b'{"events":[' + b",".join(chunk) + b"]}", len(chunk)))
            chunk, size = [], 0
        chunk.append(data)
        size += len(data) + 1
    if chunk:
        out.append((b'{"events":[' + b",".join(chunk) + b"]}", len(chunk)))
    return out


class Watcher:
    """Runs `wx watch --json` as a child, restarts it with backoff when it
    exits, and posts each cycle's new incoming messages to the server. Nothing
    of a message is logged, only counts and statuses."""

    def __init__(self, cfg: Config, tokens: TokenSource):
        self.cfg = cfg
        self.tokens = tokens
        self.stop_event = threading.Event()
        self._child: Optional[subprocess.Popen] = None
        self._child_lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name="watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        with self._child_lock:
            child = self._child
        if child is not None and child.poll() is None:
            try:
                child.terminate()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=5)

    def post_events(self, body: bytes) -> None:
        for attempt in (1, 2):
            headers = {"User-Agent": USER_AGENT, "Content-Type": "application/json"}
            token = self.tokens.get()
            if token:
                headers["Authorization"] = "Bearer " + token
            req = urllib.request.Request(self.cfg.event_url, data=body, method="POST", headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=EVENT_TIMEOUT) as resp:
                    resp.read()
                return
            except urllib.error.HTTPError as e:
                text = e.read(300).decode("utf-8", errors="replace")
                if e.code == 401 and attempt == 1:
                    log.warning("event post got 401, refreshing token and retrying once")
                    self.tokens.invalidate()
                    continue
                raise PushError("event post failed: HTTP %s %s" % (e.code, one_line(text, 200)), e.code)
            except PushError:
                raise
            except Exception as e:
                raise PushError("event post failed: %s" % e.__class__.__name__)

    def handle_batch(self, messages: list) -> None:
        events = [ev for ev in (map_watch_message(m, self.cfg.own) for m in messages) if ev is not None]
        if not events:
            return
        sent = 0
        for body, count in event_bodies(events):
            try:
                self.post_events(body)
                sent += count
            except PushError as e:
                hint = ""
                if e.status == 404:
                    hint = " (the server has no row for this account yet: the events stream creates it)"
                elif e.status == 403 and "1010" in str(e):
                    hint = " (Cloudflare 1010: the User-Agent was blocked)"
                elif e.status == 403:
                    hint = " (the service key probably lacks scope messages:bridge)"
                log.warning("%s%s; %d event(s) dropped", e, hint, count)
        log.info("events: %d new incoming of %d, %d sent", len(events), len(messages), sent)

    def _run_child(self) -> None:
        cmd = [self.cfg.wx_bin, "watch", "--json", "--interval", str(self.cfg.interval_ms)]
        log.info("starting %s", " ".join(cmd))
        try:
            child = subprocess.Popen(cmd, stdout=subprocess.PIPE)  # stderr inherited
        except OSError as e:
            log.error("cannot run wx watch: %s (set WX_BIN or put it on PATH)", e)
            return
        with self._child_lock:
            self._child = child
        if self.stop_event.is_set():
            child.terminate()
        decoder = StreamDecoder()
        text = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            while True:
                data = child.stdout.read1(65536)
                if not data:
                    break
                for batch in decoder.feed(text.decode(data)):
                    try:
                        self.handle_batch(batch)
                    except Exception:
                        log.exception("event batch failed")
        finally:
            with self._child_lock:
                self._child = None
            try:
                child.stdout.close()
            except OSError:
                pass
            if child.poll() is None:
                child.terminate()
            try:
                code = child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                code = child.wait()
            if not self.stop_event.is_set():
                log.warning("wx watch exited with code %s", code)

    def run(self) -> None:
        backoff = BACKOFF_INITIAL
        while not self.stop_event.is_set():
            started = time.monotonic()
            try:
                self._run_child()
            except Exception:  # the watcher must never take the bridge down
                log.exception("watcher crashed")
            if self.stop_event.is_set():
                break
            if time.monotonic() - started >= HEALTHY_RUN_SECONDS:
                backoff = BACKOFF_INITIAL
            log.warning("restarting wx watch in %.0fs", backoff)
            self.stop_event.wait(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX)


# -- daemon ---------------------------------------------------------------------------

def abort_response(response) -> None:
    """Unblock the thread reading `response` and close it. close() alone waits for
    the reader's buffer lock, so the socket is shut down first (best effort)."""
    try:
        response.fp.raw._sock.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass
    threading.Thread(target=lambda: response.close(), daemon=True).start()


class Bridge:
    """SSE subscribe loop + a bounded pool that runs the requests, and the
    new-message watcher beside them (unless MESSAGES_WATCH=0)."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.tokens = TokenSource(cfg.auth_token_url, cfg.service_key)
        self.stop_event = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="wx-messages")
        self._queued = 0
        self._queued_lock = threading.Lock()
        self._response = None
        self._response_lock = threading.Lock()
        self._consecutive_401 = 0
        self._thread: Optional[threading.Thread] = None
        self.watcher: Optional[Watcher] = Watcher(cfg, self.tokens) if cfg.watch else None

    # lifecycle
    def start(self) -> None:
        self._thread = threading.Thread(target=self._subscribe_loop, name="subscribe", daemon=True)
        self._thread.start()
        log.info("messages bridge started, channel=%s, %s", CHANNEL, self.cfg.messages_url)
        if self.watcher is not None:
            self.watcher.start()
        else:
            log.info("new-message watcher off (MESSAGES_WATCH)")

    def stop(self) -> None:
        self.stop_event.set()
        if self.watcher is not None:
            self.watcher.stop()
        with self._response_lock:
            response = self._response
        if response is not None:
            abort_response(response)
        if self._thread is not None:
            self._thread.join(timeout=5)
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _headers(self, extra: Optional[dict] = None) -> dict:
        headers = {"User-Agent": USER_AGENT}
        token = self.tokens.get()
        if token:
            headers["Authorization"] = "Bearer " + token
        if extra:
            headers.update(extra)
        return headers

    # answering
    def post_answer(self, body: bytes) -> None:
        for attempt in (1, 2):
            req = urllib.request.Request(
                self.cfg.answer_url, data=body, method="POST",
                headers=self._headers({"Content-Type": "application/json"}))
            try:
                with urllib.request.urlopen(req, timeout=ANSWER_TIMEOUT) as resp:
                    resp.read()
                return
            except urllib.error.HTTPError as e:
                text = e.read(300).decode("utf-8", errors="replace")
                if e.code == 401 and attempt == 1:
                    log.warning("answer got 401, refreshing token and retrying once")
                    self.tokens.invalidate()
                    continue
                raise PushError("answer failed: HTTP %s %s" % (e.code, text), e.code)
            except PushError:
                raise
            except Exception as e:
                raise PushError("answer failed: %s" % e)

    def post_file(self, request: str, up: Upload) -> None:
        """Stream the attachment's bytes to the server (never read whole into memory)."""
        headers = {"Content-Type": up.content_type, "Content-Length": str(up.size),
                   "X-Messages-Name": urllib.parse.quote(up.name, safe=""),
                   "X-Messages-Variant": up.variant}
        for attempt in (1, 2):
            with open(up.path, "rb") as f:
                req = urllib.request.Request(self.cfg.file_url(request), data=f, method="POST",
                                             headers=self._headers(headers))
                try:
                    with urllib.request.urlopen(req, timeout=UPLOAD_TIMEOUT) as resp:
                        resp.read()
                    return
                except urllib.error.HTTPError as e:
                    text = e.read(300).decode("utf-8", errors="replace")
                    if e.code == 401 and attempt == 1:
                        log.warning("upload got 401, refreshing token and retrying once")
                        self.tokens.invalidate()
                        continue
                    raise PushError("upload failed: HTTP %s %s" % (e.code, text), e.code)
                except PushError:
                    raise
                except Exception as e:
                    raise PushError("upload failed: %s" % e)

    def serve_attachment(self, info: dict) -> bool:
        """The `attachment` op: extract into a private temp directory, upload the
        bytes, remove the directory whatever happens. Errors are answered on the
        answer endpoint. Returns True when the bytes were uploaded."""
        request = _s(info.get("request"))
        # mkdtemp creates the directory with mode 0700 (owner only)
        workdir = tempfile.mkdtemp(prefix="wx-messages-")
        try:
            try:
                up = prepare_attachment(self.cfg, parse_params(info), workdir)
            except OpError as e:
                error = one_line(str(e))
            except Exception as e:  # a bad request must never kill the daemon
                log.exception("attachment op crashed")
                error = one_line("bridge error: %s" % e.__class__.__name__)
            else:
                try:
                    self.post_file(request, up)
                    return True
                except PushError as e:
                    if e.status == 404:
                        raise  # the reader is gone; nobody to tell
                    log.warning("%s", e)
                    error = "attachment too large" if e.status == 413 else \
                        ("upload failed: HTTP %s" % e.status if e.status else "upload failed")
            body = {"request": request, "ok": False, "error": error}
            self.post_answer(json.dumps(body, ensure_ascii=False).encode("utf-8"))
            log.debug("attachment error: %s", error)
            return False
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def handle_frame(self, info: dict) -> None:
        """Runs in a worker thread."""
        started = time.monotonic()
        try:
            if _s(info.get("op")) == ATTACHMENT_OP:
                ok = self.serve_attachment(info)
                log.info("op=%s %s %.2fs", ATTACHMENT_OP, "ok" if ok else "error", time.monotonic() - started)
                return
            body, count = run_op(self.cfg, info)
            data = fit_answer(_s(info.get("op")), body)
            ok = body.get("ok")
            self.post_answer(data)
            log.info("op=%s %s count=%d %.2fs", _s(info.get("op")) or "?", "ok" if ok else "error",
                     count, time.monotonic() - started)
            if not ok:
                log.debug("op error: %s", body.get("error"))
        except PushError as e:
            hint = ""
            if e.status == 403 and "1010" in str(e):
                hint = " (Cloudflare 1010: the User-Agent was blocked)"
            elif e.status == 403:
                hint = " (the service key probably lacks scope messages:bridge)"
            elif e.status == 404:
                hint = " (the reader already gave up, or the request was not rung for this account)"
            log.warning("%s%s", e, hint)
        except Exception:
            log.exception("request failed")
        finally:
            with self._queued_lock:
                self._queued -= 1

    # subscribe
    def _subscribe_loop(self) -> None:
        backoff = BACKOFF_INITIAL
        while not self.stop_event.is_set():
            status, got_bytes = self._subscribe_once()
            if self.stop_event.is_set():
                break
            if got_bytes:
                backoff = BACKOFF_INITIAL
            if status == 401:
                self._consecutive_401 += 1
                self.tokens.invalidate()
                if self._consecutive_401 <= 1:
                    log.warning("subscribe got 401, token invalidated, reconnecting now")
                    continue
                log.warning("subscribe got 401 again, retrying in %.0fs (check the service key)", backoff)
            else:
                self._consecutive_401 = 0
                log.warning("subscribe ended (%s), reconnecting in %.0fs", status, backoff)
            self.stop_event.wait(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX)

    def _subscribe_once(self) -> Tuple[object, bool]:
        """One connection. Returns (status, got_bytes): status is an HTTP code,
        "connect_error" or "closed"."""
        try:
            req = urllib.request.Request(self.cfg.events_url,
                                         headers=self._headers({"Accept": "text/event-stream"}))
            response = urllib.request.urlopen(req, timeout=STREAM_READ_TIMEOUT)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return 401, False
            hint = ""
            if e.code == 403:
                body = e.read(200).decode("utf-8", errors="replace")
                hint = " (Cloudflare 1010: User-Agent blocked)" if "1010" in body else \
                    " (service key probably lacks scope messages:bridge)"
            log.warning("subscribe failed: HTTP %s%s", e.code, hint)
            return e.code, False
        except PushError as e:  # token exchange failure
            log.warning("%s", e)
            return e.status or "token_error", False
        except Exception as e:
            log.warning("subscribe connect error: %s", e)
            return "connect_error", False

        log.info("subscribed to message requests")
        got_bytes = False
        parser = FrameParser()
        with self._response_lock:
            self._response = response
        try:
            while not self.stop_event.is_set():
                try:
                    raw = response.readline()
                except Exception:
                    break  # read stall (>60 s) or closed by stop()
                if not raw:
                    break  # server closed
                got_bytes = True
                for event, data in parser.feed(raw.decode("utf-8", errors="replace")):
                    self._dispatch(event, data)
            return "closed", got_bytes
        finally:
            with self._response_lock:
                self._response = None
            try:
                response.close()
            except Exception:
                pass

    def _dispatch(self, event: str, data: str) -> None:
        if event != "notification" or not data:
            return
        try:
            payload = json.loads(data)
        except ValueError:
            log.warning("frame data is not JSON (%d chars)", len(data))
            return
        if not isinstance(payload, dict):
            return
        info = payload.get("data")
        if not isinstance(info, dict):
            info = {}
        frame_type = info.get("type") or payload.get("notification_type")
        if frame_type != FRAME_TYPE:
            log.info("ignoring frame type %r", frame_type)
            return
        if not _s(info.get("request")):
            log.warning("request frame without a request id ignored")
            return
        with self._queued_lock:
            if self._queued >= WORKERS + MAX_QUEUED:
                log.warning("too many requests waiting, frame dropped")
                return
            self._queued += 1
        try:
            self.pool.submit(self.handle_frame, info)
        except RuntimeError:  # pool shut down
            with self._queued_lock:
                self._queued -= 1


# -- entry point -------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Answer the website's messages app from the local `wx` CLI.")
    p.add_argument("--check", action="store_true",
                   help="validate config, show the derived account, run `wx --version`; exit 1 on problems")
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return p


def run_check(cfg: Config) -> int:
    bad = list(cfg.problems())
    print("events url: %s" % cfg.events_url)
    print("answer url: %s" % cfg.answer_url)
    print("event url:  %s" % cfg.event_url)
    print("watcher:    %s" % ("on, wx watch --interval %d" % cfg.interval_ms if cfg.watch else "off (MESSAGES_WATCH)"))
    print("token url:  %s" % (cfg.auth_token_url or "(none, no Authorization header)"))
    print("account:    %s (own wxid: %s)" % (cfg.account or "(unset)", cfg.own or "(unknown)"))
    print("label:      %s" % (cfg.label or "(none)"))
    try:
        p = subprocess.run([cfg.wx_bin, "--version"], capture_output=True, timeout=WX_TIMEOUT)
        if p.returncode == 0:
            print("wx:         %s" % p.stdout.decode("utf-8", errors="replace").strip())
        else:
            bad.append("%s --version exited with code %d" % (cfg.wx_bin, p.returncode))
    except (OSError, subprocess.TimeoutExpired) as e:
        bad.append("cannot run %s: %s" % (cfg.wx_bin, e))
    for msg in bad:
        print("problem: " + msg)
    return 1 if bad else 0


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        stream=sys.stderr)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows consoles default to a legacy codepage
    load_env_file(os.path.join(HERE, ".env"))
    cfg = Config.from_env()

    if args.check:
        return run_check(cfg)

    problems = cfg.problems()
    if problems:
        for msg in problems:
            log.error("config: %s", msg)
        return 2
    bridge = Bridge(cfg)
    done = threading.Event()

    def _shutdown(signum, frame):
        done.set()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)
    bridge.start()
    while not done.wait(1.0):
        pass
    bridge.stop()
    log.info("messages bridge stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
