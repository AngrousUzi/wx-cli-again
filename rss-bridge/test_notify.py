"""Unit tests for notify.py. No network, no wx binary."""

import json
import os
import tempfile
import unittest

import notify


def dm(content, chat="张三", username="wxid_zs", sender="", **kw):
    m = {"chat": chat, "username": username, "is_group": False, "chat_type": "private",
         "timestamp": 1, "time": "00:00", "sender": sender, "content": content, "type": "text"}
    m.update(kw)
    return m


def gm(content, sender="Bob", sender_username="wxid_bob", chat="家庭群", username="1@chatroom", **kw):
    m = {"chat": chat, "username": username, "is_group": True, "chat_type": "group",
         "timestamp": 1, "time": "00:00", "sender": sender, "content": content, "type": "text",
         "sender_username": sender_username}
    m.update(kw)
    return m


def rules(chats, self_user="wxid_me", names=("Andy",)):
    return notify.parse_rules({"self": self_user, "self_names": list(names), "chats": chats})


class StreamDecoderTest(unittest.TestCase):
    def test_two_pretty_arrays_in_one_chunk(self):
        a = json.dumps([{"a": 1}], indent=2, ensure_ascii=False)
        b = json.dumps([{"b": "中"}, {"c": 2}], indent=2, ensure_ascii=False)
        out = notify.StreamDecoder().feed(a + "\n" + b + "\n")
        self.assertEqual(out, [[{"a": 1}], [{"b": "中"}, {"c": 2}]])

    def test_split_at_every_boundary(self):
        text = (json.dumps([{"x": "a]b"}], indent=2) + "\n"
                + json.dumps([{"y": 2}], indent=2) + "\n")
        for cut in range(1, len(text)):
            d = notify.StreamDecoder()
            got = d.feed(text[:cut]) + d.feed(text[cut:])
            self.assertEqual(got, [[{"x": "a]b"}], [{"y": 2}]], "cut=%d" % cut)

    def test_char_by_char(self):
        text = json.dumps([{"k": 1}], indent=2) + "\n" + json.dumps([], indent=2)
        d = notify.StreamDecoder()
        got = []
        for ch in text:
            got += d.feed(ch)
        self.assertEqual(got, [[{"k": 1}], []])

    def test_stray_text_skipped(self):
        d = notify.StreamDecoder()
        got = d.feed("garbage line\n[1]\n")
        self.assertEqual(got, [[1]])


class RuleMatchTest(unittest.TestCase):
    def test_username_beats_display_name(self):
        r = rules([{"match": "张三", "content": False}, {"match": "wxid_zs"}])
        rule = notify.find_rule(r, dm("hi"))
        self.assertEqual(rule.match, "wxid_zs")
        self.assertTrue(rule.content)

    def test_display_name_fallback(self):
        r = rules([{"match": "张三"}])
        self.assertEqual(notify.find_rule(r, dm("hi")).match, "张三")

    def test_untracked(self):
        r = rules([{"match": "李四"}])
        self.assertIsNone(notify.find_rule(r, dm("hi")))
        self.assertEqual(notify.build_payloads([dm("hi")], r), [])

    def test_mention_only_with_self_names(self):
        r = rules([{"match": "家庭群", "mention_only": True}])
        out = notify.build_payloads([gm("hello"), gm("hey @Andy dinner?")], r)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["content"], "Bob: hey @Andy dinner?")

    def test_mention_only_without_self_names(self):
        r = rules([{"match": "家庭群", "mention_only": True}], names=())
        self.assertEqual(notify.build_payloads([gm("hey @Andy")], r), [])
        self.assertTrue(notify.rules_warnings(r))

    def test_content_false(self):
        r = rules([{"match": "wxid_zs", "content": False}])
        out = notify.build_payloads([dm("a"), dm("b"), dm("c")], r)
        self.assertEqual(out[0]["content"], "3 条新消息")
        self.assertEqual(out[0]["title"], "张三")

    def test_invalid_rules(self):
        for bad in ([], {"chats": [{}]}, {"chats": [{"match": "a", "content": "no"}]},
                    {"self_names": "x"}):
            with self.assertRaises(ValueError):
                notify.parse_rules(bad)


class SelfDropTest(unittest.TestCase):
    def test_dm_drops_own_messages(self):
        r = rules([{"match": "wxid_zs"}])
        out = notify.build_payloads([dm("theirs"), dm("mine", sender="Andy")], r)
        self.assertEqual(out[0]["content"], "theirs")

    def test_dm_only_own_messages_yields_nothing(self):
        r = rules([{"match": "wxid_zs"}])
        self.assertEqual(notify.build_payloads([dm("mine", sender="Andy")], r), [])

    def test_group_drops_self_username(self):
        r = rules([{"match": "家庭群"}])
        out = notify.build_payloads([gm("mine", sender="Andy", sender_username="wxid_me"),
                                     gm("hi")], r)
        self.assertEqual(out[0]["content"], "Bob: hi")

    def test_group_without_self_keeps_everything(self):
        r = rules([{"match": "家庭群"}], self_user="")
        out = notify.build_payloads([gm("one", sender_username="wxid_me", sender="Andy")], r)
        self.assertEqual(out[0]["content"], "Andy: one")


class BatchTest(unittest.TestCase):
    def test_one_push_per_chat_in_order(self):
        r = rules([{"match": "wxid_zs"}, {"match": "家庭群"}])
        out = notify.build_payloads([gm("g1"), dm("d1"), gm("g2", sender="Eve"), dm("d2")], r)
        self.assertEqual([p["tag"] for p in out], ["wx:1@chatroom", "wx:wxid_zs"])
        self.assertEqual(out[0]["content"], "Bob: g1\nEve: g2")
        self.assertEqual(out[1]["content"], "d1\nd2")
        self.assertEqual(out[0]["title"], "家庭群")

    def test_payload_shape(self):
        r = rules([{"match": "wxid_zs"}])
        p = notify.build_payloads([dm("x")], r)[0]
        self.assertEqual(p, {"notification_type": "wx", "title": "张三", "content": "x",
                             "tag": "wx:wxid_zs", "silent": False,
                             "require_interaction": False, "renotify": True})

    def test_truncation(self):
        r = rules([{"match": "wxid_zs"}])
        p = notify.build_payloads([dm("a" * 50), dm("b" * 50)], r, max_content=20)[0]
        self.assertEqual(len(p["content"]), 20)
        self.assertTrue(p["content"].endswith("…"))
        short = notify.build_payloads([dm("abc")], r, max_content=20)[0]
        self.assertEqual(short["content"], "abc")

    def test_bad_entries_ignored(self):
        r = rules([{"match": "wxid_zs"}])
        out = notify.build_payloads(["junk", {"chat": "x"}, dm("ok")], r)
        self.assertEqual(len(out), 1)


class ConfigAndStoreTest(unittest.TestCase):
    def test_config_defaults(self):
        c = notify.Config.from_env({})
        self.assertEqual(c.push_url, "https://xxxxxxyz.xyz/notification/push")
        self.assertEqual(c.auth_token_url, "https://xxxxxxyz.xyz/auth/token")
        self.assertEqual(c.interval_ms, 1500)
        self.assertEqual(c.max_content, 400)
        self.assertTrue(c.problems())  # no service key

    def test_config_empty_token_url_means_no_auth(self):
        c = notify.Config.from_env({"AUTH_TOKEN_URL": "", "SITE_URL": "http://x/"})
        self.assertEqual(c.push_url, "http://x/notification/push")
        self.assertEqual(c.problems(), [])

    def test_store_reload_and_keep_on_error(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "n.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"chats": [{"match": "a"}]}, f)
            s = notify.RulesStore(path)
            self.assertEqual(len(s.load().chats), 1)
            with open(path, "w", encoding="utf-8") as f:
                f.write("{ not json")
            os.utime(path, (1, 1))
            self.assertEqual(len(s.refresh().chats), 1)  # kept
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"chats": [{"match": "a"}, {"match": "b"}]}, f)
            os.utime(path, (2, 2))
            self.assertEqual(len(s.refresh().chats), 2)


if __name__ == "__main__":
    unittest.main()


def test_rule_name_overrides_title():
    rules = notify.parse_rules({"chats": [{"match": "wxid_x", "name": "李四"}]})
    msgs = [{"username": "wxid_x", "chat": "wxid_x", "content": "hi", "sender": "", "is_group": False}]
    assert notify.build_payloads(msgs, rules)[0]["title"] == "李四"
