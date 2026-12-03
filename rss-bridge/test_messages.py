"""Tests for messages.py. A fake `wx` (a tiny script printing invented fixtures)
and an in-process fake server (SSE endpoint + answer and event endpoints). No
real network beyond 127.0.0.1, no real chats: every message text is made up."""

import json
import os
import queue
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import messages

OWN = "wxid_me"
GROUP = "100@chatroom"
FRIEND = "wxid_friend"

SESSIONS = {"meta": {}, "sessions": [
    {"chat": "Family", "chat_type": "group", "is_group": True, "last_msg_type": "text", "last_sender": "Bob",
     "summary": "x" * 300, "time": "09:00", "timestamp": 1796202000, "unread": 3, "username": GROUP},
    {"chat": "Alice", "chat_type": "private", "is_group": False, "last_msg_type": "text", "last_sender": "",
     "summary": "hi", "time": "08:00", "timestamp": 1796198400, "unread": 0, "username": FRIEND},
    {"chat": "News Daily", "chat_type": "official_account", "is_group": False, "last_msg_type": "appmsg",
     "last_sender": "", "summary": "", "time": "07:00", "timestamp": 1796194800, "unread": 1, "username": "gh_news"},
    {"chat": "Folded", "chat_type": "folded", "is_group": False, "last_msg_type": "text", "last_sender": "",
     "summary": "", "time": "06:00", "timestamp": 0, "unread": 0, "username": "@placeholder_foldgroup"},
]}
CONTACTS = [{"display": "Alice", "username": FRIEND}, {"display": "Alicia Keys", "username": "wxid_alicia"}]


def hrow(ts, local_id, content, sender_username, sender, type_id="text", **kw):
    r = {"content": content, "local_id": local_id, "sender": sender, "sender_contact_display": "",
         "sender_group_nickname": "", "sender_username": sender_username, "time": "00:00", "timestamp": ts,
         "type": type_id, "type_code": 1, "type_id": type_id}
    if not sender_username:
        del r["sender_username"]
    r.update(kw)
    return r


GROUP_ROWS = [
    hrow(1000, 1, "first", "wxid_bob", "Bob"),
    hrow(1010, 2, "mine", OWN, "Me"),
    hrow(1020, 3, "pic", "wxid_bob", "Bob", "image"),
    hrow(1030, 4, "<sysmsg/>", "", "", "system"),
    hrow(1040, 5, "weird", "wxid_bob", "Bob", "newtype"),
    hrow(1050, 6, "link text", "wxid_bob", "Bob", "appmsg", url="https://example.com/a"),
]
FRIEND_ROWS = [
    hrow(2000, 1, "hello", "", ""),
    hrow(2010, 2, "my reply", "", "Me"),
]
FILES = "wxid_files"
FILE_ROWS = [
    hrow(3000, 7, "[图片] local_id=7", "", "", "image", type_code=3),
    hrow(3010, 8, "[文件] 季度 报告.pdf (1.2 KB, pdf)", "", "", "appmsg", type_code=49, appmsg_type=6,
         file_name="季度 报告.pdf", file_size=1234, file_ext="pdf", file_md5="0" * 32),
    # what wx before the file_* fields printed: no attachment, no guessing from content
    hrow(3020, 9, "[文件] old.zip (2 KB, zip)", "", "", "appmsg", type_code=49, appmsg_type=6),
    hrow(3030, 10, "[链接] a link", "", "", "appmsg", type_code=49, appmsg_type=5, url="https://example.com/b"),
]
IMAGE_BYTES = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 4
FILE_BYTES = "报告内容\n".encode("utf-8") * 500
FILE_NAME = "季度 报告 (final).pdf"


def fake_extract(argv):
    """Emulates `wx extract <id> -o <path> --overwrite --json` for an invented chat."""
    import base64
    wx_id, out = argv[1], argv[argv.index("-o") + 1]
    payload = json.loads(base64.urlsafe_b64decode(wx_id + "=" * (-len(wx_id) % 4)))
    mode = os.environ.get("FAKE_WX_MODE", "")

    def err(text):  # wx (Rust) writes UTF-8 whatever the console code page
        sys.stderr.buffer.write(text.encode("utf-8"))

    if mode == "missing":
        err("启动 wx-daemon...\nError: file not downloaded on this machine: 找不到 \"a.pdf\" 的本地文件\n")
        sys.exit(1)
    if mode == "nodat":
        err("Error: 找不到本地 .dat（md5=abc chat=x create_time=1）— 微信可能尚未下载该附件\n")
        sys.exit(1)
    if mode == "ambiguous":
        err("Error: ambiguous: 2 个本地文件都叫 \"a.pdf\"\n  且大小相同\n")
        sys.exit(1)
    data = IMAGE_BYTES if payload["kind"] == "image" else FILE_BYTES
    with open(out, "wb") as f:
        f.write(data)
    if payload["kind"] == "image":
        print(json.dumps({"kind": "image", "md5": "ab" * 16, "dat_path": os.environ.get("FAKE_WX_DAT", "/a/Img/ab_t.dat"),
                          "dat_size": 99, "output": out, "output_size": len(data), "format": "jpg",
                          "decoder": "v2"}))
    else:
        print(json.dumps({"kind": "file", "name": FILE_NAME, "source_path": "/a/msg/file/2026-12/x.pdf",
                          "output": out, "output_size": len(data), "matched_by": "md5", "md5": "cd" * 16}))


def wrow(username, chat, content, is_group=False, sender="", sender_username="", ts=1796202000):
    """One message as `wx watch --json` prints it."""
    r = {"chat": chat, "username": username, "is_group": is_group,
         "chat_type": "group" if is_group else "private", "timestamp": ts, "time": "09:00",
         "sender": sender, "content": content, "type": "text", "type_id": "text"}
    if is_group:
        r.update(sender_username=sender_username, sender_contact_display=sender, sender_group_nickname="")
    return r


WATCH_CYCLES = [
    [wrow(GROUP, "Family", "dinner at seven?", True, "Bob", "wxid_bob"),
     wrow(GROUP, "Family", "fine by me", True, "Me", OWN),
     wrow(FRIEND, "Alice", "are you free?")],
    [wrow(FRIEND, "Alice", "my own reply", sender="Me"),
     wrow(FRIEND, "Alice", "code 123456", ts=1796202060)],
]


def fake_watch(argv):
    """Emulates `wx watch --json --interval N`: a status line on stderr, then one
    pretty-printed array per cycle (FAKE_WX_WATCH names a JSON file holding the
    cycles), then an exit with FAKE_WX_WATCH_EXIT (default 0)."""
    sys.stderr.write("watching session.db(+wal) (poll %sms)\n" % argv[argv.index("--interval") + 1])
    path = os.environ.get("FAKE_WX_WATCH")
    cycles = []
    if path:
        with open(path, encoding="utf-8") as f:
            cycles = json.load(f)
    for cycle in cycles:
        sys.stdout.write(json.dumps(cycle, ensure_ascii=False, indent=2) + "\n")
        sys.stdout.flush()
    sys.exit(int(os.environ.get("FAKE_WX_WATCH_EXIT", "0")))


def history_doc(username, chat, chat_type, rows):
    return {"chat": chat, "chat_type": chat_type, "count": len(rows), "is_group": chat_type == "group",
            "messages": rows, "meta": {}, "username": username}


def fake_history(argv):
    """Emulates the measured cursor semantics: exclusive, newest -n of the window."""
    chat = argv[1]
    n = int(argv[argv.index("-n") + 1])
    rows = {GROUP: ("Family", "group", GROUP_ROWS), FRIEND: ("Alice", "private", FRIEND_ROWS),
            FILES: ("Files", "private", FILE_ROWS)}.get(chat)
    if rows is None:
        sys.stderr.write("chat not found: %s\n" % chat)
        sys.exit(1)
    name, ctype, data = rows
    data = list(data)
    if "--before" in argv:
        t = int(argv[argv.index("--before") + 1])
        data = [r for r in data if r["timestamp"] > t]
    if "--after" in argv:
        t = int(argv[argv.index("--after") + 1])
        data = [r for r in data if r["timestamp"] < t]
    data = data[-n:]
    print(json.dumps(history_doc(chat, name, ctype, data)))


FAKE_WX = r'''
import json, os, sys
argv = sys.argv[1:]
with open(os.environ["FAKE_WX_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps(argv) + "\n")
mode = os.environ.get("FAKE_WX_MODE", "")
sys.path.insert(0, os.environ["FAKE_WX_HERE"])
import test_messages as t
cmd = argv[0]
if mode == "fail":
    sys.stderr.write("daemon not running\n   second line\n"); sys.exit(1)
if mode == "garbage":
    print("not json at all"); sys.exit(0)
if cmd == "--version":
    print("wx 0.6.3")
elif cmd == "sessions":
    print(json.dumps(t.SESSIONS))
elif cmd == "contacts":
    print(json.dumps(t.CONTACTS))
elif cmd == "history":
    t.fake_history(argv)
elif cmd == "extract":
    t.fake_extract(argv)
elif cmd == "watch":
    t.fake_watch(argv)
elif cmd == "search":
    print(json.dumps({"count": 3, "keyword": argv[1], "meta": {}, "results": [
        {"chat": "Family", "content": "newer hit", "sender": "Bob", "source": "", "time": "", "timestamp": 1500,
         "type": "text", "type_code": 1, "type_id": "text", "username": "100@chatroom"},
        {"chat": "Family", "content": "older hit", "sender": "Me", "source": "", "time": "", "timestamp": 1400,
         "type": "text", "type_code": 1, "type_id": "text", "username": "100@chatroom"},
        {"chat": "Other", "content": "elsewhere", "sender": "Z", "source": "", "time": "", "timestamp": 1450,
         "type": "image", "type_code": 3, "type_id": "image", "username": "wxid_other"}]}))
else:
    sys.stderr.write("unknown command\n"); sys.exit(2)
'''


class FakeServer:
    """SSE endpoint + answer endpoint on 127.0.0.1."""

    def __init__(self):
        self.frames = queue.Queue()
        self.answers = queue.Queue()
        self.connects = []  # (path, headers)
        self.answer_status = [200]  # popped per POST, last one sticks
        self.stop = threading.Event()
        self.generation = 0  # drop_streams() bumps it; handlers of older generations end
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.connects.append((self.path, dict(self.headers)))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                mine = outer.generation
                while not outer.stop.is_set() and outer.generation == mine:
                    try:
                        item = outer.frames.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    self.wfile.write(item.encode("utf-8"))
                    self.wfile.flush()

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                status = outer.answer_status.pop(0) if len(outer.answer_status) > 1 else outer.answer_status[0]
                if status == 200 and self.path.startswith("/messages/api/bridge/file"):
                    # raw upload: bytes as received, header names lower-cased
                    outer.answers.put((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
                elif status == 200:
                    outer.answers.put((self.path, dict(self.headers), json.loads(body.decode("utf-8"))))
                self.send_response(status)
                self.end_headers()
                self.wfile.write(b'{"received":true}')

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d/messages" % self.httpd.server_address[1]

    def ring(self, request, op, params, typ="messages-request"):
        payload = {"notification_type": typ, "title": "", "content": "", "require_interaction": False,
                   "silent": True, "tag": typ,
                   "data": {"type": typ, "request": request, "op": op, "params": json.dumps(params)}}
        self.frames.put("event: notification\ndata: %s\n\n" % json.dumps(payload))

    def drop_streams(self):
        self.generation += 1

    def close(self):
        self.stop.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def make_wx(tmp, log):
    here = os.path.dirname(os.path.abspath(__file__))
    script = os.path.join(tmp, "fakewx.py")
    with open(script, "w", encoding="utf-8") as f:
        f.write(FAKE_WX)
    if os.name == "nt":
        path = os.path.join(tmp, "fakewx.cmd")
        with open(path, "w") as f:
            f.write('@"%s" "%s" %%*\r\n' % (sys.executable, script))
    else:
        path = os.path.join(tmp, "fakewx")
        with open(path, "w") as f:
            f.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, script))
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
    os.environ["FAKE_WX_LOG"] = log
    os.environ["FAKE_WX_HERE"] = here
    os.environ.pop("FAKE_WX_MODE", None)
    return path


class Base(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.log = os.path.join(self.tmpdir.name, "calls.log")
        open(self.log, "w").close()
        self.wx = make_wx(self.tmpdir.name, self.log)
        # the watcher has its own tests (WatcherTest); here it stays off
        self.cfg = messages.Config(wx_bin=self.wx, account=OWN, own=OWN, auth_token_url="",
                                   messages_url="http://127.0.0.1:1/messages", watch=False)

    def tearDown(self):
        for name in ("FAKE_WX_MODE", "FAKE_WX_WATCH", "FAKE_WX_WATCH_EXIT"):
            os.environ.pop(name, None)
        self.tmpdir.cleanup()

    def calls(self):
        with open(self.log, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]


class OwnWxidTest(unittest.TestCase):
    def test_segment_above_db_storage(self):
        self.assertEqual(messages.derive_own_wxid("/home/u/Documents/xwechat_files/wxid_abc123def45_9z8y/db_storage"),
                         "wxid_abc123def45")

    def test_windows_path(self):
        self.assertEqual(messages.derive_own_wxid("C:\\x\\xwechat_files\\wxid_k1_ab12\\db_storage"), "wxid_k1")

    def test_custom_wxid_by_db_storage(self):
        self.assertEqual(messages.derive_own_wxid("/a/xwechat_files/andy_name_ab12/db_storage"), "andy_name")

    def test_no_match(self):
        self.assertEqual(messages.derive_own_wxid("/a/b/c"), "")

    def test_from_env_account_default_and_override(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "config.json")
            with open(p, "w") as f:
                json.dump({"db_dir": "/x/wxid_me_ab12/db_storage"}, f)
            cfg = messages.Config.from_env({}, p)
            self.assertEqual((cfg.account, cfg.own), ("wxid_me", "wxid_me"))
            cfg = messages.Config.from_env({"MESSAGES_ACCOUNT": "other"}, p)
            self.assertEqual((cfg.account, cfg.own), ("other", "wxid_me"))
            self.assertTrue(messages.Config.from_env({}, os.path.join(d, "none.json")).problems())


class ConfigTest(unittest.TestCase):
    def test_auth_url_rules(self):
        c = messages.Config.from_env({"MESSAGES_ACCOUNT": "a"}, "x")
        self.assertEqual(c.auth_token_url, "https://xxxxxxyz.xyz/auth/token")
        self.assertIn("MESSAGES_SERVICE_KEY", " ".join(c.problems()))
        c = messages.Config.from_env({"MESSAGES_ACCOUNT": "a", "AUTH_TOKEN_URL": ""}, "x")
        self.assertEqual((c.auth_token_url, c.problems()), ("", []))

    def test_urls(self):
        c = messages.Config.from_env({"MESSAGES_ACCOUNT": "wxid_a", "MESSAGES_LABEL": "My phone",
                                      "SITE_URL": "https://s.example/", "AUTH_TOKEN_URL": ""}, "x")
        self.assertEqual(c.events_url, "https://s.example/messages/api/bridge/events?channel=wechat&account=wxid_a&label=My+phone")
        self.assertEqual(c.answer_url, "https://s.example/messages/api/bridge/answer")
        c = messages.Config.from_env({"MESSAGES_ACCOUNT": "a", "MESSAGES_URL": "http://localhost:24080/messages/"}, "x")
        self.assertEqual(c.events_url, "http://localhost:24080/messages/api/bridge/events?channel=wechat&account=a")

    def test_bad_account(self):
        c = messages.Config.from_env({"MESSAGES_ACCOUNT": "bad id", "AUTH_TOKEN_URL": ""}, "x")
        self.assertTrue(c.problems())

    def test_watch_switch_and_interval(self):
        base = {"MESSAGES_ACCOUNT": "wxid_a", "AUTH_TOKEN_URL": "", "SITE_URL": "https://s.example"}
        c = messages.Config.from_env(base, "x")
        self.assertEqual((c.watch, c.interval_ms, c.problems()), (True, 1500, []))
        self.assertEqual(c.event_url, "https://s.example/messages/api/bridge/event?channel=wechat&account=wxid_a")
        for off in ("0", "off", "False", " no "):
            self.assertFalse(messages.Config.from_env(dict(base, MESSAGES_WATCH=off), "x").watch)
        self.assertTrue(messages.Config.from_env(dict(base, MESSAGES_WATCH="1"), "x").watch)
        c = messages.Config.from_env(dict(base, WATCH_INTERVAL_MS="800"), "x")
        self.assertEqual(c.interval_ms, 800)
        self.assertIn("WATCH_INTERVAL_MS", " ".join(messages.Config.from_env(dict(base, WATCH_INTERVAL_MS="abc"), "x").problems()))
        self.assertIn("at least 100", " ".join(messages.Config.from_env(dict(base, WATCH_INTERVAL_MS="50"), "x").problems()))
        # with the watcher off its interval is not checked
        self.assertEqual(messages.Config.from_env(dict(base, MESSAGES_WATCH="0", WATCH_INTERVAL_MS="abc"), "x").problems(), [])


class OpsTest(Base):
    def run_op(self, op, params):
        body, count = messages.run_op(self.cfg, {"request": "r1", "op": op, "params": json.dumps(params)})
        return body, count

    def test_conversations_recent(self):
        body, count = self.run_op("conversations", {"limit": 10})
        self.assertEqual(self.calls(), [["sessions", "-n", "10", "--json"]])
        self.assertTrue(body["ok"])
        convs = body["result"]["conversations"]
        self.assertEqual(count, 4)
        self.assertEqual(convs[0], {"id": GROUP, "name": "Family", "kind": "group", "last_at": "2026-12-02T09:00:00Z",
                                    "unread": 3, "preview": "x" * 200})
        self.assertEqual([c["kind"] for c in convs], ["group", "private", "official", "other"])
        self.assertNotIn("last_at", convs[3])
        self.assertNotIn("preview", convs[3])

    def test_conversations_query_merges_sessions_and_contacts(self):
        body, _ = self.run_op("conversations", {"query": "ali", "limit": 50})
        convs = body["result"]["conversations"]
        self.assertEqual([c["id"] for c in convs], [FRIEND, "wxid_alicia"])
        self.assertEqual(convs[0]["last_at"], "2026-12-02T08:00:00Z")  # filled from the session
        self.assertNotIn("last_at", convs[1])  # contacts only
        self.assertEqual(convs[1]["kind"], "private")
        self.assertEqual(self.calls()[1], ["contacts", "-q", "ali", "-n", "50", "--json"])

    def test_conversations_query_finds_group_and_official_in_sessions(self):
        body, _ = self.run_op("conversations", {"query": "FAM"})
        self.assertEqual([(c["id"], c["kind"]) for c in body["result"]["conversations"]], [(GROUP, "group")])
        body, _ = self.run_op("conversations", {"query": "news"})
        self.assertEqual(body["result"]["conversations"][0]["kind"], "official")

    def test_contact_kind_from_id(self):
        self.assertEqual(messages.map_contact({"display": "g", "username": "9@chatroom"})["kind"], "group")
        self.assertEqual(messages.map_contact({"display": "g", "username": "gh_x"})["kind"], "official")

    def test_read_group_window_and_mapping(self):
        body, count = self.run_op("read", {"conversation": GROUP, "limit": 200})
        self.assertEqual(self.calls(), [["history", GROUP, "-n", "201", "--json"]])
        res = body["result"]
        self.assertEqual(res["conversation"], {"id": GROUP, "name": "Family", "kind": "group"})
        self.assertFalse(res["truncated"])
        self.assertEqual(count, 6)
        m = res["messages"]
        self.assertEqual([x["sent_at"] for x in m], sorted(x["sent_at"] for x in m))
        self.assertEqual(m[0], {"id": "1000:1", "conversation": GROUP, "conversation_name": "Family",
                                "direction": "in", "from": {"id": "wxid_bob", "name": "Bob"},
                                "sent_at": "1970-01-01T00:16:40Z", "kind": "text", "text": "first"})
        self.assertEqual(m[1]["direction"], "out")
        self.assertEqual(m[1]["from"], {"id": OWN, "name": "Me"})
        self.assertEqual(m[2]["kind"], "image")
        self.assertEqual(m[3]["kind"], "system")
        self.assertEqual(m[3]["from"], {"id": "", "name": ""})
        self.assertEqual(m[4]["kind"], "other")
        self.assertEqual(m[5]["url"], "https://example.com/a")
        self.assertNotIn("url", m[0])

    def test_read_private_direction(self):
        body, _ = self.run_op("read", {"conversation": FRIEND})
        m = body["result"]["messages"]
        self.assertEqual(body["result"]["conversation"]["kind"], "private")
        self.assertEqual((m[0]["direction"], m[0]["from"]), ("in", {"id": FRIEND, "name": "Alice"}))
        self.assertEqual((m[1]["direction"], m[1]["from"]), ("out", {"id": OWN, "name": "Me"}))

    def test_read_truncated_keeps_newest(self):
        body, _ = self.run_op("read", {"conversation": GROUP, "limit": 4})
        self.assertEqual(self.calls(), [["history", GROUP, "-n", "5", "--json"]])
        res = body["result"]
        self.assertTrue(res["truncated"])
        self.assertEqual([x["id"] for x in res["messages"]], ["1020:3", "1030:4", "1040:5", "1050:6"])

    def test_read_exact_fit_is_not_truncated(self):
        body, _ = self.run_op("read", {"conversation": GROUP, "limit": 6})
        self.assertFalse(body["result"]["truncated"])
        self.assertEqual(len(body["result"]["messages"]), 6)

    def test_read_window_cursors(self):
        # since inclusive (1010), until exclusive (1040)
        since, until = "1970-01-01T00:16:50Z", "1970-01-01T00:17:20Z"
        body, _ = self.run_op("read", {"conversation": GROUP, "since": since, "until": until, "limit": 50})
        self.assertEqual(self.calls(), [["history", GROUP, "-n", "51", "--json", "--before", "1009", "--after", "1040"]])
        self.assertEqual([x["id"] for x in body["result"]["messages"]], ["1010:2", "1020:3", "1030:4"])

    def test_read_since_with_offset_and_naive(self):
        self.assertEqual(messages.parse_rfc3339("1970-01-01T08:00:10+08:00", "since"), 10)
        self.assertEqual(messages.parse_rfc3339("1970-01-01T00:00:10", "since"), 10)
        body, _ = self.run_op("read", {"conversation": GROUP, "since": "yesterday"})
        self.assertFalse(body["ok"])
        self.assertIn("since", body["error"])

    def test_read_unknown_conversation(self):
        body, _ = self.run_op("read", {"conversation": "nobody@chatroom"})
        self.assertEqual(body, {"request": "r1", "ok": False, "error": "chat not found: nobody@chatroom"})

    def test_read_fuzzy_match_is_refused(self):
        # wx matched a different chat than the id asked for
        with mock.patch.object(messages, "run_wx", return_value=history_doc(FRIEND, "Alice", "private", [])):
            body, _ = self.run_op("read", {"conversation": "Ali"})
        self.assertEqual(body["error"], "unknown conversation")

    def test_read_text_cut(self):
        big = hrow(5, 1, "y" * 70000, "wxid_bob", "Bob")
        with mock.patch.object(messages, "run_wx", return_value=history_doc(GROUP, "Family", "group", [big])):
            body, _ = self.run_op("read", {"conversation": GROUP})
        self.assertEqual(len(body["result"]["messages"][0]["text"]), 64000)

    def test_search(self):
        body, count = self.run_op("search", {"query": "hit", "conversations": [GROUP], "limit": 20,
                                             "since": "1970-01-01T00:00:00Z", "until": "2030-01-01T00:00:00Z"})
        args = self.calls()[0]
        self.assertEqual(args[:6], ["search", "hit", "-n", "20", "--json", "--in"])
        self.assertEqual(args[6], GROUP)
        self.assertEqual(args[7], "--since")
        self.assertRegex(args[8], r"^\d{4}-\d\d-\d\d$")
        self.assertEqual(args[9], "--until")
        msgs = body["result"]["messages"]
        self.assertEqual(count, 2)  # the row of another conversation is dropped
        self.assertEqual([m["text"] for m in msgs], ["older hit", "newer hit"])  # ascending
        m = msgs[1]
        self.assertTrue(m["id"].startswith("1500:") and len(m["id"]) == len("1500:") + 10)
        self.assertEqual((m["direction"], m["from"], m["conversation"], m["conversation_name"], m["kind"]),
                         ("in", {"id": "", "name": "Bob"}, GROUP, "Family", "text"))
        self.assertEqual(msgs[0]["id"], messages.map_search_row(
            {"timestamp": 1400, "username": GROUP, "sender": "Me", "content": "older hit"})["id"])  # stable

    def test_search_exact_second_window(self):
        body, _ = self.run_op("search", {"query": "hit", "since": "1970-01-01T00:23:21Z"})  # 1401
        self.assertEqual(len(body["result"]["messages"]), 2)  # 1500 and 1450 (other conversation, no filter)
        body, _ = self.run_op("search", {"query": "hit", "until": "1970-01-01T00:24:10Z"})  # 1450 exclusive
        self.assertEqual([m["sent_at"] for m in body["result"]["messages"]], ["1970-01-01T00:23:20Z"])

    def test_search_multiple_in_and_validation(self):
        self.run_op("search", {"query": "hit", "conversations": [GROUP, FRIEND]})
        a = self.calls()[0]
        self.assertEqual([a[i + 1] for i, v in enumerate(a) if v == "--in"], [GROUP, FRIEND])
        body, _ = self.run_op("search", {"query": ""})
        self.assertFalse(body["ok"])
        body, _ = self.run_op("search", {"query": "x", "conversations": "nope"})
        self.assertFalse(body["ok"])

    def test_unknown_op_and_bad_params(self):
        body, _ = messages.run_op(self.cfg, {"request": "r1", "op": "send", "params": "{}"})
        self.assertEqual(body, {"request": "r1", "ok": False, "error": "unknown op"})
        body, _ = messages.run_op(self.cfg, {"request": "r1", "op": "read", "params": "{oops"})
        self.assertEqual(body["error"], "params is not JSON")
        body, _ = messages.run_op(self.cfg, {"request": "r1", "op": "read", "params": "[1]"})
        self.assertEqual(body["error"], "params is not an object")

    def test_wx_failure_is_one_line_from_stderr(self):
        os.environ["FAKE_WX_MODE"] = "fail"
        body, _ = self.run_op("conversations", {})
        self.assertEqual(body, {"request": "r1", "ok": False, "error": "daemon not running second line"})

    def test_wx_garbage_output(self):
        os.environ["FAKE_WX_MODE"] = "garbage"
        body, _ = self.run_op("conversations", {})
        self.assertEqual(body["error"], "wx printed output that is not JSON")

    def test_error_capped_at_500(self):
        with mock.patch.object(messages, "run_wx", side_effect=messages.OpError("e" * 900)):
            body, _ = self.run_op("conversations", {})
        self.assertEqual(len(body["error"]), 500)

    def test_wx_missing_binary(self):
        self.cfg.wx_bin = os.path.join(self.tmpdir.name, "no-such-wx")
        body, _ = self.run_op("conversations", {})
        self.assertFalse(body["ok"])
        self.assertTrue(body["error"].startswith("cannot run wx"))

    def test_wx_timeout(self):
        import subprocess
        with mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("wx", 30)):
            body, _ = self.run_op("conversations", {})
        self.assertEqual(body["error"], "wx timed out after 30 s")

    def test_unexpected_exception_never_escapes(self):
        with mock.patch.object(messages, "run_wx", side_effect=ValueError("boom")):
            body, _ = self.run_op("conversations", {})
        self.assertEqual(body["ok"], False)

    def test_oversized_answer_is_trimmed(self):
        rows = [{"id": str(i), "text": "z" * 100000} for i in range(100)]
        body = {"request": "r", "ok": True, "result": {"messages": rows, "truncated": False}}
        data = messages.fit_answer("read", body)
        self.assertLessEqual(len(data), messages.MAX_ANSWER_BYTES)
        out = json.loads(data)
        self.assertTrue(out["result"]["truncated"])
        self.assertEqual(out["result"]["messages"][-1]["id"], "99")  # newest kept


class DaemonBase(Base):
    def start(self):
        self.server = FakeServer()
        self.cfg.messages_url = self.server.base
        self.cfg.label = "Laptop"
        self.bridge = messages.Bridge(self.cfg)
        self.bridge.start()
        self.addCleanup(self.finish)
        deadline = time.time() + 5
        while not self.server.connects and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(self.server.connects, "bridge did not connect")

    def finish(self):
        self.server.stop.set()  # ends the SSE handlers, so the reader returns at once
        self.bridge.stop()
        self.server.close()

    def answer(self, timeout=10):
        return self.server.answers.get(timeout=timeout)


class DaemonTest(DaemonBase):
    def test_connect_url_and_headers(self):
        self.start()
        path, headers = self.server.connects[0]
        self.assertEqual(path, "/messages/api/bridge/events?channel=wechat&account=wxid_me&label=Laptop")
        self.assertEqual(headers["User-Agent"], messages.USER_AGENT)
        self.assertEqual(headers["Accept"], "text/event-stream")
        self.assertNotIn("Authorization", headers)

    def test_frame_in_wx_called_answer_posted(self):
        self.start()
        self.server.ring("9f2c41d07a5be6e3", "read", {"conversation": GROUP, "limit": 2})
        path, headers, body = self.answer()
        self.assertEqual(path, "/messages/api/bridge/answer")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(self.calls(), [["history", GROUP, "-n", "3", "--json"]])
        self.assertEqual(body["request"], "9f2c41d07a5be6e3")
        self.assertTrue(body["ok"])
        self.assertTrue(body["result"]["truncated"])
        self.assertEqual([m["id"] for m in body["result"]["messages"]], ["1040:5", "1050:6"])

    def test_error_answer_over_the_wire(self):
        self.start()
        self.server.ring("aaaaaaaaaaaaaaaa", "read", {"conversation": "nobody@chatroom"})
        _, _, body = self.answer()
        self.assertEqual(body, {"request": "aaaaaaaaaaaaaaaa", "ok": False, "error": "chat not found: nobody@chatroom"})

    def test_other_frame_types_are_ignored_and_daemon_survives(self):
        self.start()
        self.server.ring("bbbbbbbbbbbbbbbb", "conversations", {}, typ="obsidian-feed-refresh")
        self.server.frames.put("event: notification\ndata: not json\n\n")
        self.server.frames.put("event: message\ndata: {}\n\n")
        self.server.ring("cccccccccccccccc", "conversations", {"limit": 2})
        _, _, body = self.answer()
        self.assertEqual(body["request"], "cccccccccccccccc")  # the ignored ones produced no answer first
        self.assertTrue(self.server.answers.empty())
        self.assertEqual(self.calls(), [["sessions", "-n", "2", "--json"]])

    def test_several_requests_in_flight(self):
        self.start()
        ids = ["%016x" % i for i in range(8)]
        for i in ids:
            self.server.ring(i, "conversations", {"limit": 5})
        got = sorted(self.answer()[2]["request"] for _ in ids)
        self.assertEqual(got, ids)

    def test_answer_401_refreshes_token_and_retries(self):
        self.cfg.auth_token_url = "http://127.0.0.1:1/token"
        calls = []

        class Tokens:
            def get(self_inner):
                calls.append("get")
                return "tok%d" % calls.count("get")

            def invalidate(self_inner):
                calls.append("invalidate")

        self.server = FakeServer()
        self.cfg.messages_url = self.server.base
        self.bridge = messages.Bridge(self.cfg)
        self.bridge.tokens = Tokens()
        self.addCleanup(self.server.close)
        self.server.answer_status[:] = [401, 200]
        self.bridge.post_answer(b'{"request":"r","ok":true,"result":{}}')
        self.assertEqual(calls, ["get", "invalidate", "get"])
        path, headers, _ = self.answer()
        self.assertEqual(headers["Authorization"], "Bearer tok2")

    def test_answer_404_does_not_kill_the_daemon(self):
        self.start()
        self.server.answer_status[:] = [404, 200]
        self.server.ring("dddddddddddddddd", "conversations", {})  # answer refused with 404, logged
        time.sleep(0.5)
        self.server.ring("eeeeeeeeeeeeeeee", "conversations", {})
        _, _, body = self.answer()
        self.assertEqual(body["request"], "eeeeeeeeeeeeeeee")

    def test_reconnects_after_the_stream_ends(self):
        with mock.patch.object(messages, "BACKOFF_INITIAL", 0.05):
            self.start()
            self.server.drop_streams()  # the server ends the stream; the client must reconnect
            deadline = time.time() + 5
            while len(self.server.connects) < 2 and time.time() < deadline:
                time.sleep(0.05)
            self.assertGreaterEqual(len(self.server.connects), 2)

    def test_401_on_subscribe_invalidates_token_once(self):
        cfg = self.cfg
        cfg.auth_token_url = "http://127.0.0.1:1/token"
        b = messages.Bridge(cfg)
        b.tokens = mock.Mock()
        b.tokens.get.return_value = "t"
        err = urllib.error.HTTPError("u", 401, "no", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=err):
            self.assertEqual(b._subscribe_once(), (401, False))


class FrameMappingTest(unittest.TestCase):
    def test_kind_of_chat(self):
        for ct, kind in [("group", "group"), ("private", "private"), ("official_account", "official"),
                         ("folded", "other"), ("", "other")]:
            self.assertEqual(messages.kind_of_chat(ct), kind)

    def test_message_kinds(self):
        for k in messages.KNOWN_KINDS:
            self.assertEqual(messages.message_kind(k), k)
        self.assertEqual(messages.message_kind(49), "other")
        self.assertEqual(messages.message_kind(None), "other")


def decode_wx_id(wx_id):
    import base64
    return json.loads(base64.urlsafe_b64decode(wx_id + "=" * (-len(wx_id) % 4)))


class AttachmentMappingTest(Base):
    def test_read_maps_image_and_file_rows(self):
        body, _ = messages.run_op(self.cfg, {"request": "r1", "op": "read",
                                             "params": json.dumps({"conversation": FILES})})
        m = {x["id"]: x for x in body["result"]["messages"]}
        self.assertEqual(m["3000:7"]["attachments"], [{"id": "image:3000:7", "kind": "image"}])
        self.assertEqual(m["3010:8"]["attachments"],
                         [{"id": "file:3010:8", "kind": "file", "name": "季度 报告.pdf", "size": 1234}])
        self.assertEqual(m["3010:8"]["text"], "[文件] 季度 报告.pdf (1.2 KB, pdf)")  # content untouched
        self.assertNotIn("attachments", m["3020:9"])  # older wx: no file_name, no guessing
        self.assertNotIn("attachments", m["3030:10"])  # a link is not a file

    def test_attachments_of_edge_rows(self):
        f = hrow(5, 3, "", "", "", "appmsg", appmsg_type="6", file_name="  a.txt ")
        self.assertEqual(messages.attachments_of(f), [{"id": "file:5:3", "kind": "file", "name": "a.txt"}])
        f = hrow(5, 3, "", "", "", "appmsg", appmsg_type=6, file_name="n" * 300, file_size=True)
        att = messages.attachments_of(f)[0]
        self.assertEqual(len(att["name"]), 255)
        self.assertNotIn("size", att)  # a bool is not a size
        self.assertEqual(messages.attachments_of(hrow(5, "3", "", "", "", "image")), [])  # local_id not a number
        self.assertEqual(messages.attachments_of(hrow(0, 3, "", "", "", "image")), [])
        self.assertEqual(messages.attachments_of(hrow(5, 3, "", "", "", "appmsg", appmsg_type=True,
                                                      file_name="x")), [])
        self.assertEqual(messages.attachments_of(hrow(5, 3, "hi", "", "")), [])

    def test_search_rows_carry_no_attachments(self):
        body, _ = messages.run_op(self.cfg, {"request": "r1", "op": "search", "params": json.dumps({"query": "hit"})})
        self.assertTrue(all("attachments" not in m for m in body["result"]["messages"]))
        self.assertIn("image", [m["kind"] for m in body["result"]["messages"]])

    def test_parse_attachment_id(self):
        self.assertEqual(messages.parse_attachment_id("image:1796202000:42"), ("image", 1796202000, 42))
        self.assertEqual(messages.parse_attachment_id("file:3010:0"), ("file", 3010, 0))
        for bad in ["", None, 7, "image:1:2:3", "video:1:2", "image:-1:2", "image:1:", ":1:2", " image:1:2",
                    "image:1:2\n", "Image:1:2", "image:١:2", "image:0:2", "image:9223372036854775808:1",
                    "file:1:99999999999999999999", "image:1:2;x", "file:1:2/../3"]:
            with self.assertRaises(messages.OpError) as cm:
                messages.parse_attachment_id(bad)
            self.assertEqual(str(cm.exception), "unknown attachment", bad)

    def test_wx_attachment_id_payload(self):
        wx_id = messages.wx_attachment_id("1@chatroom", "file", 3010, 8)
        self.assertNotIn("=", wx_id)
        self.assertEqual(decode_wx_id(wx_id), {"v": 1, "chat": "1@chatroom", "local_id": 8,
                                               "create_time": 3010, "kind": "file"})

    def test_wx_error_mapping(self):
        self.assertEqual(messages.wx_error_to_reader("Error: file not downloaded on this machine: x"),
                         "not downloaded on the source machine")
        self.assertEqual(messages.wx_error_to_reader("Error: 找不到本地 .dat（md5=1）"),
                         "not downloaded on the source machine")
        self.assertEqual(messages.wx_error_to_reader("Error: message_resource.db 中找不到 chat=x 的资源行"),
                         "not downloaded on the source machine")
        self.assertEqual(messages.wx_error_to_reader("Error: message not found: chat=x"), "unknown attachment")
        self.assertEqual(messages.wx_error_to_reader("Error: not a file message: chat=x"), "unknown attachment")
        self.assertEqual(messages.wx_error_to_reader("Error: ambiguous:  two\n files"), "Error: ambiguous: two files")


class PrepareAttachmentTest(Base):
    def setUp(self):
        super().setUp()
        self.work = tempfile.mkdtemp(dir=self.tmpdir.name)

    def prepare(self, **params):
        return messages.prepare_attachment(self.cfg, params, self.work)

    def test_image_preview(self):
        up = self.prepare(conversation=GROUP, attachment="image:1796202000:42", max_bytes=10 ** 6)
        args = self.calls()[0]
        self.assertEqual(args[0], "extract")
        self.assertEqual(args[2:], ["-o", os.path.join(self.work, "body"), "--overwrite", "--json"])
        self.assertEqual(decode_wx_id(args[1]), {"v": 1, "chat": GROUP, "local_id": 42,
                                                 "create_time": 1796202000, "kind": "image"})
        self.assertEqual((up.content_type, up.name, up.variant, up.size),
                         ("image/jpeg", "image-1796202000.jpg", "preview", len(IMAGE_BYTES)))
        with open(up.path, "rb") as f:
            self.assertEqual(f.read(), IMAGE_BYTES)

    def test_image_full_and_high_resolution_are_full(self):
        for dat in ["/a/Img/ab.dat", "/a/Img/ab_h.dat"]:
            os.environ["FAKE_WX_DAT"] = dat
            try:
                self.assertEqual(self.prepare(conversation=GROUP, attachment="image:5:1", max_bytes=10 ** 6).variant,
                                 "full")
            finally:
                os.environ.pop("FAKE_WX_DAT", None)

    def test_file(self):
        up = self.prepare(conversation=FILES, attachment="file:3010:8", max_bytes=10 ** 6)
        self.assertEqual(decode_wx_id(self.calls()[0][1])["kind"], "file")
        self.assertEqual((up.name, up.content_type, up.variant, up.size),
                         (FILE_NAME, "application/pdf", "full", len(FILE_BYTES)))

    def test_chat_always_comes_from_the_asked_conversation(self):
        # the wire id names no chat; whatever is asked, wx is pointed at the asked conversation only
        self.prepare(conversation=FRIEND, attachment="file:3010:8", max_bytes=10 ** 6)
        self.prepare(conversation="  %s " % GROUP, attachment="image:3000:7", max_bytes=10 ** 6)
        chats = [decode_wx_id(a[1])["chat"] for a in self.calls()]
        self.assertEqual(chats, [FRIEND, GROUP])

    def test_over_size_is_refused(self):
        with self.assertRaises(messages.OpError) as cm:
            self.prepare(conversation=FILES, attachment="file:3010:8", max_bytes=len(FILE_BYTES) - 1)
        self.assertEqual(str(cm.exception), "attachment too large")
        self.prepare(conversation=FILES, attachment="file:3010:8", max_bytes=len(FILE_BYTES))  # exact fits

    def test_bad_requests(self):
        for params, error in [({"attachment": "image:1:2", "max_bytes": 5}, "conversation is required"),
                              ({"conversation": GROUP, "attachment": "x", "max_bytes": 5}, "unknown attachment"),
                              ({"conversation": GROUP, "attachment": "image:1:2", "max_bytes": 0},
                               "max_bytes must be a positive number"),
                              ({"conversation": GROUP, "attachment": "image:1:2", "max_bytes": "9"},
                               "max_bytes must be a positive number")]:
            with self.assertRaises(messages.OpError) as cm:
                self.prepare(**params)
            self.assertEqual(str(cm.exception), error)
        self.assertEqual(self.calls(), [])  # wx never ran

    def test_wx_errors_reach_the_reader_short(self):
        for mode, error in [("missing", "not downloaded on the source machine"),
                            ("nodat", "not downloaded on the source machine"),
                            ("ambiguous", "Error: ambiguous: 2 个本地文件都叫 \"a.pdf\" 且大小相同")]:
            os.environ["FAKE_WX_MODE"] = mode
            with self.assertRaises(messages.OpError) as cm:
                self.prepare(conversation=FILES, attachment="file:3010:8", max_bytes=10 ** 6)
            self.assertEqual(str(cm.exception), error)


class ServeAttachmentTest(Base):
    """Bridge.serve_attachment with the uploads stubbed: temp directory handling."""

    def setUp(self):
        super().setUp()
        self.bridge = messages.Bridge(self.cfg)
        self.addCleanup(self.bridge.pool.shutdown, wait=False)
        self.made = []
        real = tempfile.mkdtemp

        def mkdtemp(*a, **kw):
            d = real(*a, **kw)
            self.made.append(d)
            return d

        patcher = mock.patch.object(messages.tempfile, "mkdtemp", side_effect=mkdtemp)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.uploaded = []
        self.answers = []

    def info(self, **params):
        return {"request": "f" * 16, "op": "attachment", "params": json.dumps(params)}

    def fake_post_file(self, request, up):
        with open(up.path, "rb") as f:
            self.uploaded.append((request, up, f.read()))
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(up.path)).st_mode), 0o700)

    def test_temp_removed_after_upload(self):
        with mock.patch.object(self.bridge, "post_file", side_effect=self.fake_post_file), \
                mock.patch.object(self.bridge, "post_answer", side_effect=self.answers.append):
            self.assertTrue(self.bridge.serve_attachment(self.info(conversation=FILES, attachment="file:3010:8",
                                                                   max_bytes=10 ** 6)))
        self.assertEqual(len(self.uploaded), 1)
        self.assertEqual(self.uploaded[0][2], FILE_BYTES)
        self.assertEqual(self.answers, [])
        self.assertEqual(len(self.made), 1)
        self.assertFalse(os.path.exists(self.made[0]))

    def test_temp_removed_after_wx_failure_and_error_answered(self):
        os.environ["FAKE_WX_MODE"] = "missing"
        with mock.patch.object(self.bridge, "post_file", side_effect=self.fake_post_file), \
                mock.patch.object(self.bridge, "post_answer", side_effect=self.answers.append):
            self.assertFalse(self.bridge.serve_attachment(self.info(conversation=FILES, attachment="file:3010:8",
                                                                    max_bytes=10 ** 6)))
        self.assertEqual(self.uploaded, [])
        self.assertEqual([json.loads(a) for a in self.answers],
                         [{"request": "f" * 16, "ok": False, "error": "not downloaded on the source machine"}])
        self.assertFalse(os.path.exists(self.made[0]))

    def test_temp_removed_after_over_size(self):
        with mock.patch.object(self.bridge, "post_file", side_effect=self.fake_post_file), \
                mock.patch.object(self.bridge, "post_answer", side_effect=self.answers.append):
            self.bridge.serve_attachment(self.info(conversation=GROUP, attachment="image:1:2", max_bytes=10))
        self.assertEqual(json.loads(self.answers[0])["error"], "attachment too large")
        self.assertEqual(self.uploaded, [])
        self.assertFalse(os.path.exists(self.made[0]))

    def test_temp_removed_when_the_upload_fails(self):
        err = messages.PushError("upload failed: HTTP 413 too big", 413)
        with mock.patch.object(self.bridge, "post_file", side_effect=err), \
                mock.patch.object(self.bridge, "post_answer", side_effect=self.answers.append):
            self.assertFalse(self.bridge.serve_attachment(self.info(conversation=GROUP, attachment="image:1:2",
                                                                    max_bytes=10 ** 6)))
        self.assertEqual(json.loads(self.answers[0])["error"], "attachment too large")
        self.assertFalse(os.path.exists(self.made[0]))
        # 404: the reader is gone, nothing to answer; the directory still goes
        err = messages.PushError("upload failed: HTTP 404", 404)
        with mock.patch.object(self.bridge, "post_file", side_effect=err), \
                mock.patch.object(self.bridge, "post_answer", side_effect=self.answers.append):
            with self.assertRaises(messages.PushError):
                self.bridge.serve_attachment(self.info(conversation=GROUP, attachment="image:1:2", max_bytes=10 ** 6))
        self.assertEqual(len(self.answers), 1)
        self.assertFalse(os.path.exists(self.made[1]))

    def test_unknown_attachment_answered_without_running_wx(self):
        with mock.patch.object(self.bridge, "post_answer", side_effect=self.answers.append):
            self.bridge.serve_attachment(self.info(conversation=GROUP, attachment="image:1:2:../x", max_bytes=9))
        self.assertEqual(json.loads(self.answers[0])["error"], "unknown attachment")
        self.assertEqual(self.calls(), [])
        self.assertFalse(os.path.exists(self.made[0]))


class AttachmentUploadTest(DaemonBase):
    def test_file_upload_over_the_wire(self):
        self.start()
        self.server.ring("0123456789abcdef", "attachment",
                         {"conversation": FILES, "attachment": "file:3010:8", "max_bytes": 10 ** 6})
        path, headers, body = self.answer()
        self.assertEqual(path, "/messages/api/bridge/file?request=0123456789abcdef")
        self.assertEqual(body, FILE_BYTES)
        self.assertEqual(headers["content-length"], str(len(FILE_BYTES)))
        self.assertEqual(headers["content-type"], "application/pdf")
        self.assertEqual(headers["x-messages-name"],
                         "%E5%AD%A3%E5%BA%A6%20%E6%8A%A5%E5%91%8A%20%28final%29.pdf")
        self.assertEqual(urllib.parse.unquote(headers["x-messages-name"]), FILE_NAME)
        self.assertEqual(headers["x-messages-variant"], "full")
        self.assertEqual(headers["user-agent"], messages.USER_AGENT)
        self.assertNotIn("transfer-encoding", headers)
        self.assertTrue(self.server.answers.empty())  # no JSON answer besides the upload

    def test_image_upload_and_error_answer(self):
        self.start()
        self.server.ring("1111111111111111", "attachment",
                         {"conversation": GROUP, "attachment": "image:1796202000:42", "max_bytes": 10 ** 6})
        path, headers, body = self.answer()
        self.assertEqual(path, "/messages/api/bridge/file?request=1111111111111111")
        self.assertEqual((headers["content-type"], headers["x-messages-name"], headers["x-messages-variant"]),
                         ("image/jpeg", "image-1796202000.jpg", "preview"))
        self.assertEqual(body, IMAGE_BYTES)
        self.server.ring("2222222222222222", "attachment",
                         {"conversation": GROUP, "attachment": "voice:1:2", "max_bytes": 10 ** 6})
        path, _, body = self.answer()
        self.assertEqual(path, "/messages/api/bridge/answer")
        self.assertEqual(body, {"request": "2222222222222222", "ok": False, "error": "unknown attachment"})

    def test_upload_401_refreshes_token_and_resends_the_whole_body(self):
        self.cfg.auth_token_url = "http://127.0.0.1:1/token"
        tokens = mock.Mock()
        tokens.get.side_effect = ["tok1", "tok2"]
        self.server = FakeServer()
        self.cfg.messages_url = self.server.base
        self.bridge = messages.Bridge(self.cfg)
        self.bridge.tokens = tokens
        self.addCleanup(self.server.close)
        path = os.path.join(self.tmpdir.name, "up.bin")
        with open(path, "wb") as f:
            f.write(FILE_BYTES)
        self.server.answer_status[:] = [401, 200]
        self.bridge.post_file("3333333333333333", messages.Upload(path=path, size=len(FILE_BYTES),
                                                                  content_type="text/plain", name="a b.txt",
                                                                  variant="full"))
        tokens.invalidate.assert_called_once()
        _, headers, body = self.answer()
        self.assertEqual((headers["authorization"], headers["x-messages-name"], body),
                         ("Bearer tok2", "a%20b.txt", FILE_BYTES))


class WatchMappingTest(unittest.TestCase):
    def test_incoming_group_and_private(self):
        ev = messages.map_watch_message(WATCH_CYCLES[0][0], OWN)
        self.assertEqual(ev, {"conversation": GROUP, "conversation_name": "Family", "group": True, "sender": "Bob",
                              "text": "dinner at seven?", "sent_at": "2026-12-02T09:00:00Z"})
        ev = messages.map_watch_message(WATCH_CYCLES[0][2], OWN)
        self.assertEqual(ev, {"conversation": FRIEND, "conversation_name": "Alice", "group": False, "sender": "",
                              "text": "are you free?", "sent_at": "2026-12-02T09:00:00Z"})

    def test_own_messages_are_dropped(self):
        self.assertIsNone(messages.map_watch_message(WATCH_CYCLES[0][1], OWN))  # group: own wxid
        self.assertIsNone(messages.map_watch_message(WATCH_CYCLES[1][0], OWN))  # private: sender filled
        # without a known own wxid a group message is reported
        self.assertIsNotNone(messages.map_watch_message(WATCH_CYCLES[0][1], ""))

    def test_group_sender_falls_back_to_the_wxid(self):
        ev = messages.map_watch_message(wrow(GROUP, "Family", "hi", True, "", "wxid_bob"), OWN)
        self.assertEqual(ev["sender"], "wxid_bob")

    def test_cuts_to_the_server_caps(self):
        ev = messages.map_watch_message(wrow(GROUP, "n" * 300, "x" * 5000, True, "s" * 300, "wxid_s"), OWN)
        self.assertEqual((len(ev["conversation_name"]), len(ev["sender"]), len(ev["text"])), (200, 200, 4000))

    def test_unusable_rows_are_dropped(self):
        for bad in ("", "a" * 201, "a\nb"):
            self.assertIsNone(messages.map_watch_message(wrow(bad, "X", "hi"), OWN))
        self.assertIsNone(messages.map_watch_message("not a dict", OWN))

    def test_missing_timestamp_uses_now(self):
        row = wrow(FRIEND, "Alice", "hi")
        del row["timestamp"]
        self.assertEqual(messages.map_watch_message(row, OWN, now=1796202000)["sent_at"], "2026-12-02T09:00:00Z")

    def test_event_bodies_split_by_count_and_size(self):
        events = [messages.map_watch_message(wrow(FRIEND, "Alice", "m%d" % i), OWN) for i in range(250)]
        bodies = messages.event_bodies(events)
        self.assertEqual([n for _, n in bodies], [100, 100, 50])
        self.assertEqual(json.loads(bodies[2][0].decode("utf-8"))["events"][-1]["text"], "m249")
        big = [messages.map_watch_message(wrow(FRIEND, "Alice", "验" * 4000), OWN) for _ in range(200)]
        bodies = messages.event_bodies(big)
        self.assertTrue(all(len(b) <= messages.MAX_EVENT_BODY + 64 for b, _ in bodies))
        self.assertEqual(sum(n for _, n in bodies), 200)
        self.assertEqual(messages.event_bodies([]), [])


class StreamDecoderTest(unittest.TestCase):
    def test_arrays_cut_anywhere_and_stray_text(self):
        text = "watching...\n" + json.dumps(WATCH_CYCLES[0], indent=2) + "\n" + json.dumps({"x": 1}) + \
            "\n" + json.dumps(WATCH_CYCLES[1], indent=2)
        d = messages.StreamDecoder()
        got = []
        for i in range(0, len(text), 7):
            got += d.feed(text[i:i + 7])
        self.assertEqual(got, WATCH_CYCLES)


class WatcherTest(Base):
    def setUp(self):
        super().setUp()
        self.server = FakeServer()
        self.addCleanup(self.server.close)
        self.cfg.messages_url = self.server.base
        self.cfg.watch = True
        self.cfg.interval_ms = 200
        cycles = os.path.join(self.tmpdir.name, "cycles.json")
        with open(cycles, "w", encoding="utf-8") as f:
            json.dump(WATCH_CYCLES, f, ensure_ascii=False)
        os.environ["FAKE_WX_WATCH"] = cycles

    def events(self, n, timeout=10):
        out = []
        for _ in range(n):
            out.append(self.server.answers.get(timeout=timeout))
        return out

    def test_each_cycle_posts_its_incoming_messages(self):
        with mock.patch.object(messages, "BACKOFF_INITIAL", 60), self.assertLogs("wx-messages", "INFO") as logs:
            w = messages.Watcher(self.cfg, messages.TokenSource("", ""))
            w.start()
            self.addCleanup(w.stop)
            (p1, h1, b1), (p2, _, b2) = self.events(2)
        self.assertEqual(self.calls()[0], ["watch", "--json", "--interval", "200"])
        self.assertEqual(p1, "/messages/api/bridge/event?channel=wechat&account=wxid_me")
        self.assertEqual((h1["Content-Type"], h1["User-Agent"]), ("application/json", messages.USER_AGENT))
        self.assertNotIn("Authorization", h1)
        self.assertEqual([(e["conversation"], e["sender"], e["text"]) for e in b1["events"]],
                         [(GROUP, "Bob", "dinner at seven?"), (FRIEND, "", "are you free?")])
        self.assertEqual([e["text"] for e in b2["events"]], ["code 123456"])
        self.assertEqual(b2["events"][0]["sent_at"], "2026-12-02T09:01:00Z")
        # counts only: no message text in the log
        joined = "\n".join(logs.output)
        self.assertIn("events: 2 new incoming of 3, 2 sent", joined)
        for m in ("dinner", "free", "123456", "Bob"):
            self.assertNotIn(m, joined)

    def test_a_cycle_of_own_messages_posts_nothing(self):
        w = messages.Watcher(self.cfg, messages.TokenSource("", ""))
        w.handle_batch([WATCH_CYCLES[0][1], WATCH_CYCLES[1][0]])
        self.assertTrue(self.server.answers.empty())

    def test_401_refreshes_the_token_once(self):
        tokens = mock.Mock()
        tokens.get.side_effect = ["tok1", "tok2"]
        self.server.answer_status[:] = [401, 200]
        w = messages.Watcher(self.cfg, tokens)
        w.handle_batch(WATCH_CYCLES[0])
        tokens.invalidate.assert_called_once()
        _, headers, body = self.events(1)[0]
        self.assertEqual(headers["Authorization"], "Bearer tok2")
        self.assertEqual(len(body["events"]), 2)

    def test_a_refused_post_is_logged_and_dropped(self):
        self.server.answer_status[:] = [404]
        w = messages.Watcher(self.cfg, messages.TokenSource("", ""))
        with self.assertLogs("wx-messages", "WARNING") as logs:
            w.handle_batch(WATCH_CYCLES[0])  # never raises
        joined = "\n".join(logs.output)
        self.assertIn("HTTP 404", joined)
        self.assertIn("2 event(s) dropped", joined)
        self.assertNotIn("dinner", joined)

    def test_wx_watch_exiting_is_restarted(self):
        os.environ["FAKE_WX_WATCH"] = ""
        os.environ["FAKE_WX_WATCH_EXIT"] = "3"
        with mock.patch.object(messages, "BACKOFF_INITIAL", 0.05), self.assertLogs("wx-messages", "WARNING"):
            w = messages.Watcher(self.cfg, messages.TokenSource("", ""))
            w.start()
            deadline = time.time() + 10
            while len([c for c in self.calls() if c[0] == "watch"]) < 2 and time.time() < deadline:
                time.sleep(0.05)
            w.stop()
        self.assertGreaterEqual(len([c for c in self.calls() if c[0] == "watch"]), 2)

    def test_a_crash_inside_the_watcher_is_restarted(self):
        w = messages.Watcher(self.cfg, messages.TokenSource("", ""))
        runs = []

        def boom():
            runs.append(1)
            if len(runs) >= 3:
                w.stop_event.set()
            raise RuntimeError("invented failure")

        with mock.patch.object(messages, "BACKOFF_INITIAL", 0.01), mock.patch.object(w, "_run_child", boom), \
                self.assertLogs("wx-messages", "ERROR"):
            w.run()  # returns instead of raising
        self.assertEqual(len(runs), 3)

    def test_missing_wx_binary_never_raises(self):
        self.cfg.wx_bin = os.path.join(self.tmpdir.name, "no-such-wx")
        w = messages.Watcher(self.cfg, messages.TokenSource("", ""))
        with self.assertLogs("wx-messages", "ERROR"):
            w._run_child()


class BridgeWithWatcherTest(DaemonBase):
    def test_bridge_answers_while_the_watcher_fails(self):
        os.environ["FAKE_WX_WATCH_EXIT"] = "3"
        self.cfg.watch = True
        with mock.patch.object(messages, "BACKOFF_INITIAL", 0.05), self.assertLogs("wx-messages", "INFO"):
            self.start()
            self.assertIsNotNone(self.bridge.watcher)
            self.server.ring("4444444444444444", "conversations", {"limit": 2})
            path, _, body = self.answer()
        self.assertEqual((path, body["request"], body["ok"]), ("/messages/api/bridge/answer", "4444444444444444", True))

    def test_watcher_off_runs_no_wx_watch(self):
        self.start()
        self.assertIsNone(self.bridge.watcher)
        self.server.ring("5555555555555555", "conversations", {"limit": 2})
        self.answer()
        self.assertNotIn("watch", [c[0] for c in self.calls()])


if __name__ == "__main__":
    unittest.main()
