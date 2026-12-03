"""Unit tests for autostart/wx-login-tap.py. No D-Bus, no GNOME, no network.

The script has a hyphen in its name, so it is loaded from its path. PIL may be
missing on a dev box; the tests that need it are skipped then.
"""

import email.parser
import email.policy
import importlib.util
import io
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "autostart", "wx-login-tap.py")

_spec = importlib.util.spec_from_file_location("wx_login_tap", SCRIPT)
tap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tap)

try:
    from PIL import Image
    HAVE_PIL = True
except ImportError:  # pragma: no cover
    Image = None
    HAVE_PIL = False


class _Img:
    """Stand-in with the one attribute logged_in_from_window reads."""

    def __init__(self, width):
        self.width = width


class ImportTest(unittest.TestCase):
    def test_import_has_no_side_effects(self):
        self.assertNotIn("evdev", sys.modules)
        self.assertFalse(tap._SHELL_SHOT.ready)
        self.assertFalse(tap._SHELL_SHOT.disabled)

    def test_paths_resolve_from_the_real_file(self):
        self.assertEqual(os.path.normcase(tap.RSS_BRIDGE_DIR), os.path.normcase(os.path.realpath(HERE)))
        self.assertEqual(os.path.basename(tap.ENV_PATH), ".env")


class LoggedInFromWindowTest(unittest.TestCase):
    def test_none_is_unknown(self):
        self.assertIsNone(tap.logged_in_from_window(None))

    def test_widths(self):
        self.assertTrue(tap.logged_in_from_window(_Img(1854)))
        self.assertTrue(tap.logged_in_from_window(_Img(tap.MAIN_WINDOW_MIN_WIDTH)))
        self.assertFalse(tap.logged_in_from_window(_Img(tap.MAIN_WINDOW_MIN_WIDTH - 1)))
        self.assertFalse(tap.logged_in_from_window(_Img(410)))

    @unittest.skipUnless(HAVE_PIL, "PIL not installed")
    def test_pil_images(self):
        self.assertTrue(tap.logged_in_from_window(Image.new("RGB", (1854, 524))))
        self.assertFalse(tap.logged_in_from_window(Image.new("RGB", (410, 560))))


class GreenTest(unittest.TestCase):
    def test_wechat_green(self):
        self.assertTrue(tap.is_wechat_green((7, 193, 96)))  # #07C160
        self.assertTrue(tap.is_wechat_green((7, 193, 96, 255)))  # RGBA

    def test_not_green(self):
        for rgb in [(255, 255, 255), (0, 0, 0), (128, 128, 128), (120, 200, 100), (7, 193, 200), (60, 130, 60)]:
            self.assertFalse(tap.is_wechat_green(rgb), rgb)


class CropBoxTest(unittest.TestCase):
    def test_default_crop_inside_screen(self):
        self.assertEqual(tap.crop_box((1920, 1080), (520, 640)), (0, 0, 520, 640))

    def test_clamped(self):
        self.assertEqual(tap.crop_box((400, 300), (520, 640)), (0, 0, 400, 300))

    def test_zero_is_full_screen(self):
        self.assertEqual(tap.crop_box((1920, 1080), (0, 0)), (0, 0, 1920, 1080))
        self.assertEqual(tap.crop_box((1920, 1080), (0, 640)), (0, 0, 1920, 640))


class MultipartTest(unittest.TestCase):
    def setUp(self):
        self.data = b"\x89PNG\r\n\x1a\n\x00binary\r\n--not-a-boundary"
        self.body, self.boundary = tap.multipart_body(
            {"ttl_seconds": "1800"}, "file", "wechat-login-qr-120000.png", self.data, "image/png")

    def test_framing(self):
        b = self.boundary.encode()
        self.assertTrue(self.boundary)
        self.assertNotIn(b, self.data)
        self.assertTrue(self.body.startswith(b"--" + b + b"\r\n"))
        self.assertTrue(self.body.endswith(b"\r\n--" + b + b"--\r\n"))
        self.assertEqual(self.body.count(b"--" + b + b"\r\n"), 2)
        self.assertIn(b'Content-Disposition: form-data; name="ttl_seconds"\r\n\r\n1800\r\n--' + b, self.body)
        self.assertIn(b'Content-Disposition: form-data; name="file"; filename="wechat-login-qr-120000.png"\r\n'
                      b"Content-Type: image/png\r\n\r\n" + self.data + b"\r\n--" + b + b"--\r\n", self.body)

    def test_parses_back(self):
        msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b"Content-Type: multipart/form-data; boundary=" + self.boundary.encode() + b"\r\n\r\n" + self.body)
        self.assertTrue(msg.is_multipart())
        parts = list(msg.iter_parts())
        self.assertEqual(len(parts), 2)
        self.assertEqual(parts[0].get_param("name", header="content-disposition"), "ttl_seconds")
        self.assertEqual(parts[0].get_payload(decode=True), b"1800")
        self.assertEqual(parts[1].get_param("name", header="content-disposition"), "file")
        self.assertEqual(parts[1].get_filename(), "wechat-login-qr-120000.png")
        self.assertEqual(parts[1].get_content_type(), "image/png")
        self.assertEqual(parts[1].get_payload(decode=True), self.data)

    def test_fresh_boundary_each_time(self):
        _, other = tap.multipart_body({}, "file", "x.png", b"", "image/png")
        self.assertNotEqual(other, self.boundary)


class SignatureTest(unittest.TestCase):
    def test_distance(self):
        self.assertEqual(tap.signature_distance(bytes(256), bytes(256)), 0.0)
        self.assertEqual(tap.signature_distance(bytes(256), bytes([255]) * 256), 255.0)
        self.assertEqual(tap.signature_distance(bytes([10] * 4), bytes([20, 20, 0, 0])), 10.0)

    def test_incomparable(self):
        self.assertEqual(tap.signature_distance(None, bytes(256)), 255.0)
        self.assertEqual(tap.signature_distance(bytes(256), bytes(255)), 255.0)
        self.assertEqual(tap.signature_distance(b"", b""), 255.0)

    @unittest.skipUnless(HAVE_PIL, "PIL not installed")
    def test_image_signature(self):
        black = tap.image_signature(Image.new("RGB", (520, 640), (0, 0, 0)))
        white = tap.image_signature(Image.new("RGB", (520, 640), (255, 255, 255)))
        self.assertEqual(len(black), tap.SIGNATURE_SIZE ** 2)
        self.assertEqual(tap.signature_distance(black, white), 255.0)
        self.assertEqual(tap.signature_distance(black, tap.image_signature(Image.new("RGB", (520, 640)))), 0.0)


class UploadDueTest(unittest.TestCase):
    SIG = bytes(256)

    def test_first_upload(self):
        self.assertTrue(tap.upload_due(100, self.SIG, None, None, None, 300))

    def test_min_interval_always_wins(self):
        self.assertFalse(tap.upload_due(110, self.SIG, None, None, 100, 300))
        self.assertFalse(tap.upload_due(110, self.SIG, self.SIG, 100, 100, 300, force=True))

    def test_unchanged_waits_for_reupload(self):
        self.assertFalse(tap.upload_due(200, self.SIG, self.SIG, 100, 100, 300))
        self.assertTrue(tap.upload_due(400, self.SIG, self.SIG, 100, 100, 300))
        self.assertFalse(tap.upload_due(4000, self.SIG, self.SIG, 100, 100, 0))  # 0 = only on change

    def test_change(self):
        changed = bytes([tap.CHANGE_THRESHOLD + 1]) * 256
        barely = bytes([tap.CHANGE_THRESHOLD]) * 256
        self.assertTrue(tap.upload_due(130, changed, self.SIG, 100, 100, 300))
        self.assertFalse(tap.upload_due(130, barely, self.SIG, 100, 100, 300))

    def test_force_and_failed_attempt(self):
        self.assertTrue(tap.upload_due(130, self.SIG, self.SIG, 100, 100, 300, force=True))
        # a failed attempt at 120 keeps last_upload at 100 but still holds the 20 s floor
        self.assertFalse(tap.upload_due(130, self.SIG, None, None, 120, 300))
        self.assertTrue(tap.upload_due(141, self.SIG, None, None, 120, 300))


class UploaderConfigTest(unittest.TestCase):
    def test_from_environ(self):
        up = tap.TransferUploader(environ={"TRANSFER_SERVICE_KEY": " xyzk_abc ", "SITE_URL": "https://ex.test/",
                                           "TRANSFER_TTL_SECONDS": "600"}, env_path=None)
        self.assertTrue(up.configured)
        self.assertEqual(up.key, "xyzk_abc")
        self.assertEqual(up.endpoint, "https://ex.test/transfer/api/items")
        self.assertEqual(up.ttl, 600)

    def test_defaults(self):
        up = tap.TransferUploader(environ={}, env_path=None)
        self.assertFalse(up.configured)
        self.assertEqual(up.site_url, tap.DEFAULT_SITE_URL)
        self.assertEqual(up.ttl, tap.DEFAULT_TRANSFER_TTL)
        with mock.patch.object(tap, "log"):
            self.assertEqual(tap.TransferUploader(environ={"TRANSFER_TTL_SECONDS": "x"}, env_path=None).ttl,
                             tap.DEFAULT_TRANSFER_TTL)

    def _env_file(self, text):
        d = tempfile.mkdtemp()
        path = os.path.join(d, ".env")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def test_env_file_does_not_override_environ_or_leak(self):
        path = self._env_file("TRANSFER_SERVICE_KEY=xyzk_file\nSITE_URL=https://file.test\n"
                              "OBSIDIAN_SERVICE_KEY=xyzk_other\n")
        environ = {"SITE_URL": "https://env.test"}
        up = tap.TransferUploader(environ=environ, env_path=path)
        self.assertEqual(up.key, "xyzk_file")
        self.assertEqual(up.site_url, "https://env.test")
        self.assertEqual(environ, {"SITE_URL": "https://env.test"})  # the caller's dict is untouched

    def test_fallback_loader(self):
        path = self._env_file('# c\nexport TRANSFER_SERVICE_KEY="xyzk_q"\nSITE_URL=https://a.test # note\nEMPTY=\n')
        env = {}
        tap._load_env_fallback(path, env)
        self.assertEqual(env, {"TRANSFER_SERVICE_KEY": "xyzk_q", "SITE_URL": "https://a.test", "EMPTY": ""})


class _Resp:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    def read(self, n=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@unittest.skipUnless(HAVE_PIL, "PIL not installed")
class UploadTest(unittest.TestCase):
    def setUp(self):
        self.up = tap.TransferUploader(environ={"TRANSFER_SERVICE_KEY": "xyzk_k", "SITE_URL": "https://ex.test"},
                                       env_path=None)
        self.img = Image.new("RGB", (410, 560), (7, 193, 96))
        p = mock.patch.object(tap, "log")
        p.start()
        self.addCleanup(p.stop)

    def test_request(self):
        seen = {}

        def fake_open(req, timeout):
            seen["req"], seen["timeout"] = req, timeout
            return _Resp(201, b'{"id": 42, "kind": "file", "expires_at": "2026-11-04T12:30:00Z"}')

        with mock.patch.object(tap, "_http_open", fake_open):
            self.assertTrue(self.up.upload(self.img, "qr"))
        req = seen["req"]
        self.assertEqual(req.full_url, "https://ex.test/transfer/api/items")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Authorization"), "Bearer xyzk_k")
        self.assertEqual(req.get_header("User-agent"), "wx-login-tap/1.0")
        ctype = req.get_header("Content-type")
        self.assertTrue(ctype.startswith("multipart/form-data; boundary="))
        boundary = ctype.split("boundary=", 1)[1].encode()
        self.assertTrue(req.data.startswith(b"--" + boundary + b"\r\n"))
        self.assertIn(b'name="ttl_seconds"\r\n\r\n1800\r\n', req.data)
        self.assertIn(b'name="notify"\r\n\r\nalways\r\n', req.data)
        self.assertRegex(req.data, rb'filename="wechat-login-qr-\d{6}\.png"')
        self.assertIn(b"\x89PNG", req.data)
        self.assertEqual(seen["timeout"], tap.UPLOAD_TIMEOUT)
        self.assertEqual(self.up.last_status, 201)

    def test_http_error_never_raises(self):
        import urllib.error

        def fake_open(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b"missing scope " * 40))

        with mock.patch.object(tap, "_http_open", fake_open):
            self.assertFalse(self.up.upload(self.img, "qr"))
        self.assertEqual(self.up.last_status, 403)
        self.assertLessEqual(len(self.up.last_body), 200)

    def test_network_error_never_raises(self):
        with mock.patch.object(tap, "_http_open", side_effect=OSError("unreachable")):
            self.assertFalse(self.up.upload(self.img, "qr"))
        self.assertIsNone(self.up.last_status)

    def test_maybe_upload_skips_unchanged(self):
        calls = []
        with mock.patch.object(tap, "_http_open", lambda req, timeout: calls.append(1) or _Resp(201, b"{}")):
            self.assertTrue(self.up.maybe_upload(self.img, "qr"))
            self.up.last_attempt -= 60  # past the 20 s floor
            self.up.last_upload -= 60
            self.assertFalse(self.up.maybe_upload(self.img, "qr"))  # unchanged
            self.assertTrue(self.up.maybe_upload(Image.new("RGB", (410, 560), (255, 255, 255)), "qr"))
        self.assertEqual(len(calls), 2)

    def test_not_configured(self):
        up = tap.TransferUploader(environ={}, env_path=None)
        with mock.patch.object(tap, "_http_open") as op:
            self.assertFalse(up.maybe_upload(self.img, "qr"))
            self.assertFalse(up.upload(self.img, "qr"))
        op.assert_not_called()


class UploadPictureTest(unittest.TestCase):
    @unittest.skipUnless(HAVE_PIL, "PIL not installed")
    def test_choice(self):
        win = Image.new("RGB", (410, 560))
        full = Image.new("RGB", (1920, 1080))
        self.assertIs(tap.upload_picture(win, False, full, (520, 640)), win)
        self.assertEqual(tap.upload_picture(None, None, full, (520, 640)).size, (520, 640))
        self.assertEqual(tap.upload_picture(None, None, full, (0, 0)).size, (1920, 1080))
        self.assertIsNone(tap.upload_picture(None, None, None, (520, 640)))


class ShellScreenshotFallbackTest(unittest.TestCase):
    def test_missing_gi_disables_quiet_backend(self):
        shot = tap.ShellScreenshot()
        with mock.patch.dict(sys.modules, {"gi": None}), mock.patch.object(tap, "log"):
            self.assertIsNone(shot.shoot("/tmp/x.png"))
            self.assertIsNone(shot.shoot_window("/tmp/y.png"))
        self.assertTrue(shot.disabled)
        self.assertFalse(shot.name_owned)
        self.assertIn("python3-gi", shot.last_error)


class ArgsTest(unittest.TestCase):
    def test_defaults(self):
        a = tap.parse_args([])
        self.assertEqual((a.max_wait, a.qr_wait, a.grace, a.reupload), (180, 1800, 45, 300))
        self.assertEqual(a.crop, [520, 640])
        self.assertFalse(a.status or a.upload_now or a.mouse_server)

    def test_flags(self):
        a = tap.parse_args(["--max-wait", "240", "--crop", "0", "0", "--status", "--upload-now"])
        self.assertEqual((a.max_wait, a.crop, a.status, a.upload_now), (240, [0, 0], True, True))


if __name__ == "__main__":
    unittest.main()
