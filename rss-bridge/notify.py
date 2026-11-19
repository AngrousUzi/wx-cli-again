"""notify.py - wx-cli notify daemon
==================================
Runs `wx watch --json --interval N` as a child process, reads the stream of
pretty-printed JSON arrays it prints (one per poll cycle with new messages),
keeps the messages of the tracked chats listed in the rules file and POSTs one
website notification per chat to `{SITE_URL}/notification/push`.

Opens connections only, never listens. Standard library only.

    python notify.py                     run the daemon
    python notify.py --dry-run           run the daemon, print the pushes instead of sending them
    python notify.py --test-push "text"  send one push titled "wx-notify", exit 1 on failure
    python notify.py --check             validate config and rules, print the rule list, exit 1 on problems
"""

from __future__ import annotations

import argparse
import codecs
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from bridge import (BACKOFF_INITIAL, BACKOFF_MAX, PushError, TokenSource,
                    load_env_file)

log = logging.getLogger("wx-notify")

USER_AGENT = "wx-notify/1.0"  # Cloudflare rejects the default urllib UA (error 1010)
DEFAULT_SITE_URL = "https://xxxxxxyz.xyz"
PUSH_TIMEOUT = 30  # seconds, per push request
HEALTHY_RUN_SECONDS = 60  # a child that ran this long resets the restart backoff
MAX_STREAM_BUFFER = 16 * 1024 * 1024  # chars; a buffer this large without a complete array is garbage
HERE = os.path.dirname(os.path.abspath(__file__))


# -- config -------------------------------------------------------------------

@dataclass
class Config:
    site_url: str = DEFAULT_SITE_URL
    service_key: str = ""
    auth_token_url: str = DEFAULT_SITE_URL + "/auth/token"
    rules_path: str = os.path.join(HERE, "notify.json")
    wx_bin: str = "wx"
    interval_ms: int = 1500
    max_content: int = 400

    @property
    def push_url(self) -> str:
        return self.site_url + "/notification/push"

    @classmethod
    def from_env(cls, environ=None) -> "Config":
        env = os.environ if environ is None else environ

        def num(name: str, default: int) -> int:
            raw = (env.get(name) or "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError:
                raise SystemExit("invalid %s=%r" % (name, raw))

        site = (env.get("SITE_URL") or DEFAULT_SITE_URL).strip().rstrip("/")
        rules = (env.get("NOTIFY_RULES") or "").strip()
        if rules and not os.path.isabs(rules):
            rules = os.path.join(HERE, rules)
        return cls(
            site_url=site,
            service_key=(env.get("NOTIFY_SERVICE_KEY") or "").strip(),
            # Only a completely unset variable falls back to the default; an
            # explicit empty value means "send no Authorization header".
            auth_token_url=env.get("AUTH_TOKEN_URL", site + "/auth/token").strip(),
            rules_path=rules or os.path.join(HERE, "notify.json"),
            wx_bin=(env.get("WX_BIN") or "wx").strip(),
            interval_ms=num("WATCH_INTERVAL_MS", 1500),
            max_content=num("NOTIFY_MAX_CONTENT", 400),
        )

    def problems(self) -> List[str]:
        out = []
        if not self.site_url:
            out.append("SITE_URL is empty")
        if self.auth_token_url and not self.service_key:
            out.append("NOTIFY_SERVICE_KEY is not set (or set AUTH_TOKEN_URL= empty for an auth-off server)")
        if self.interval_ms < 100:
            out.append("WATCH_INTERVAL_MS must be at least 100")
        if self.max_content < 2:
            out.append("NOTIFY_MAX_CONTENT must be at least 2")
        return out


# -- stream decoder -------------------------------------------------------------

class StreamDecoder:
    """Incremental decoder for a stream of concatenated JSON documents (here:
    pretty-printed arrays). feed() takes text chunks cut anywhere and returns
    the list of every array completed so far. Non-array documents and stray text
    between documents are skipped."""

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


# -- rules ------------------------------------------------------------------------

@dataclass(frozen=True)
class ChatRule:
    match: str
    content: bool = True
    mention_only: bool = False
    name: str = ""  # push title override (the annotated name); empty = wx's display name


@dataclass(frozen=True)
class Rules:
    self_user: str = ""
    self_names: Tuple[str, ...] = ()
    chats: Tuple[ChatRule, ...] = ()


def parse_rules(data) -> Rules:
    """Parsed JSON -> Rules. Raises ValueError with a readable message."""
    if not isinstance(data, dict):
        raise ValueError("rules file must be a JSON object")
    self_user = data.get("self", "")
    if not isinstance(self_user, str):
        raise ValueError('"self" must be a string')
    names = data.get("self_names", [])
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ValueError('"self_names" must be an array of strings')
    chats = data.get("chats", [])
    if not isinstance(chats, list):
        raise ValueError('"chats" must be an array')
    rules: List[ChatRule] = []
    for i, c in enumerate(chats):
        if not isinstance(c, dict):
            raise ValueError("chats[%d] must be an object" % i)
        match = c.get("match")
        if not isinstance(match, str) or not match.strip():
            raise ValueError('chats[%d]: "match" must be a non-empty string' % i)
        content = c.get("content", True)
        mention_only = c.get("mention_only", False)
        if not isinstance(content, bool) or not isinstance(mention_only, bool):
            raise ValueError('chats[%d]: "content" and "mention_only" must be booleans' % i)
        name = c.get("name", "")
        if not isinstance(name, str):
            raise ValueError('chats[%d]: "name" must be a string' % i)
        rules.append(ChatRule(match.strip(), content, mention_only, name.strip()))
    return Rules(self_user.strip(), tuple(n.strip() for n in names if n.strip()), tuple(rules))


def rules_warnings(rules: Rules) -> List[str]:
    out = []
    if not rules.chats:
        out.append("no chats are tracked")
    if any(r.mention_only for r in rules.chats) and not rules.self_names:
        out.append("a rule has mention_only but self_names is empty: it never matches")
    return out


def describe_rule(r: ChatRule) -> str:
    return "%s%s  [%s%s]" % (r.match, " (%s)" % r.name if r.name else "",
                             "title+content" if r.content else "title only",
                             ", mention_only" if r.mention_only else "")


def _s(value) -> str:
    return value if isinstance(value, str) else ""


def find_rule(rules: Rules, msg: dict) -> Optional[ChatRule]:
    """First rule whose `match` equals the chat username, else first one equal
    to the chat display name."""
    username, chat = _s(msg.get("username")), _s(msg.get("chat"))
    if username:
        for r in rules.chats:
            if r.match == username:
                return r
    if chat:
        for r in rules.chats:
            if r.match == chat:
                return r
    return None


def is_self_message(msg: dict, rules: Rules) -> bool:
    """1:1: wx leaves `sender` empty for the contact and fills it for me.
    Groups: my message carries my username in `sender_username`."""
    if msg.get("is_group"):
        return bool(rules.self_user) and _s(msg.get("sender_username")) == rules.self_user
    return bool(_s(msg.get("sender")).strip())


def is_mentioned(text: str, names: Tuple[str, ...]) -> bool:
    return any(("@" + n) in text for n in names)


def select_messages(messages: list, rules: Rules) -> List[Tuple[ChatRule, dict]]:
    """Tracked, not-mine, mention-filtered messages with their rule, in order."""
    out: List[Tuple[ChatRule, dict]] = []
    for msg in messages:
        if not isinstance(msg, dict) or not _s(msg.get("username")):
            continue
        rule = find_rule(rules, msg)
        if rule is None or is_self_message(msg, rules):
            continue
        if rule.mention_only and msg.get("is_group") and not is_mentioned(_s(msg.get("content")), rules.self_names):
            continue
        out.append((rule, msg))
    return out


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:max(limit - 1, 0)] + "…"


def _line(msg: dict) -> str:
    text = _s(msg.get("content"))
    if msg.get("is_group"):
        sender = _s(msg.get("sender")).strip() or _s(msg.get("sender_username"))
        if sender:
            return "%s: %s" % (sender, text)
    return text


def build_payloads(messages: list, rules: Rules, max_content: int = 400) -> List[dict]:
    """One cycle's messages -> one push body per chat (order of first message)."""
    groups: Dict[str, Tuple[ChatRule, List[dict]]] = {}
    for rule, msg in select_messages(messages, rules):
        groups.setdefault(msg["username"], (rule, []))[1].append(msg)
    payloads = []
    for username, (rule, msgs) in groups.items():
        if rule.content:
            content = truncate("\n".join(_line(m) for m in msgs), max_content)
        else:
            content = "%d 条新消息" % len(msgs)
        payloads.append({
            "notification_type": "wx",
            "title": rule.name or _s(msgs[0].get("chat")) or username,
            "content": content,
            "tag": "wx:" + username,
            "silent": False,
            "require_interaction": False,
            "renotify": True,
        })
    return payloads


class RulesStore:
    """Rules file with mtime-based reload. A parse error keeps the old rules."""

    def __init__(self, path: str):
        self.path = path
        self.rules = Rules()
        self._mtime: Optional[float] = None

    def load(self) -> Rules:
        """Strict load for startup and --check; raises ValueError / OSError."""
        with open(self.path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        self.rules = parse_rules(data)
        self._mtime = os.stat(self.path).st_mtime
        return self.rules

    def refresh(self) -> Rules:
        try:
            mtime = os.stat(self.path).st_mtime
        except OSError as e:
            if self._mtime is not None:
                log.error("rules file unreadable, keeping previous rules: %s", e)
                self._mtime = None
            return self.rules
        if mtime == self._mtime:
            return self.rules
        old = self.rules
        try:
            self.load()
            log.info("rules reloaded: %d chats", len(self.rules.chats))
        except (OSError, ValueError) as e:
            log.error("rules file invalid, keeping previous rules: %s", e)
            self.rules = old
            self._mtime = mtime
        return self.rules


# -- push ---------------------------------------------------------------------------

class Pusher:
    def __init__(self, cfg: Config, tokens: TokenSource):
        self.cfg = cfg
        self.tokens = tokens

    def push(self, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        for attempt in (1, 2):
            headers = {"User-Agent": USER_AGENT, "Content-Type": "application/json",
                       "Notification-Type": payload.get("notification_type", "wx")}
            token = self.tokens.get()
            if token:
                headers["Authorization"] = "Bearer " + token
            req = urllib.request.Request(self.cfg.push_url, data=body, method="POST", headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=PUSH_TIMEOUT) as resp:
                    resp.read()
                return
            except urllib.error.HTTPError as e:
                text = e.read(300).decode("utf-8", errors="replace")
                if e.code == 401 and attempt == 1:
                    log.warning("push got 401, refreshing token and retrying once")
                    self.tokens.invalidate()
                    continue
                raise PushError("push failed: HTTP %s %s" % (e.code, text), e.code)
            except PushError:
                raise
            except Exception as e:
                raise PushError("push failed: %s" % e)
        raise PushError("push failed")  # unreachable


def hint(e: PushError) -> str:
    if e.status == 403 and "1010" in str(e):
        return " (Cloudflare 1010: the User-Agent was blocked)"
    if e.status == 403:
        return " (the service key probably lacks scope notification:push)"
    return ""


# -- daemon --------------------------------------------------------------------------

class Notifier:
    def __init__(self, cfg: Config, dry_run: bool = False):
        self.cfg = cfg
        self.dry_run = dry_run
        self.store = RulesStore(cfg.rules_path)
        self.pusher = Pusher(cfg, TokenSource(cfg.auth_token_url, cfg.service_key))
        self.stop_event = threading.Event()
        self._child: Optional[subprocess.Popen] = None
        self._child_lock = threading.Lock()

    def handle_batch(self, messages: list) -> None:
        rules = self.store.refresh()
        payloads = build_payloads(messages, rules, self.cfg.max_content)
        for payload in payloads:
            if self.dry_run:
                print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
                continue
            try:
                self.pusher.push(payload)
                log.info("pushed %s (%d chars)", payload["tag"], len(payload["content"]))
            except PushError as e:
                log.error("%s%s; batch dropped", e, hint(e))
            except Exception:
                log.exception("push crashed; batch dropped")

    def stop(self) -> None:
        self.stop_event.set()
        with self._child_lock:
            child = self._child
        if child is not None and child.poll() is None:
            try:
                child.terminate()
            except OSError:
                pass

    def _run_child(self) -> None:
        cmd = [self.cfg.wx_bin, "watch", "--json", "--interval", str(self.cfg.interval_ms)]
        log.info("starting %s", " ".join(cmd))
        try:
            child = subprocess.Popen(cmd, stdout=subprocess.PIPE)  # stderr inherited
        except OSError as e:
            log.error("cannot run wx: %s (set WX_BIN or put it on PATH)", e)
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
                        log.exception("batch failed")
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
            self._run_child()
            if self.stop_event.is_set():
                break
            if time.monotonic() - started >= HEALTHY_RUN_SECONDS:
                backoff = BACKOFF_INITIAL
            log.warning("restarting wx watch in %.0fs", backoff)
            self.stop_event.wait(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX)


# -- entry point -------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Push website notifications for tracked WeChat chats (from `wx watch`).")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="run the daemon but print the pushes instead of sending them")
    mode.add_argument("--test-push", metavar="TEXT",
                      help='send one push titled "wx-notify", exit 1 on failure')
    mode.add_argument("--check", action="store_true",
                      help="validate config and rules, print the rule list, exit 1 on problems")
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return p


def run_check(cfg: Config) -> int:
    bad = list(cfg.problems())
    print("push url:   %s" % cfg.push_url)
    print("token url:  %s" % (cfg.auth_token_url or "(none, no Authorization header)"))
    print("wx:         %s watch --json --interval %d" % (cfg.wx_bin, cfg.interval_ms))
    print("rules file: %s" % cfg.rules_path)
    store = RulesStore(cfg.rules_path)
    try:
        rules = store.load()
    except OSError as e:
        bad.append("cannot read rules file: %s" % e)
    except ValueError as e:
        bad.append("rules file invalid: %s" % e)
    else:
        print("self:       %s" % (rules.self_user or "(unset: own group messages are not dropped)"))
        print("self_names: %s" % (", ".join(rules.self_names) or "(none)"))
        print("chats (%d):" % len(rules.chats))
        for r in rules.chats:
            print("  " + describe_rule(r))
        for w in rules_warnings(rules):
            print("warning: " + w)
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

    if args.test_push is not None:
        problems = cfg.problems()
        if problems:
            for msg in problems:
                log.error("config: %s", msg)
            return 2
        payload = {"notification_type": "wx", "title": "wx-notify",
                   "content": truncate(args.test_push, cfg.max_content), "tag": "wx:test",
                   "silent": False, "require_interaction": False, "renotify": True}
        try:
            Pusher(cfg, TokenSource(cfg.auth_token_url, cfg.service_key)).push(payload)
        except PushError as e:
            log.error("%s%s", e, hint(e))
            return 1
        log.info("test push sent")
        return 0

    if not args.dry_run:
        problems = cfg.problems()
        if problems:
            for msg in problems:
                log.error("config: %s", msg)
            return 2
    notifier = Notifier(cfg, dry_run=args.dry_run)
    try:
        rules = notifier.store.load()
    except (OSError, ValueError) as e:
        log.error("rules: %s: %s", cfg.rules_path, e)
        return 2
    for w in rules_warnings(rules):
        log.warning("rules: %s", w)

    def _shutdown(signum, frame):
        notifier.stop()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)
    log.info("notifier started, %d chats, %s", len(rules.chats), cfg.push_url)
    notifier.run()
    log.info("notifier stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
