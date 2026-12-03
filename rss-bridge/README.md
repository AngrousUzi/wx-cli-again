# rss-bridge

A small Python daemon (standard library only, Python 3.9+) that feeds WeChat
official-account articles from `wx biz-articles` into the Obsidian reader's RSS
view. It only opens connections; it never listens.

## Flow

```
reader "Refresh"
   -> Obsidian service rings the bridge on the SSE stream
        GET /api/feeds/events?source=wechat   (held open by the bridge)
        frame data: since, channels (JSON array string), roster ("1", optional),
                   cycle (opaque id, echoed back)
   -> bridge cycle:
        1. window [since, now] in 30-day slices, newest first:
           wx biz-articles --json -n 200000 --since "<local time>" [--until "<local time>"]
           (a window of 30 days or less is exactly one call, without --until)
        2. per slice: merge its accounts into the roster (distinct account_username,
           name + latest_at of the newest article), keep only the subscribed
           channels' articles, drop the raw slice; one slice is in memory at a time
        3. items are capped at 20000 per cycle (the server answers 413 beyond that and
           drops the cycle): the newest are kept, a warning says how many days are
           covered, and the remaining slices are still read for the roster
        4. roster set: continue below `since` down to ROSTER_LOOKBACK_DAYS in the same
           30-day slices, keeping only distinct accounts
        5. POST /api/feeds/push: seq 0, 1, 2, ... (<= 500 items, <= 1000 channels each),
           the last one final=true, even with no items
   <- service hands the final result to the waiting reader request
```

Every push body is `{source, since, seq, final, cycle?, truncated?, channels:
[{channel_id, channel, latest_at}], items}`; `latest_at` is RFC3339 UTC. `cycle`
is the frame's `cycle` id, echoed in every push of the cycle that answers it
(absent when the frame had none, and with `--once`). `truncated: true` appears on
the final push only, when the 20000-item cap dropped older items. A frame without a usable
`since` uses `FEED_LOOKBACK_DAYS`; a frame without usable `channels` means none
(roster only, zero items).

Rings that arrive while a cycle is running collapse into one more cycle that
uses the newest frame's parameters; a pending `roster` request survives a later
frame that lacks it; the cycle answers the newest frame's `cycle` id. If `wx` fails, nothing is pushed and the server reports a
snapshot. If a push gets HTTP 409 `out_of_sequence`, the cycle is aborted and
logged (the chunk is not retried); the next frame starts a new cycle at seq 0.

## Setup

1. Mint a service key with scope `obsidian:feed` at `https://xxxxxxyz.xyz/auth/account.html`.
2. Configure:

   ```
   cd ~/wx-cli/rss-bridge
   cp .env.example .env
   $EDITOR .env        # set OBSIDIAN_URL and OBSIDIAN_SERVICE_KEY
   ```

3. Make sure `wx` has been initialized for this user (`wx init`, keys extracted).
4. Deploy (expects the repo at `~/wx-cli`; needs rustup):

   ```
   ~/wx-cli/rss-bridge/deploy.sh
   loginctl enable-linger "$USER"     # keep it running without a login session
   journalctl --user -u wx-rss-bridge -f
   ```

## Deploying updates

Nothing on the host is a copy: the runtime files are symlinks into the checkout,
so the checkout is the only thing to update.

```
git pull (in ~/wx-cli)
   -> .git/hooks/post-merge -> rss-bridge/deploy.sh
        cargo on PATH  ~/.bashrc (above the interactive guard) and ~/.profile source ~/.cargo/env
        wx binary      cargo build --release --locked -> ~/.cargo/bin/wx (replaced only if it changed);
                       ~/.local/bin/wx and /usr/local/bin/wx must be symlinks to it
        symlinks       ~/.config/systemd/user/wx-rss-bridge.service  -> rss-bridge/wx-rss-bridge.service
                       ~/.config/autostart/wechat.desktop             -> rss-bridge/autostart/wechat.desktop
                       ~/.config/autostart/wx-login-tap.desktop       -> rss-bridge/autostart/wx-login-tap.desktop
                       ~/.local/bin/wx-login-tap.py                   -> rss-bridge/autostart/wx-login-tap.py
        wx daemon      stopped if it runs a replaced binary; `wx biz-articles -n 1` restarts it and proves it works
        bridge         daemon-reload; restarted if bridge.py, the unit or .env changed after it started
        wx-notify, wx-messages   the same, for their own scripts and units (symlinks ~/.config/systemd/user/wx-*.service);
                                 WX_NOTIFY=off in .env: wx-notify is stopped and disabled instead (its link stays),
                                 notes when wx-notify and the wx-messages watcher both run
```

```
rss-bridge/deploy.sh --check     # report drift only, exit 1 if anything is stale
rss-bridge/deploy.sh --pull      # git pull --ff-only, then deploy
rss-bridge/deploy.sh --restart   # also restart the daemon and the bridge if current
WX_NO_DEPLOY=1 git pull          # pull without deploying
```

A copy it replaces is moved to `~/.local/state/wx-cli/replaced/` when its content
differed from the checkout. The unit pins `PATH` to `~/.cargo/bin` first, so the
bridge runs the deployed `wx` whatever PATH the desktop session imported. The
`wx` CLI also restarts the daemon by itself when the daemon's binary has been
replaced on disk since it started (`wx daemon status` shows it).

## One-shot modes

```
python bridge.py --once [--since-days N] [--channels id1,id2] [--roster]     # one cycle, exit 1 on failure
python bridge.py --dry-run [--since-days N] [--channels id1,id2] [--roster]  # no push; print push counts, roster size, samples
```

`--since-days` defaults to `FEED_LOOKBACK_DAYS`. `--channels` is the subscribed
set (default none, so the cycle only reports the roster). `--roster` adds the
`ROSTER_LOOKBACK_DAYS` back scan. Tests: `python -m unittest -v`.

## Configuration

See `.env.example`. `AUTH_TOKEN_URL` unset uses the default token endpoint;
set empty (`AUTH_TOKEN_URL=`) to send no `Authorization` header (local
auth-off service).

## Troubleshooting

- **401**: the service key is wrong, revoked or expired. The bridge invalidates
  the token and retries once, then backs off. Mint a new key.
- **403 (scope)**: the key lacks `obsidian:feed`. Mint a key with that scope.
- **403 with body `error code: 1010`**: Cloudflare blocked the User-Agent. The
  bridge sends `wx-rss-bridge/1.0`; check for a proxy rewriting it.
- **`wx binary not found`**: run `deploy.sh` (it builds `~/.cargo/bin/wx`, which
  the unit puts first on PATH), or set `WX_BIN` to a full path in `.env`.
- **`wx exited with code ...`**: the log shows the first 500 characters of
  stderr. The usual cause is the wx daemon not being initialized (keys not
  extracted). Run `wx init` as the same user and retry `wx biz-articles --json -n 1`.
- **`wx timed out`**: raise `WX_TIMEOUT_SECONDS`, or lower `WX_LIMIT` / `ROSTER_LOOKBACK_DAYS`.
- **`equal to WX_LIMIT ... truncated`**: the result hit the limit, so older
  articles in the window were cut off. Raise `WX_LIMIT` or ask for a shorter window.
- **`cycle aborted ... out_of_sequence`**: the server restarted or another bridge
  pushed in between. Harmless; the next refresh starts over.
- **Nothing happens on refresh**: check the log for `subscribed to feed events`.
  Only one connection per source is kept; a second bridge replaces the first.

## Keeping WeChat itself alive across reboots (Linux host)

The bridge survives a reboot (systemd user unit + linger), but new articles only
arrive while the WeChat client is running and logged in. On the Ubuntu 24.04 /
GNOME host the deb has no autostart setting, and after launch it still waits on
the 进入微信 button even with auto-login approved on the phone. `autostart/`
holds the pieces that close that gap; `deploy.sh` symlinks them into place:

- `wechat.desktop` → `~/.config/autostart/`: launches WeChat with the session
  (GDM auto-login is already on for the user).
- `wx-login-tap.desktop` → `~/.config/autostart/`: 10 s later runs
  `~/.local/bin/wx-login-tap.py --max-wait 240`.
- `wx-login-tap.py` → `~/.local/bin/`: watches until WeChat is logged in, clicks
  进入微信 when it shows, and uploads the QR code to the website's transfer
  service when a QR login is needed. Needs `python3-pil`, `python3-evdev`,
  `python3-gi` (for the quiet screenshots; optional) and `gnome-screenshot`
  (fallback).

```
every 3 s (10 s once waiting on a human)
  focused-window shot ──── >= 600 px wide ──> logged in, exit 0
        │ < 600 px (login window) / no shot
        v
  full-screen shot ─── (150,320) green ──> steer virtual mouse onto (205,327), click
        │ not green
        v
  45 s after start / last click ──> upload login window (or top-left 520x640 crop)
                                    to {SITE_URL}/transfer, keep watching up to 30 min
```

**Screenshots.** Both shots go through GNOME Shell's own D-Bus service
(`org.gnome.Shell.Screenshot`: `Screenshot` for the full screen, `ScreenshotWindow`
for the focused window) with flash off, so there is no shutter sound and no screen
flash. gnome-shell only answers callers that own an allow-listed bus name, so the
script owns `org.gnome.Screenshot` on the session bus first. If `python3-gi` is
missing or that fails, it falls back to `gnome-screenshot -f` (shutter + flash)
for the rest of the run, and the focused-window check is unavailable.

**Logged-in detection.** The focused-window shot comes back at the window's own
size: the main window is far wider than 600 px (1854x524 on this host), the login
window (QR code or 进入微信) about 410 px. So the script exits as soon as WeChat is
logged in, whether by its click or by a QR scan on the phone. This assumes WeChat
holds keyboard focus, which holds on this unattended host where WeChat is the only
autostarted app; a wide focused window does not count while the button is showing.
Window introspection (`org.gnome.Shell.Introspect.GetWindows`) is not an option:
GNOME 46 answers it with AccessDenied and has no `introspect` gsettings key.
Without the focused-window shot the old rule applies: done once the button is gone
after a click.

**QR upload.** When WeChat is not logged in and shows no button 45 s after start
(or after the last click), or the button stays green after 3 clicks, the script
POSTs a PNG to `{SITE_URL}/transfer/api/items` (multipart `file`,
`ttl_seconds` and `notify=always`, so the notification comes through during a
focus block too): the login-sized focused-window shot, else the top-left `--crop` of
the full screen. The transfer service nudges your other devices, so open
`/transfer/` on the phone and scan the QR from there. It re-uploads when the
picture changes (the QR refreshed) or every 5 minutes, never more often than every
20 s, and keeps watching until 30 min after start (only with the focused-window
check; without it a scan cannot be noticed, so `--max-wait` stays the limit), then
exits 1 after one last upload. Config in `rss-bridge/.env` (real environment variables win):

| key | meaning |
|---|---|
| `TRANSFER_SERVICE_KEY` | `xyzk_…` service key with scope `transfer:add`, minted at `/auth/account.html`. Unset or empty: no uploads, everything else still runs |
| `TRANSFER_TTL_SECONDS` | lifetime of an uploaded screenshot. Default 1800 |
| `SITE_URL` | website origin. Default `https://xxxxxxyz.xyz` (shared with wx-notify) |

Flags (defaults in brackets): `--max-wait` [180; the autostart entry passes 240]
seconds before giving up while nothing looks wrong, `--qr-wait` [1800] seconds after
start to keep watching once a QR or problem shows, `--grace` [45], `--interval`
[3], `--reupload` [300; 0 = only on change], `--crop W H` [520 640; 0 0 = full
screen], `--probe X Y` [150 320], `--target X Y` [205 327].

On-host checks, from a shell in the desktop session or over ssh (the session bus
at `/run/user/$UID/bus` is found by default):

```
~/.local/bin/wx-login-tap.py --status       # quiet backend (name owned? Screenshot / ScreenshotWindow ok + size),
                                            # logged-in verdict, probe pixel colour, uploader configured; no click, no upload
~/.local/bin/wx-login-tap.py --upload-now   # upload one shot labelled "test", print the HTTP answer; exit 0 on success
```

Why a mouse and a closed loop: mutter on this session drops uinput touchscreens
and keyboards (libinput sees them, the shell never reacts) and only relative
mice get through, with pointer acceleration applied. The virtual mouse runs as
root through passwordless `sudo -n`; the cursor is found by diffing shots with
and without the pointer. Verified 2026-10-11: quit + relaunch logs in with one
click. The probe/target assume the 1920x1080 panel and the login window in the
top-left corner; pass `--probe X Y --target X Y` otherwise. It does nothing while
the screen is locked.


## wx-notify

`notify.py` pushes a website notification whenever a tracked contact or group sends a message.

It is being replaced by the wx-messages watcher (below), where the website's messages page keeps the rules instead of `notify.json`. Both are on until you switch over by hand ("Switching over from wx-notify"); `notify.py`, `notify.json` and `wx-notify.service` stay as they are.

```
wx watch --json --interval 1500     (child process, prints one JSON array per poll cycle with new messages)
        |
        v
notify.py   drop own messages -> match rules -> one push per chat
        |
        v
POST {SITE_URL}/notification/push   (Authorization: Bearer <token from the service key>)
```

`wx watch` keeps its own baseline in `~/.wx-cli/watch_state.json`, so a restart does not replay old messages. It reads the file once when it starts and writes it after every cycle; a second `wx watch` (the wx-messages watcher) writes the same file, so a watcher that restarts takes the other's last baseline and does not see the messages the other already reported in between. If the child exits, `notify.py` restarts it with exponential backoff. A failed push is logged and its batch dropped (no retry queue).

### Rules file

`notify.json` beside the script (copy `notify.example.json`; it is git-ignored). Path override: `NOTIFY_RULES`. The file is re-read when its mtime changes, so edits need no restart; a parse error is logged and the previous rules stay.

```json
{
  "self": "wxid_me",
  "self_names": ["Andy", "安迪"],
  "chats": [
    {"match": "张三"},
    {"match": "wxid_abc", "content": false},
    {"match": "家庭群", "mention_only": true}
  ]
}
```

- `self` (optional): your own wx username. Group messages whose `sender_username` equals it are dropped. Without it nothing is dropped in groups.
- `self_names` (optional): display names used for @-mention detection (`@Andy` anywhere in the message text).
- `chats[].match`: compared exactly against the chat `username` (`wxid_...`, `...@chatroom`) first, then the display name (`chat`).
- `chats[].content` (default `true`): `false` sends the title and `N 条新消息` (the count), not the texts.
- `chats[].mention_only` (default `false`): for groups, notify only when the message contains `@<one of self_names>`. Without `self_names` such a rule never fires (`--check` warns).
- In 1:1 chats, messages you sent yourself are dropped (wx fills `sender` only for them).

One push per chat per poll cycle: `title` is the chat name, `content` is the message texts joined by newlines (groups: `sender: text`), truncated to `NOTIFY_MAX_CONTENT` characters with `…`, `tag` is `wx:<username>`.

### Configuration

Read from `.env` (real environment wins). Also uses `WX_BIN` and `AUTH_TOKEN_URL` as described above.

| Key | Default | Meaning |
| --- | --- | --- |
| `SITE_URL` | `https://xxxxxxyz.xyz` | origin; push url is `{SITE_URL}/notification/push` |
| `NOTIFY_SERVICE_KEY` | required | `xyzk_...` key with scope `notification:push` |
| `AUTH_TOKEN_URL` | `{SITE_URL}/auth/token` | token exchange; set empty for no auth |
| `NOTIFY_RULES` | `notify.json` | rules file path |
| `WX_BIN` | `wx` | wx binary |
| `WATCH_INTERVAL_MS` | `1500` | `wx watch --interval` |
| `NOTIFY_MAX_CONTENT` | `400` | max characters of content |

### Setup

1. Mint a service key with scope `notification:push` at `/auth/account.html`, put it in `.env` as `NOTIFY_SERVICE_KEY`.
2. `cp notify.example.json notify.json` and edit the chats.
3. `python notify.py --check`, then `python notify.py --test-push "hello"`.
4. `rss-bridge/deploy.sh` links and enables the systemd user unit `wx-notify.service` (restarted when `notify.py`, `bridge.py`, `.env`, `notify.json` or the unit change).

### Modes

```
python notify.py                     daemon
python notify.py --dry-run           daemon, prints the pushes instead of sending them
python notify.py --test-push "text"  one push titled "wx-notify"; exit 1 on failure
python notify.py --check             validate config and rules, print the rule list; exit 1 on problems
```

### Privacy

The website stores each notification's title and content in its `notification_logs` table, so the text of messages from tracked chats ends up on the server. Use `"content": false` for chats whose text should stay local.


## wx-messages

`messages.py` is the WeChat adapter of the website's `messages` app: it lets a caller (the panel, or an AI agent holding a service key) read your chats on need. The server stores no message content. It rings this bridge, the bridge runs `wx`, and the answer goes back in one POST and is dropped by the server. It also reports new incoming messages so the server can notify you ("New-message watcher").

```
reader (panel / agent with a key)  ->  POST {MESSAGES_URL}/api/read | conversations | search
   -> messages service rings the bridge on the SSE stream it holds open
        GET {MESSAGES_URL}/api/bridge/events?channel=wechat&account=<wxid>&label=<optional>
        frame data: type "messages-request", request (16 hex), op, params (JSON object as a string)
   -> messages.py runs the op in a worker thread (4 at a time, 16 may wait):
        conversations   wx sessions -n N --json                       (with a query: all sessions filtered by name, plus wx contacts -q)
        read            wx history <id> -n LIMIT+1 --json [--before T] [--after T]
        search          wx search <query> --in <id>... -n N [--since DAY] [--until DAY] --json
        attachment      wx extract <wx id> -o <private temp dir>/body --overwrite --json
   <- POST {MESSAGES_URL}/api/bridge/answer   {"request", "ok": true, "result": ...} or {"request", "ok": false, "error": "..."}
   <- attachment only: POST {MESSAGES_URL}/api/bridge/file?request=<request>   the raw bytes (errors still go to /answer)
```

It only opens connections; it never listens. A newer connection for the same account replaces the older one on the server. A `wx` call that fails (exit code not 0, or output that is not JSON) or takes longer than 30 s answers `ok: false` with one line (at most 500 characters) from `wx`'s stderr; the daemon keeps running. Frames of any other `data.type` are ignored.

### What the ops map to

- `conversations` (no query): the recent sessions as `{id: username, name, kind, last_at, unread, preview}`. `kind` from `chat_type`: `group`, `private`, `official_account` becomes `official`, anything else (`folded`) `other`. `preview` is the session summary cut to 200 characters.
- `conversations` with `query`: `wx contacts` lists neither groups nor official accounts (measured), so the whole session list is filtered by name (case-insensitive substring), then `wx contacts -q` adds the people who have no session; a contacts-only row has no `last_at`/`unread`, and its `kind` comes from the id (`@chatroom` is `group`, `gh_` is `official`, else `private`).
- `read`: `wx history <id>`. The id must be exact (`wx history` matches names fuzzily; a different chat in the answer is reported as `unknown conversation`). `since` (inclusive) and `until` (exclusive) are RFC 3339; `wx`'s cursors take unix seconds and are exclusive: `--before T` returns only newer rows, `--after T` only older ones, and both combine. So `since` is passed as `--before since-1` and `until` as `--after until`. The bridge asks for `limit + 1` rows, answers the newest `limit` ascending, and sets `truncated` when the extra row came back. Message `id` is `<timestamp>:<local_id>`; `kind` is `type_id` when it is one of `text image voice video sticker location link file card appmsg call system revoke`, else `other`; `text` is cut to 64,000 characters; `url` is passed when wx has one.
- Direction (`out` = sent by you): in groups the row's `sender_username` equals your own wxid; in private chats wx has no `sender_username` and fills `sender` only for your own messages. `from` of an own message is `{id: <own wxid>, name}`; of a private message you received it is the chat itself. System rows have an empty sender.
- Attachments: a `read` message may carry `attachments: [{id, kind, name?, size?}]`. An image message (`type_id` `image`) carries `{"id": "image:<timestamp>:<local_id>", "kind": "image"}`. A file message (`type_id` `appmsg` with `appmsg_type` 6) carries `{"id": "file:<timestamp>:<local_id>", "kind": "file", "name": <file_name>, "size": <file_size>}`, built from the `file_*` fields wx prints for file messages, never from the text; with a `wx` older than those fields the message carries no attachment. Other kinds (voice, video, links) carry none, and `search` messages never do (search rows have no `local_id`).
- `attachment` (params `conversation`, `attachment`, `max_bytes`): the id must be exactly `image|file:<digits>:<digits>`, anything else answers `unknown attachment`. The bridge builds wx's attachment id itself with the chat set to the asked `conversation`, so an id can never reach into another conversation; the server's grants rule depends on this. `wx extract` writes into a private temp directory (mode 0700) that is removed afterwards, also on errors. Over `max_bytes` answers `attachment too large`. Otherwise the bytes are streamed (not read into memory) to `/api/bridge/file?request=<request>` with `Content-Length`, `Content-Type` (image: from the decoded format, `jpg` is `image/jpeg`; file: guessed from the name, else `application/octet-stream`), `X-Messages-Name` (percent-encoded UTF-8; an image is named `image-<timestamp>.<format>`) and `X-Messages-Variant`. Errors: `unknown attachment`, `not downloaded on the source machine`, `attachment too large`, or one line of wx's error. The upload has its own 300 s timeout and `wx extract` 120 s.
- Photos: a photo is the full picture only when WeChat on this machine has downloaded it, otherwise the preview WeChat keeps (`X-Messages-Variant: preview`, from a `_t.dat` thumbnail; `full` for `.dat` and `_h.dat`). WeChat downloads the full picture only when someone opens it, so most photos are previews.
- Files: received files sit in clear under `msg/file/<YYYY-MM>/`, and a second file with the same name is stored as `name(1).ext`, `name(2).ext`, ... `wx extract` therefore looks in the message's month and its two neighbours, among the exact name and its `(N)` copies, and accepts only the copy whose md5 equals the one in the message (without an md5 in the message: the only copy whose size equals the message's size, or several byte-identical ones). A file nobody downloaded on this machine answers `not downloaded on the source machine`.
- `search`: `wx search`. It accepts local calendar days only (`YYYY-MM-DD`, inclusive; RFC 3339 and unix seconds are rejected), so `since`/`until` are converted to the laptop's local day and the exact seconds are applied to the rows afterwards. Rows come newest first from wx and are answered ascending. Search rows have neither `sender_username` nor `local_id`: `id` is `<timestamp>:<10 hex of a hash of the row>`, `from` is `{id: "", name: <sender>}`, and `direction` is always `in` (unknown, not a claim).

### New-message watcher

Besides answering reads, `messages.py` reports new incoming messages to the server, which decides which become notifications (the rules live on the website's messages page: chats that notify, each important or normal, show the text, only when mentioned; keywords that always notify, such as a verification code; your names in groups). The bridge applies no rules.

```
wx watch --json --interval 1500     (child process of messages.py, thread "watch"; one JSON array per poll cycle with new messages)
        |
        v
messages.py   drop the account's own messages -> one event per message
        |
        v
POST {MESSAGES_URL}/api/bridge/event?channel=wechat&account=<wxid>   (same token as the other calls)
   {"events": [{"conversation", "conversation_name", "group", "sender", "text", "sent_at"}]}
        |
        v
messages service: keyword hit / listed chat -> one push per chat -> notification service
```

- Own messages are dropped as `notify.py` drops them: in a group, `sender_username` equals the own wxid (from `db_dir`); in a private chat, `sender` is filled (wx leaves it empty for the contact).
- An event: `conversation` the chat's id, `conversation_name` the chat's name, `group`, `sender` (groups: the sender's name, else wxid; private chats: empty), `text` (wx's `content`, cut to 4,000 characters), `sent_at` (RFC 3339 from the timestamp; now when there is none). Names are cut to 200 characters; a row without a usable chat id is skipped.
- One cycle's events go in one request (more than 100, or about 1.5 MiB, split into several). A 401 refreshes the token and retries once; any other failure is logged with its status and the cycle's events are dropped (no retry queue). The server answers 200 whatever it does with them, and 404 while it has no row for the account (the events stream creates it).
- If `wx watch` exits it is restarted with exponential backoff (reset after 60 s of running). A failure anywhere in the watcher is logged and restarted; it never stops the bridge from answering reads.
- `MESSAGES_WATCH=0` turns the watcher off. Logs carry counts only (`events: 2 new incoming of 3, 2 sent`), never text, names or ids.

### Switching over from wx-notify

wx-notify and the watcher can run together, but then a chat listed in both notifies twice. In order:

1. Website, messages service: apply `apps/messages/migrations/004_notify.sql` to its database, set `MESSAGES_NOTIFY_URL` and `MESSAGES_NOTIFY_KEY` in its `.env` (the key minted by an admin account with `notification:push act-as`; see `apps/messages/readme.md` "Notifications") and deploy it. Until then the server accepts events and drops them.
2. Website, messages page, the WeChat card's Notifications: add the chats of `notify.json` (`content: false` = "show the text" off, `mention_only` = "only when someone mentions me"), your names from `self_names`, and the keywords you want (a new account starts with 验证码, 校验码, verification code).
3. Laptop: pull this checkout. `deploy.sh` restarts wx-messages, whose watcher is on unless `.env` says `MESSAGES_WATCH=0`; `journalctl --user -u wx-messages -f` shows `starting wx watch` and, per cycle with messages, an `events:` count line.
4. Laptop: put `WX_NOTIFY=off` in `rss-bridge/.env` and run `rss-bridge/deploy.sh`: it stops and disables wx-notify and keeps it so on later deploys. Its unit link, `notify.py` and `notify.json` stay; removing the line and deploying again brings it back.

### Configuration

Read from `.env` (real environment wins). Also uses `WX_BIN`, `AUTH_TOKEN_URL` and `SITE_URL` as above.

| Key | Default | Meaning |
| --- | --- | --- |
| `SITE_URL` | `https://xxxxxxyz.xyz` | origin |
| `MESSAGES_SERVICE_KEY` | required | `xyzk_...` key with scope `messages:bridge` (that exact word; `messages:read`/`write` do not imply it) |
| `AUTH_TOKEN_URL` | `{SITE_URL}/auth/token` | token exchange; set empty for no auth (local auth-off server) |
| `MESSAGES_URL` | `{SITE_URL}/messages` | service origin plus path; set it to target a local server |
| `MESSAGES_ACCOUNT` | the own wxid | account id declared to the server; default is derived from `db_dir` in `~/.wx-cli/config.json` (the path segment `<wxid>_<4 chars>` without the suffix) |
| `MESSAGES_LABEL` | none | your name for the account, used only when the server creates the row |
| `MESSAGES_WATCH` | on | the new-message watcher; `0`, `off`, `false` or `no` turn it off |
| `WATCH_INTERVAL_MS` | `1500` | the watcher's `wx watch --interval` (shared with wx-notify); at least 100 |
| `WX_BIN` | `wx` | wx binary |

### Setup and checks

1. Mint a service key with scope `messages:bridge` at `/auth/account.html`, put it in `.env` as `MESSAGES_SERVICE_KEY`.
2. `python messages.py --check` prints the urls (the event url too), the account and the own wxid, whether the watcher is on, runs `wx --version`, and exits 1 on problems.
3. `rss-bridge/deploy.sh` links and enables the systemd user unit `wx-messages.service` (restarted when `messages.py`, `bridge.py`, `.env` or the unit change); `rss-bridge/deploy.sh --check` reports it like the other units. File attachments need a `wx` built from this checkout (the `file_*` fields and `wx extract` of files): `deploy.sh` runs `cargo build --release` on every deploy and installs the binary when it changed, restarting the wx daemon, so a pull is enough; `deploy.sh --check` reports `needs a rebuild` while sources are newer than the build. The bridge runs `wx` per request, so it does not need a restart for a new `wx`. Logs: `journalctl --user -u wx-messages -f`; a healthy start logs `subscribed to message requests`.
4. In the panel the account shows as connected while the bridge holds its connection.

Logs carry the op, the result count and the duration, and the watcher's event counts, never message text, names or ids at INFO level.

### Privacy

Message text, and the bytes of an asked attachment, pass through the website for the duration of one request and are not stored there. The service key decides who may read: a key with `messages:read` reaches only the conversations on the grants list you keep in the panel.

The watcher sends every new incoming message's text to the messages service, which keeps none of it. A message that notifies becomes a notification, and the notification service stores each notification's title and content in its `notification_logs` table: turn "show the text" off for a chat whose text should not end up there (a keyword hit still shows its text).

### Tests

`python -m unittest -v` (runs `test_messages.py` with a fake `wx`, whose `watch` prints invented cycles, and an in-process fake server).
