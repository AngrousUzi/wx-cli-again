"""Tests for messages.py. A fake `wx` (a tiny script printing invented fixtures)
and an in-process fake server (SSE endpoint + answer endpoint). No real network
beyond 127.0.0.1, no real chats."""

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


def history_doc(username, chat, chat_type, rows):
    return {"chat": chat, "chat_type": chat_type, "count": len(rows), "is_group": chat_type == "group",
            "messages": rows, "meta": {}, "username": username}


def fake_history(argv):
    """Emulates the measured cursor semantics: exclusive, newest -n of the window."""
    chat = argv[1]
    n = int(argv[argv.index("-n") + 1])
    rows = {GROUP: ("Family", "group", GROUP_ROWS), FRIEND: ("Alice", "private", FRIEND_ROWS)}.get(chat)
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
                if status == 200:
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
        self.cfg = messages.Config(wx_bin=self.wx, account=OWN, own=OWN, auth_token_url="",
                                   messages_url="http://127.0.0.1:1/messages")

    def tearDown(self):
        os.environ.pop("FAKE_WX_MODE", None)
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


class DaemonTest(Base):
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


if __name__ == "__main__":
    unittest.main()
