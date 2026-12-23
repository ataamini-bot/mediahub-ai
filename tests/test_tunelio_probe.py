"""Offline checks. No Tunelio account, Docker daemon or network required."""
import contextlib
import io
import json
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import tempfile
import unittest
import warnings
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from scripts import tunelio_probe as probe


KEY = "dummy-private-test-value"
LINK = "https://dl.tunelio.dev/tunnel?id=1&sig=private-test-link"
IMAGE = "sha256:" + "d" * 64
INFO = dict(title="private test title", duration_seconds=4,
            formats=[dict(quality="360p", height=360, file_size=None)])
CREATE = dict(status="ok", url=LINK, quality="360p", mode="video", file_size=None)


class Response(io.BytesIO):
    def __init__(self, value, status=200, **headers):
        super().__init__(value if isinstance(value, bytes) else json.dumps(value).encode())
        self.status = status
        self.headers = headers

    def getheader(self, name, default=None):
        return self.headers.get(name, default)


def credits(n):
    return Response({"credits": n, "plan": "trial"})


class TestProbe(unittest.TestCase):
    def flow(self, responses, live=True, answer="YES", check=None, preflight=None):
        self.calls = []
        calls = self.calls

        class Connection:
            def __init__(self, host, timeout, context):
                assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
                self.host = host

            def request(self, method, path, headers):
                calls.append((self.host, method, path, headers))

            def getresponse(self):
                return responses.pop(0)

            def close(self):
                pass

        out = io.StringIO()
        with (patch.object(probe.http.client, "HTTPSConnection", Connection),
              patch.object(probe, "read_key", return_value=KEY),
              patch.object(probe, "preflight", return_value=IMAGE, side_effect=preflight),
              patch("builtins.input", return_value=answer),
              patch.object(probe, "verify", side_effect=check) as verify,
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(out)):
            self.rc = probe.run(live)
        self.verified = verify.call_count
        self.paths = [urlsplit(item[2]).path for item in calls]
        self.assertNotIn(KEY, out.getvalue())
        self.assertNotIn("private-test-link", out.getvalue())
        self.assertNotIn(INFO["title"], out.getvalue())
        return out.getvalue()

    def test_complete_run_no_key_or_metadata_leaks(self):
        def check(image, file, seconds, height):
            self.assertEqual((image, file.read(), seconds, height), (IMAGE, b"fixture", 4, 360))

        out = self.flow([credits(100), Response(INFO), Response(CREATE),
                         Response(b"fixture", **{"Content-Length": "7"}), credits(84)], check=check)
        self.assertEqual(self.rc, 0)
        self.assertIn("VERIFIED=tunelio", out)
        self.assertIn("BALANCE_DELTA=16", out)
        self.assertEqual(self.paths, ["/credits", "/info", "/create", "/tunnel", "/credits"])
        for host, method, path, headers in self.calls:
            self.assertEqual(method, "GET")
            self.assertNotIn(KEY, path)
            if path.startswith("/tunnel?"):
                self.assertEqual(host, "dl.tunelio.dev")
                self.assertNotIn("Authorization", headers)
            else:
                self.assertEqual(host, "tunelio.dev")
                self.assertEqual(headers["Authorization"], "Bearer " + KEY)
        self.assertEqual(parse_qs(urlsplit(self.calls[2][2]).query),
                         {"url": [probe.SAMPLE], "quality": ["360p"]})

    def test_no_spend_without_confirmation_or_capacity(self):
        for opts, expected in [({"live": False}, "AUTH=OK"), ({"answer": ""}, "CANCELLED"),
                               ({"answer": "no"}, "CANCELLED"),
                               ({"preflight": probe.Failure("LOW_DISK")}, "LOW_DISK")]:
            out = self.flow([credits(100)], **opts)
            self.assertIn(expected, out)
            self.assertEqual(self.paths, ["/credits"])
        self.assertIn("INSUFFICIENT_CREDITS", self.flow([credits(15)]))
        self.assertEqual(self.paths, ["/credits"])

    def test_limits_and_transient_errors_never_replay_billed_calls(self):
        for status in (401, 402, 403, 429, 500, 503):
            out = self.flow([credits(99), Response(INFO), Response({"status": KEY}, status), credits(93)])
            self.assertIn(f"CREATE=HTTP_{status}", out)
            self.assertEqual(self.paths.count("/create"), 1)
            self.assertEqual(self.paths.count("/info"), 1)
            self.assertNotIn("/tunnel", self.paths)
            if status == 429:
                self.assertEqual(self.paths[-1], "/create")

    def test_regressed_balance_never_reaches_create(self):
        out = self.flow([credits(30), Response(INFO, **{"X-Credits-Remaining": "9"}), credits(9)])
        self.assertIn("INSUFFICIENT_CREDITS", out)
        self.assertEqual(self.paths, ["/credits", "/info", "/credits"])

    def test_malformed_credit_data_or_error_does_not_spend(self):
        for bad in (Response({"credits": True}), Response({"credits": "100"}),
                    Response(b"<html>not json</html>"), Response({"status": KEY})):
            self.flow([bad])
            self.assertEqual(self.rc, 1)
            self.assertEqual(self.paths, ["/credits"])

    def test_auth_redirect_not_followed(self):
        out = self.flow([Response({}, 302, Location="https://elsewhere.invalid/")])
        self.assertIn("HTTP_302", out)
        self.assertEqual(self.paths, ["/credits"])

    def test_no_redirect_or_fresh_link_after_tunnel_errors(self):
        for error in (302, 403, 410, 429, 503):
            out = self.flow([credits(50), Response(INFO), Response(CREATE),
                             Response({}, error, Location=LINK), credits(34)])
            self.assertIn(f"DOWNLOAD=HTTP_{error}", out)
            self.assertEqual(self.paths.count("/create"), 1)
            self.assertEqual(self.paths.count("/tunnel"), 1)
            self.assertEqual(self.verified, 0)

    def test_tunnel_rejects_wrong_authority_path_or_protocol(self):
        for url in ("http://tunelio.dev/tunnel?a=b", "https://tunelio.dev.evil.invalid/tunnel?a=b",
                    "https://tunelio.dev@127.0.0.1/tunnel?a=b", "https://127.0.0.1/tunnel?a=b",
                    "https://user@tunelio.dev/tunnel?a=b", "https://tunelio.dev:8000/tunnel?a=b",
                    "https://tunelio.dev/credits?a=b", "https://tunelio.dev/tunnel?a=b\n",
                    "//elsewhere.invalid/tunnel?x=3", None):
            with self.assertRaises(probe.Failure):
                probe.media_target(url)
        self.assertEqual(probe.media_target("/tunnel?a=b"), ("tunelio.dev", "/tunnel?a=b"))

    def test_oversize_html_and_truncation_are_not_success(self):
        for media, label in [(Response(b"abcdef"), "SIZE_LIMIT"),
                             (Response(b"abc", **{"Content-Length": "4"}), "INCOMPLETE_FILE"),
                             (Response(b"html", **{"Content-Type": "text/html"}), "NOT_MEDIA"),
                             (Response(b""), "INCOMPLETE_FILE")]:
            with patch.object(probe, "LIMIT", 5):
                out = self.flow([credits(100), Response(INFO), Response(CREATE), media, credits(84)])
            self.assertIn("DOWNLOAD=" + label, out)
            self.assertNotIn("VERIFIED=tunelio", out)
            self.assertEqual(self.verified, 0)

    def test_selects_bounded_quality_and_checks_delivered_height(self):
        data = dict(INFO, formats=[dict(quality="360p", file_size=probe.LIMIT + 1),
                                   dict(quality="240p", height=240)])
        self.assertEqual(probe.select_video(data)[1], "240p")
        with self.assertRaisesRegex(probe.Failure, "SIZE_LIMIT"):
            probe.select_video(dict(INFO, formats=data["formats"][:1]))
        data["formats"][0]["file_size"] = 1024
        delivered = []
        out = self.flow([credits(100), Response(data), Response(dict(CREATE, quality="240p")),
                         Response(b"test"), credits(84)], check=lambda *a: delivered.append(a[-1]))
        self.assertIn("REQUESTED=360p", out)
        self.assertEqual(delivered, [240])

    def test_docker_has_no_network_or_bind_mounts(self):
        args = probe.docker_cmd(IMAGE, "python")
        self.assertTrue({"--network=none", "--read-only", "--rm", "--pull=never",
                         "--cap-drop=ALL", "--user=65534:65534"}.issubset(args))
        self.assertFalse({"--mount", "-v", "--env-file", "--privileged"}.intersection(args))
        self.assertNotIn(KEY, " ".join(args))

    def test_getpass_never_falls_back_to_echo(self):
        def unsafe():
            warnings.warn("visible input", probe.getpass.GetPassWarning)
            return "should-not-be-read"
        with (patch.object(probe.sys.stdin, "isatty", return_value=True),
              patch.object(probe.getpass, "getpass", side_effect=lambda _: unsafe())):
            with self.assertRaises(probe.getpass.GetPassWarning):
                probe.read_key()

    def test_verification_failure_and_balance_failure_are_independent(self):
        data = [credits(40), Response(INFO), Response(CREATE), Response(b"test"), Response({}, 500)]
        out = self.flow(data, check=RuntimeError(KEY))
        self.assertIn("CHECK=FAILED VERIFIED=NONE", out)
        self.assertIn("CREDITS_AFTER=UNKNOWN", out)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires ffmpeg")
    def test_real_inspector_without_network(self):
        with tempfile.TemporaryDirectory() as td:
            full = Path(td) / "av.mp4"
            other = Path(td) / "other.mp4"
            cmd = ["ffmpeg", "-v", "error", "-y"]
            subprocess.run(cmd + ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=15",
                                  "-f", "lavfi", "-i", "sine=frequency=350:sample_rate=44100",
                                  "-t", "4", "-c:v", "mpeg4", "-threads", "1", "-c:a", "aac",
                                  "-movflags", "+faststart", str(full)], check=True)
            wrapper = probe.INSPECT.replace("/tmp/sample.mp4", td + "/inspected.mp4")

            def inspect(path, duration=4, height=360):
                Path(td, "inspected.mp4").unlink(missing_ok=True)
                with (path.open("rb") as f, patch.object(probe, "INSPECT", wrapper),
                      patch.object(probe, "docker_cmd", return_value=[sys.executable])):
                    probe.verify(IMAGE, f, duration, height)

            inspect(full)
            for duration, height in ((4, 720), (90, 360)):
                with self.assertRaises(probe.Failure):
                    inspect(full, duration, height)
            for flag in ["-an", "-vn"]:
                subprocess.run(cmd + ["-i", str(full), flag, "-c", "copy", str(other)], check=True)
                with self.assertRaises(probe.Failure):
                    inspect(other)
            for data in (b"<html>html</html>", full.read_bytes()[:50000]):
                other.write_bytes(data)
                with self.assertRaises(probe.Failure):
                    inspect(other)
