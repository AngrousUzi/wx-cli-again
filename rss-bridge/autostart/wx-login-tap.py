#!/usr/bin/env python3
"""wx-login-tap: get WeChat Linux logged in after an autostart launch.

Runs as the desktop user from a GNOME autostart entry. Screenshots go through
GNOME Shell's own Screenshot D-Bus service with flash=false, so there is no
shutter sound and no screen flash. gnome-shell serves that service only to a
sender owning an allow-listed bus name, so the script owns org.gnome.Screenshot
on the session bus first (needs python3-gi). If that does not work it falls back
to `gnome-screenshot -f` (shutter + flash) for the rest of the run, and the
focused-window check below is unavailable.

Every poll:

1. Logged-in check. ScreenshotWindow captures the focused window at its own
   size. At least MAIN_WINDOW_MIN_WIDTH px wide means the WeChat main window:
   logged in, however that happened (our click, a QR scan on the phone), exit 0.
   Narrower means the login window (about 410 px; QR code or 进入微信 button).
   This assumes WeChat holds keyboard focus, which is true on the unattended
   host where WeChat is the only autostarted app. As a guard, a wide focused
   window does not count while the probe pixel shows the green button.
2. Button. A full-screen shot; if the pixel at --probe is WeChat green (the
   进入微信 button of the auto-login window in the top-left corner), it drives a
   virtual relative mouse (uinput, needs root, so it spawns itself through
   `sudo -n --mouse-server`) in a closed loop: move, find the cursor by diffing a
   screenshot taken with and without the pointer, correct, and click once the
   cursor is within TOLERANCE px of the button center.
3. Anomaly. Not logged in and no green button --grace seconds after start (or
   after the last click), or the button still green after MAX_CLICKS clicks: QR
   login needed, WeChat not up, or stuck. The script uploads a picture to the
   website's transfer service, so the QR can be scanned from the phone: the
   login-sized focused-window shot when there is one, else the top-left --crop of
   the full screenshot. It re-uploads when the picture changes or every
   --reupload seconds (never more often than every 20 s), polls every 10 s, and,
   when the focused-window check works (so a scan can be noticed), keeps
   watching until --qr-wait seconds after start.

Exit codes: 0 once WeChat is logged in (without the focused-window check: once
the button is gone after a click), 1 on timeout (after one last upload).

Touch and keyboard injection are NOT used: on this GNOME 46 / Wayland session
mutter drops uinput touchscreens and keyboards, only relative mice get through.

    wx-login-tap.py [--probe 150 320] [--target 205 327] [--max-wait 180]
                    [--qr-wait 1800] [--grace 45] [--interval 3] [--reupload 300]
                    [--crop 520 640]            (0 0 = full screen)
    wx-login-tap.py --status                    self-check: quiet backend, logged-in verdict,
                                                probe pixel, upload config; no click, no upload
    wx-login-tap.py --upload-now                upload one shot labelled "test", print the
                                                HTTP answer; exit 0 on success
    sudo wx-login-tap.py --mouse-server         (internal; reads "move dx dy" / "click" / "quit" on stdin)

Upload config comes from rss-bridge/.env (real environment variables win):
    TRANSFER_SERVICE_KEY   xyzk_... service key with scope transfer:add; empty = no uploads
    TRANSFER_TTL_SECONDS   lifetime of an uploaded screenshot (default 1800)
    SITE_URL               website origin (default https://xxxxxxyz.xyz)
"""

import argparse
import io
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

# The script is symlinked to ~/.local/bin; resolve it to find rss-bridge/.
HERE = os.path.dirname(os.path.realpath(__file__))
RSS_BRIDGE_DIR = os.path.dirname(HERE)
ENV_PATH = os.path.join(RSS_BRIDGE_DIR, ".env")

PROBE_PLAIN = "/tmp/wx-login-probe.png"
PROBE_CURSOR = "/tmp/wx-login-probe-cursor.png"
PROBE_WINDOW = "/tmp/wx-login-window.png"
TOLERANCE = 8  # px; the button is about 168x34 px
MAX_STEPS = 10
MAX_CLICKS = 3  # successful clicks after which a still-green button counts as stuck
MAX_CLICK_ATTEMPTS = 6  # click_at() runs, including ones that could not steer the cursor

MAIN_WINDOW_MIN_WIDTH = 600  # px; the login window is about 410 px wide

SCREENSHOT_BUS_NAME = "org.gnome.Screenshot"  # one of the names gnome-shell lets call Screenshot
NAME_ACQUIRE_TIMEOUT = 5  # seconds
SHELL_CALL_TIMEOUT_MS = 20000
SHELL_MAX_FAILURES = 3  # consecutive full-screen failures, after a first success, before falling back

DEFAULT_SITE_URL = "https://xxxxxxyz.xyz"
DEFAULT_TRANSFER_TTL = 1800  # seconds
USER_AGENT = "wx-login-tap/1.0"  # Cloudflare rejects the default urllib UA (error 1010)
UPLOAD_TIMEOUT = 20  # seconds
CHANGE_THRESHOLD = 12  # mean abs grey difference (0..255) of the 16x16 signature
MIN_UPLOAD_INTERVAL = 20  # seconds between upload attempts, whatever happens
SIGNATURE_SIZE = 16
ANOMALY_POLL = 10  # seconds between polls while waiting on a human


def _emit(line):
    try:
        print(line, flush=True)
    except UnicodeEncodeError:  # non-UTF-8 stdout (C locale)
        print(line.encode("ascii", "backslashreplace").decode("ascii"), flush=True)


def log(msg):
    _emit(f"wx-login-tap: {time.strftime('%H:%M:%S')} {msg}")


_LOGGED_ONCE = set()


def log_once(key, msg):
    if key not in _LOGGED_ONCE:
        _LOGGED_ONCE.add(key)
        log(msg)


def is_wechat_green(rgb):
    r, g, b = rgb[:3]
    return r < 80 and g > 160 and b < 140 and g > r + 80


def logged_in_from_window(img):
    """Verdict from a focused-window shot: True for a main-window-sized window,
    False for a login-sized one, None when there is no shot (unknown)."""
    if img is None:
        return None
    return img.width >= MAIN_WINDOW_MIN_WIDTH


# -- screenshots --------------------------------------------------------------

def _open_rgb(path):
    from PIL import Image
    with Image.open(path) as im:
        return im.convert("RGB")


class ShellScreenshot:
    """GNOME Shell's org.gnome.Shell.Screenshot service, flash off:
        Screenshot(b include_cursor, b flash, s filename) -> (b success, s filename_used)
        ScreenshotWindow(b include_frame, b include_cursor, b flash, s filename) -> (b, s)
    gnome-shell only serves senders that own an allow-listed name, so this owns
    org.gnome.Screenshot first. A setup problem, or a full-screen failure before
    the first success, disables it for the run and releases the name (a running
    gnome-screenshot needs it for itself). ScreenshotWindow failures (e.g. no
    focused window) only make that one shot unavailable."""

    def __init__(self):
        self.disabled = False
        self.ready = False
        self.name_owned = False
        self.conn = None
        self.owner_id = None
        self.successes = 0
        self.failures = 0
        self.last_error = ""
        self._Gio = None
        self._GLib = None

    def _release(self):
        if self.owner_id is not None and self._Gio is not None:
            try:
                self._Gio.bus_unown_name(self.owner_id)
            except Exception:
                pass
        self.owner_id = None
        self.name_owned = False

    def _disable(self, why):
        self.disabled = True
        self.ready = False
        self.last_error = why
        self._release()
        log(f"quiet screenshot unavailable ({why}); using gnome-screenshot (shutter + flash) from now on")

    def _setup(self):
        try:
            import gi
            gi.require_version("Gio", "2.0")
            gi.require_version("GLib", "2.0")
            from gi.repository import Gio, GLib
        except Exception as e:
            self._disable(f"python3-gi: {e}")
            return False
        self._Gio, self._GLib = Gio, GLib
        outcome = []

        def acquired(*_):
            outcome.append(True)

        def lost(*_):
            outcome.append(False)

        try:
            self.owner_id = Gio.bus_own_name(Gio.BusType.SESSION, SCREENSHOT_BUS_NAME,
                                             Gio.BusNameOwnerFlags.NONE, None, acquired, lost)
        except Exception as e:
            self._disable(f"cannot request {SCREENSHOT_BUS_NAME}: {e}")
            return False
        ctx = GLib.MainContext.default()
        end = time.monotonic() + NAME_ACQUIRE_TIMEOUT
        while not outcome and time.monotonic() < end:
            if not ctx.iteration(False):
                time.sleep(0.02)
        if not outcome:
            self._disable(f"no answer for {SCREENSHOT_BUS_NAME} within {NAME_ACQUIRE_TIMEOUT}s")
            return False
        if not outcome[0]:
            self._disable(f"{SCREENSHOT_BUS_NAME} is owned by another process "
                          "(gnome-screenshot or another wx-login-tap running?)")
            return False
        self.name_owned = True
        try:
            # The shared session connection, the same one bus_own_name used, so
            # the calls come from the name owner.
            self.conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except Exception as e:
            self._disable(f"session bus: {e}")
            return False
        self.ready = True
        time.sleep(0.3)  # gnome-shell learns the new owner from a NameOwnerChanged signal
        return True

    def _call(self, method, signature, args, path):
        GLib, Gio = self._GLib, self._Gio
        try:
            os.unlink(path)
        except OSError:
            pass
        ret = self.conn.call_sync("org.gnome.Shell", "/org/gnome/Shell/Screenshot", "org.gnome.Shell.Screenshot",
                                  method, GLib.Variant(signature, args), None,
                                  Gio.DBusCallFlags.NONE, SHELL_CALL_TIMEOUT_MS, None)
        ok, used = ret.unpack()
        if not ok:
            raise RuntimeError(f"{method} answered success=false")
        return _open_rgb(used or path)

    def shoot(self, path, with_pointer=False):
        """Full screen as an RGB PIL image, or None (check `disabled` for whether to fall back)."""
        if self.disabled:
            return None
        if not self.ready and not self._setup():
            return None
        tries = 2 if self.successes == 0 else 1  # the first call may race the shell's name watch
        err = None
        for attempt in range(tries):
            try:
                im = self._call("Screenshot", "(bbs)", (bool(with_pointer), False, path), path)
            except Exception as e:
                err = e
                if attempt + 1 < tries:
                    time.sleep(1)
                continue
            if self.successes == 0:
                log("quiet screenshot works (gnome-shell D-Bus, flash off)")
            self.successes += 1
            self.failures = 0
            return im
        self.failures += 1
        self.last_error = str(err)
        if self.successes == 0 or self.failures >= SHELL_MAX_FAILURES:
            self._disable(f"Screenshot call failed: {err}")
        else:
            log(f"quiet screenshot failed ({err}), retrying next poll")
        return None

    def shoot_window(self, path):
        """The focused window (frame included, no cursor) as an RGB PIL image, or None."""
        if self.disabled:
            return None
        if not self.ready and not self._setup():
            return None
        try:
            return self._call("ScreenshotWindow", "(bbbs)", (True, False, False, path), path)
        except Exception as e:
            self.last_error = str(e)
            log_once(f"window-shot:{e}", f"focused-window shot failed ({e})")
            return None


def gnome_screenshot(path, with_pointer=False):
    cmd = ["gnome-screenshot", "-f", path] + (["-p"] if with_pointer else [])
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
        log(f"screenshot failed: {e}")
        return None
    try:
        return _open_rgb(path)
    except Exception as e:
        log(f"screenshot unreadable: {e}")
        return None


_SHELL_SHOT = ShellScreenshot()
LAST_BACKEND = None


def screenshot(path, with_pointer=False):
    """The single full-screen entry point: quiet gnome-shell call while it works, else gnome-screenshot."""
    global LAST_BACKEND
    if not _SHELL_SHOT.disabled:
        LAST_BACKEND = "gnome-shell D-Bus (quiet)"
        im = _SHELL_SHOT.shoot(path, with_pointer)
        if im is not None or not _SHELL_SHOT.disabled:
            return im
    LAST_BACKEND = "gnome-screenshot"
    return gnome_screenshot(path, with_pointer)


def focused_window_image():
    """The focused window at its own size, or None when the quiet backend is
    unavailable or the call fails. There is no gnome-screenshot fallback: that
    would bring back the shutter on every poll."""
    return _SHELL_SHOT.shoot_window(PROBE_WINDOW)


def find_cursor():
    """Return the cursor hotspot (top-left of the arrow) or None."""
    from PIL import ImageChops
    a = screenshot(PROBE_PLAIN)
    b = screenshot(PROBE_CURSOR, with_pointer=True)
    if a is None or b is None or a.size != b.size:
        return None
    bbox = ImageChops.difference(a, b).convert("L").point(lambda v: 255 if v > 40 else 0).getbbox()
    if not bbox:
        return None
    w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    if w > 80 or h > 80:  # something else changed on screen, not just the pointer
        return None
    return bbox[0], bbox[1]


def probe_pixel(im, probe):
    x, y = probe
    if not (0 <= x < im.size[0] and 0 <= y < im.size[1]):
        log_once("probe-range", f"probe {tuple(probe)} is outside the {im.size[0]}x{im.size[1]} screen")
        return None
    return im.getpixel((x, y))


def crop_box(size, crop):
    """Top-left (W, H) box clamped to the image; a non-positive W or H means the full width/height."""
    iw, ih = size
    w, h = crop if crop else (0, 0)
    w = iw if w <= 0 else min(w, iw)
    h = ih if h <= 0 else min(h, ih)
    return 0, 0, w, h


# -- transfer upload ----------------------------------------------------------

def image_signature(img):
    """16x16 greyscale thumbnail bytes, for cheap change detection."""
    from PIL import Image
    nearest = getattr(Image, "Resampling", Image).NEAREST
    return img.convert("L").resize((SIGNATURE_SIZE, SIGNATURE_SIZE), nearest).tobytes()


def signature_distance(a, b):
    """Mean absolute difference per pixel, 0..255. Incomparable signatures count as 255."""
    if not a or not b or len(a) != len(b):
        return 255.0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def upload_due(now, sig, last_sig, last_upload, last_attempt, reupload, force=False):
    if last_attempt is not None and now - last_attempt < MIN_UPLOAD_INTERVAL:
        return False
    if force or last_sig is None or last_upload is None:
        return True
    if signature_distance(sig, last_sig) > CHANGE_THRESHOLD:
        return True
    return reupload > 0 and now - last_upload >= reupload


def _header_quote(s):
    return str(s).replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")


def multipart_body(fields, file_field, filename, data, content_type):
    """multipart/form-data body with the plain `fields` first and one file part.
    Returns (body, boundary)."""
    while True:
        boundary = "wxlogintap" + uuid.uuid4().hex
        if boundary.encode("ascii") not in data and not any(boundary in str(v) for v in fields.values()):
            break
    crlf = b"\r\n"
    dash = b"--" + boundary.encode("ascii")
    parts = []
    for name, value in fields.items():
        parts += [dash, crlf,
                  f'Content-Disposition: form-data; name="{_header_quote(name)}"'.encode("utf-8"), crlf,
                  crlf, str(value).encode("utf-8"), crlf]
    parts += [dash, crlf,
              f'Content-Disposition: form-data; name="{_header_quote(file_field)}"; '
              f'filename="{_header_quote(filename)}"'.encode("utf-8"), crlf,
              f"Content-Type: {content_type}".encode("utf-8"), crlf,
              crlf, data, crlf,
              dash, b"--", crlf]
    return b"".join(parts), boundary


def _load_env_fallback(path, environ):
    """Minimal KEY=VALUE reader, used when bridge.py cannot be imported."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip().lstrip("\ufeff")
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, value = (part.strip() for part in line.split("=", 1))
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value[:value.find(" #")].rstrip()
        if key and key not in environ:
            environ[key] = value


def _env_loader():
    try:
        if RSS_BRIDGE_DIR not in sys.path:
            sys.path.insert(0, RSS_BRIDGE_DIR)
        from bridge import load_env_file
        return load_env_file
    except Exception as e:
        log_once("bridge-import", f"bridge.py not importable ({e}); using the built-in .env reader")
        return _load_env_fallback


def load_env(path, environ):
    if not path:
        return
    loader = _env_loader()
    try:
        loader(path, environ)
    except Exception as e:
        log(f"reading {path} failed ({e}); retrying with the built-in reader")
        _load_env_fallback(path, environ)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirected POST would come back as a GET of the item list; report the 3xx instead."""

    def redirect_request(self, *args, **kwargs):
        return None


def _http_open(req, timeout):
    return urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout)


def _error_body(e):
    try:
        return e.read(1000).decode("utf-8", "replace").strip().replace("\n", " ")[:200]
    except Exception:
        return ""


class TransferUploader:
    """Uploads screenshots to {SITE_URL}/transfer/api/items as personal file items,
    with `notify=always`: the notification for a login picture comes through
    during a focus block too, because the QR code expires.
    After each upload() `last_status` (HTTP code or None) and `last_body` hold the answer."""

    def __init__(self, reupload=300, environ=None, env_path=ENV_PATH):
        env = dict(os.environ if environ is None else environ)  # a copy: keys stay out of child processes
        load_env(env_path, env)
        self.env_path = env_path
        self.site_url = (env.get("SITE_URL") or DEFAULT_SITE_URL).strip().rstrip("/")
        self.key = (env.get("TRANSFER_SERVICE_KEY") or "").strip()
        self.ttl = DEFAULT_TRANSFER_TTL
        raw_ttl = (env.get("TRANSFER_TTL_SECONDS") or "").strip()
        if raw_ttl:
            try:
                ttl = int(raw_ttl)
                if ttl <= 0:
                    raise ValueError
                self.ttl = ttl
            except ValueError:
                log(f"ignoring TRANSFER_TTL_SECONDS={raw_ttl!r}, using {DEFAULT_TRANSFER_TTL}")
        self.reupload = reupload
        self.last_sig = None
        self.last_upload = None
        self.last_attempt = None
        self.last_status = None
        self.last_body = ""

    @property
    def configured(self):
        return bool(self.key)

    @property
    def endpoint(self):
        return f"{self.site_url}/transfer/api/items"

    def upload(self, image, label):
        """POST one PNG. True on a 2xx answer; logs and returns False on anything else. Never raises."""
        self.last_status, self.last_body = None, ""
        if not self.configured:
            self.last_body = "TRANSFER_SERVICE_KEY is not set"
            return False
        filename = f"wechat-login-{label}-{time.strftime('%H%M%S')}.png"
        data = b""
        try:
            buf = io.BytesIO()
            image.save(buf, format="PNG")
            data = buf.getvalue()
            body, boundary = multipart_body(
                {"ttl_seconds": str(self.ttl), "notify": "always"}, "file", filename, data, "image/png")
            req = urllib.request.Request(self.endpoint, data=body, method="POST", headers={
                "Authorization": f"Bearer {self.key}",
                "User-Agent": USER_AGENT,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Accept": "application/json",
            })
            with _http_open(req, UPLOAD_TIMEOUT) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                raw = resp.read(65536)
        except urllib.error.HTTPError as e:
            self.last_status, self.last_body = e.code, _error_body(e)
            log(f"upload of {filename} failed: HTTP {e.code} {self.last_body}")
            return False
        except Exception as e:
            self.last_body = str(e)
            log(f"upload of {filename} failed: {e}")
            return False
        self.last_status = status
        self.last_body = raw.decode("utf-8", "replace").strip()
        if not 200 <= status < 300:
            log(f"upload of {filename} failed: HTTP {status} {self.last_body[:200]}")
            return False
        detail = ""
        try:
            item = json.loads(self.last_body)
        except ValueError:
            item = None
        if isinstance(item, dict) and item.get("id") is not None:
            detail = f" as item {item['id']}"
            if item.get("expires_at"):
                detail += f" (expires {item['expires_at']})"
        log(f"uploaded {filename} ({len(data)} bytes){detail}; see {self.site_url}/transfer/")
        return True

    def maybe_upload(self, image, label, force=False):
        """Upload when the picture changed, nothing was uploaded yet, --reupload
        seconds passed, or `force`; never twice within MIN_UPLOAD_INTERVAL.
        True when it actually uploaded."""
        if not self.configured or image is None:
            return False
        try:
            sig = image_signature(image)
        except Exception as e:
            log_once("signature", f"change detection unavailable ({e})")
            sig = None
        now = time.time()
        if not upload_due(now, sig, self.last_sig, self.last_upload, self.last_attempt, self.reupload, force):
            return False
        self.last_attempt = now
        if not self.upload(image, label):
            return False
        self.last_sig, self.last_upload = sig, now
        return True


# -- root side: virtual mouse -------------------------------------------------

def mouse_server():
    from evdev import UInput, ecodes as e
    ui = UInput({e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT], e.EV_REL: [e.REL_X, e.REL_Y]},
                name="wx-login-tap mouse")
    time.sleep(2.5)  # mutter needs a moment to pick the device up
    print("ready", flush=True)
    for line in sys.stdin:
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "move" and len(parts) == 3:
            ui.write(e.EV_REL, e.REL_X, int(parts[1]))
            ui.write(e.EV_REL, e.REL_Y, int(parts[2]))
            ui.syn()
        elif parts[0] == "click":
            ui.write(e.EV_KEY, e.BTN_LEFT, 1); ui.syn()
            time.sleep(0.08)
            ui.write(e.EV_KEY, e.BTN_LEFT, 0); ui.syn()
        elif parts[0] == "quit":
            break
        time.sleep(0.25)
        print("ok", flush=True)
    ui.close()


class Mouse:
    def __init__(self):
        self.p = subprocess.Popen(["sudo", "-n", sys.executable, os.path.abspath(__file__), "--mouse-server"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        if self.p.stdout.readline().strip() != "ready":
            raise RuntimeError("mouse server did not start (sudo -n failed?)")

    def cmd(self, s):
        self.p.stdin.write(s + "\n"); self.p.stdin.flush()
        return self.p.stdout.readline().strip() == "ok"

    def close(self):
        try:
            self.cmd("quit")
        except Exception:
            pass
        self.p.wait(timeout=5)


def click_at(tx, ty):
    """Closed-loop: steer the virtual mouse onto (tx, ty) and click. Returns True on click."""
    m = Mouse()
    try:
        m.cmd("move -5000 -5000")  # park at the top-left corner so acceleration errors stay bounded
        pos = find_cursor()
        for step in range(MAX_STEPS):
            if pos is None:
                log("cursor not found, nudging")
                m.cmd("move 3 3")
                pos = find_cursor()
                continue
            dx, dy = tx - pos[0], ty - pos[1]
            log(f"cursor at {pos}, delta ({dx},{dy})")
            if abs(dx) <= TOLERANCE and abs(dy) <= TOLERANCE:
                m.cmd("click")
                log(f"clicked at {pos}")
                return True
            m.cmd(f"move {dx} {dy}")
            pos = find_cursor()
        log("could not steer the cursor onto the button")
        return False
    finally:
        m.close()


# -- main ---------------------------------------------------------------------

def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Get WeChat Linux logged in after an autostart launch.")
    p.add_argument("--probe", nargs=2, type=int, default=[150, 320], metavar=("X", "Y"),
                   help="pixel that is WeChat green when the login button shows (default 150 320)")
    p.add_argument("--target", nargs=2, type=int, default=[205, 327], metavar=("X", "Y"),
                   help="button center to click (default 205 327)")
    p.add_argument("--max-wait", type=int, default=180,
                   help="seconds to wait for a login before giving up (default 180)")
    p.add_argument("--qr-wait", type=int, default=1800,
                   help="once a QR / problem is seen, keep watching until this many seconds after start (default 1800)")
    p.add_argument("--grace", type=float, default=45,
                   help="seconds after start (or after a click) before a missing button counts as a problem (default 45)")
    p.add_argument("--interval", type=float, default=3.0, help="poll interval in seconds (default 3)")
    p.add_argument("--reupload", type=float, default=300,
                   help="re-upload an unchanged picture after this many seconds; 0 = only on change (default 300)")
    p.add_argument("--crop", nargs=2, type=int, default=[520, 640], metavar=("W", "H"),
                   help="top-left part of the full screenshot to upload when no focused-window shot is "
                        "available; 0 0 = full screen (default 520 640)")
    p.add_argument("--status", action="store_true",
                   help="self-check (quiet backend, logged-in verdict, probe pixel, upload config), then exit")
    p.add_argument("--upload-now", action="store_true",
                   help="upload one shot labelled 'test', print the HTTP answer, exit 0 on success")
    p.add_argument("--mouse-server", action="store_true", help=argparse.SUPPRESS)
    return p.parse_args(argv)


def upload_picture(win, verdict, im, crop):
    """What to upload: the login-sized focused-window shot, else the --crop of the full screenshot."""
    if verdict is False and win is not None:
        return win
    if im is None:
        return None
    return im.crop(crop_box(im.size, crop))


def status(a):
    _emit(f"wx-login-tap --status, {time.strftime('%Y-%m-%d %H:%M:%S')}")
    s = _SHELL_SHOT
    win = focused_window_image()
    win_error = s.last_error
    im = screenshot(PROBE_PLAIN)
    _emit(f"quiet backend: {SCREENSHOT_BUS_NAME} owned: {'yes' if s.name_owned else 'no'}"
          + (f" (disabled: {s.last_error})" if s.disabled else ""))
    if win is not None:
        _emit(f"  ScreenshotWindow: ok, {win.width}x{win.height}, saved to {PROBE_WINDOW}")
    else:
        _emit(f"  ScreenshotWindow: FAILED ({win_error or 'unavailable'})")
    if im is not None:
        _emit(f"  full screenshot: ok via {LAST_BACKEND}, {im.width}x{im.height}, saved to {PROBE_PLAIN}")
    else:
        _emit(f"  full screenshot: FAILED (last backend tried: {LAST_BACKEND})")
    verdict = logged_in_from_window(win)
    px = probe_pixel(im, a.probe) if im is not None else None
    green = px is not None and is_wechat_green(px)
    if verdict is None:
        _emit("logged in: unknown (no focused-window shot)")
    elif verdict and green:
        _emit(f"logged in: no (focused window {win.width}x{win.height} is wide, but the button is showing: "
              "another app has focus)")
    elif verdict:
        _emit(f"logged in: yes (focused window {win.width}x{win.height}, >= {MAIN_WINDOW_MIN_WIDTH} px wide)")
    else:
        _emit(f"logged in: no (focused window {win.width}x{win.height}, login-sized)")
    if im is not None:
        _emit(f"probe {tuple(a.probe)}: {px} -> {'WeChat green (进入微信 button showing)' if green else 'not green'}")
    up = TransferUploader(reupload=a.reupload)
    if up.configured:
        _emit(f"transfer upload: configured, {up.endpoint} (ttl {up.ttl}s)")
    else:
        _emit(f"transfer upload: NOT configured (set TRANSFER_SERVICE_KEY in {up.env_path})")
    return 0


def upload_now(a):
    up = TransferUploader(reupload=a.reupload)
    if not up.configured:
        _emit(f"transfer upload: NOT configured (set TRANSFER_SERVICE_KEY in {up.env_path})")
        return 1
    img = focused_window_image()
    source = "focused window"
    if img is None:
        im = screenshot(PROBE_PLAIN)
        if im is None:
            _emit("no screenshot available, nothing uploaded")
            return 1
        img = im.crop(crop_box(im.size, a.crop))
        source = f"full screenshot cropped to --crop {a.crop[0]} {a.crop[1]}"
    _emit(f"uploading {source} ({img.width}x{img.height}) to {up.endpoint}")
    ok = up.upload(img, "test")
    _emit(f"HTTP {up.last_status if up.last_status is not None else '-'}: {up.last_body[:1000]}")
    return 0 if ok else 1


def run(a):
    uploader = TransferUploader(reupload=a.reupload)
    log(f"waiting for WeChat to log in (max {a.max_wait}s, up to {a.qr_wait}s once a QR or problem shows); "
        + (f"uploads to {uploader.endpoint}" if uploader.configured else "uploads off (no TRANSFER_SERVICE_KEY)"))
    start = time.time()
    deadline = start + a.max_wait
    clicks = attempts = 0
    last_click = None
    clicking = True

    def anomaly(label, picture, verdict):
        nonlocal deadline
        if uploader.configured:
            uploader.maybe_upload(picture, label)
        if verdict is not None and a.qr_wait > 0:  # a scan can only be noticed with the window check
            extended = max(deadline, start + a.qr_wait)
            if extended > deadline:
                log(f"watching for a login until {time.strftime('%H:%M:%S', time.localtime(extended))}")
                deadline = extended
        time.sleep(max(a.interval, ANOMALY_POLL))

    while time.time() < deadline:
        now = time.time()
        win = focused_window_image()
        verdict = logged_in_from_window(win)
        im = screenshot(PROBE_PLAIN)  # also needed with a login-sized window: it may hold the button
        px = probe_pixel(im, a.probe) if im is not None else None
        green = px is not None and is_wechat_green(px)
        if verdict:
            if not green:
                log(f"WeChat logged in (focused window {win.width}x{win.height})")
                return 0
            log_once("focus-elsewhere", f"focused window is {win.width}x{win.height} but the 进入微信 button "
                                        "is showing; another app has focus, ignoring the window check")
            win, verdict = None, None
        if im is None:
            time.sleep(a.interval)
            continue
        if green:
            if clicking and clicks < MAX_CLICKS and attempts < MAX_CLICK_ATTEMPTS:
                log(f"login button at {tuple(a.probe)} is {px}, clicking")
                attempts += 1
                try:
                    if click_at(*a.target):
                        clicks += 1
                        last_click = time.time()
                except Exception as e:
                    log(f"click failed: {e}; no more clicking")
                    clicking = False
                else:
                    time.sleep(5)
                    continue
            log_once("stuck", f"button still green after {clicks} click(s) in {attempts} attempt(s), "
                              "giving up on clicking")
            anomaly("stuck", upload_picture(win, verdict, im, a.crop), verdict)
            continue
        if clicks and verdict is None:
            log(f"button gone after {clicks} click(s), done")
            return 0
        if now - max(start, last_click or start) >= a.grace:
            if verdict is False:
                log_once("anomaly-qr", f"focused window is login-sized ({win.width}x{win.height}) and shows no "
                                       "进入微信 button (QR login?)")
            else:
                log_once("anomaly-screen", f"no 进入微信 button after {a.grace:g}s and no focused-window shot")
            if not uploader.configured:
                log_once("no-upload", "not uploading a screenshot: TRANSFER_SERVICE_KEY is not set")
            anomaly("qr" if verdict is False else "screen", upload_picture(win, verdict, im, a.crop), verdict)
            continue
        time.sleep(a.interval)

    if uploader.configured:
        win = focused_window_image()
        verdict = logged_in_from_window(win)
        im = None if verdict is False else screenshot(PROBE_PLAIN)
        uploader.maybe_upload(upload_picture(win, verdict, im, a.crop), "timeout", force=True)
    log("timed out, WeChat is not logged in" if not clicks else f"timed out after {clicks} click(s)")
    return 1


def main(argv=None):
    a = parse_args(argv)
    if a.mouse_server:
        mouse_server()
        return 0
    if a.status:
        return status(a)
    if a.upload_now:
        return upload_now(a)
    return run(a)


if __name__ == "__main__":
    sys.exit(main())
