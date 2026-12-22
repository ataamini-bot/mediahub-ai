"""Offline regression tests. Run python3 -m unittest discover -s tests -p test_youtube_probe.py."""
import contextlib
import io
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import youtube_probe as probe


def process(stdout, rc=0):
    return subprocess.CompletedProcess([], rc, stdout.encode(), b"private stderr")


class ProbeTests(unittest.TestCase):
    def test_denial_has_precedence_over_generic_login(self):
        for message, expected in [
            ("Sign in to confirm you’re not a bot", "HUMAN_CHECK"),
            ("BotDetection", "HUMAN_CHECK"),
            ("LOGIN_REQUIRED", "LOGIN_REQUIRED"),
            ("HTTP Error 403: Forbidden", "HTTP_403"),
            ("HTTP Error 429: Too Many Requests", "HTTP_429"),
            ("AGE_RESTRICTED confirm your age", "AGE_CHECK"),
            ("VideoPrivate", "PRIVATE"),
            ("No matching formats found", "NO_FORMAT_18"),
            ("[Errno 27] File too large", "SIZE_LIMIT"),
            ("[Errno 28] No space left on device", "NO_SPACE"),
            ("timeout", "TIMEOUT"),
            ("PlayerError", "JS_RUNTIME"),
            ("ModuleNotFoundError", "DEPENDENCY"),
        ]:
            with self.subTest(message=message):
                self.assertEqual(probe.reason(message), expected)

    def test_only_allowlisted_results_leave_container(self):
        output = ("https://example.invalid/?access_token=secret\nMH:VERSION=secret\n"
                  "MH:INFO\nMH:ERROR=SECRET\nMH:ERROR=HUMAN_CHECK\n")
        summary, outcome = probe.result(process(output, 1))
        self.assertEqual(outcome, "HUMAN_CHECK")
        self.assertEqual(summary, "VERSION=- INFO=HUMAN_CHECK DOWNLOAD=SKIP CHECK=SKIP")

    def test_incomplete_or_failed_result_cannot_pass(self):
        for output, rc in [
            ("MH:OK=300", 0), ("MH:INFO\nMH:DOWNLOAD\nMH:OK=300", 0),
            ("MH:INFO\nMH:DOWNLOAD\nMH:CHECK\nMH:OK=300", 1),
            ("MH:INFO\nMH:DOWNLOAD\nMH:CHECK\nMH:OK=0", 0),
            ("MH:INFO\nMH:DOWNLOAD\nMH:CHECK\nMH:OK=90000000", 0),
        ]:
            self.assertNotEqual(probe.result(process(output, rc))[1], "OK")

    def test_download_errors_are_separate_from_info_errors(self):
        summary, status = probe.result(process("MH:INFO\nMH:DOWNLOAD\nMH:ERROR=NO_FORMAT_18", 1))
        self.assertEqual(status, "NO_FORMAT_18")
        self.assertIn("INFO=OK DOWNLOAD=NO_FORMAT_18 CHECK=SKIP", summary)

    def test_verified_summary(self):
        summary, status = probe.result(process(
            "MH:VERSION=18.3.0\nMH:INFO\nMH:DOWNLOAD\nMH:CHECK\nMH:OK=76543\n"))
        self.assertEqual((summary, status), ("VERSION=18.3.0 INFO=OK DOWNLOAD=OK CHECK=OK BYTES=76543", "OK"))

    def test_unsupported_target(self):
        for args in [("another_id", "title", 30, 2), (probe.VIDEO, "", 2, 1),
                     (probe.VIDEO, "title", 0, 1), (probe.VIDEO, "title", 42, 0)]:
            with self.assertRaises(ValueError):
                probe.ready(*args)

    @patch.object(probe.subprocess, "run")
    def test_disposable_resources(self, run):
        run.return_value = process("MH:INFO\nMH:ERROR=LOGIN_REQUIRED", 1)
        for engine in probe.ENGINES:
            probe.isolated(engine, "test-image", "test_mediahub", b"script")
            args = run.call_args.args[0]
            self.assertEqual(args[:2], ["docker", "run"])
            self.assertTrue({"--pull=never", "--rm", "--read-only", "--cap-drop=ALL",
                             "--security-opt=no-new-privileges", "--memory=512m",
                             "--cpus=0.75", "--log-driver=none"}.issubset(args))
            self.assertFalse({"--mount", "--volume", "-v", "--env-file", "--privileged"}.intersection(args))
            network = args[args.index("--network") + 1]
            self.assertEqual(network, "test_mediahub" if engine == "yt-dlp" else "bridge")

    @patch.object(probe.subprocess, "run")
    def test_timeout_removes_only_named_temporary_container(self, run):
        run.side_effect = [subprocess.TimeoutExpired("docker", 180), process("")]
        self.assertEqual(probe.isolated("pytubefix", "image", "network", b"")[1], "TIMEOUT")
        first, second = [call.args[0] for call in run.call_args_list]
        name = first[first.index("--name") + 1]
        self.assertRegex(name, r"^mh-yt-probe-[0-9a-f]{16}$")
        self.assertEqual(second, ["docker", "rm", "-f", name])

    @patch.object(probe.subprocess, "check_output")
    def test_backend_identity(self, get):
        image = "sha256:" + 64 * "a"
        get.return_value = image + " true mediahub-ai_mediahub "
        self.assertEqual(probe.backend(), (image, "mediahub-ai_mediahub"))
        for bad in [image + " false legacy_mediahub", "bad true mediahub-ai_mediahub",
                    image + " true unrelated", image + " true one_mediahub two_mediahub"]:
            get.return_value = bad
            with self.assertRaises(ValueError):
                probe.backend()

    @patch.object(probe.shutil, "which", return_value="/usr/bin/docker")
    @patch.object(probe, "backend", return_value=("image", "test_mediahub"))
    @patch.object(Path, "read_text", return_value="MemAvailable: 999999 kB")
    @patch.object(probe, "isolated", return_value=("INFO=HTTP_429", "HTTP_429"))
    def test_rate_limit_stops_all_engines(self, run, *_):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(probe.live(), 1)
        run.assert_called_once()
        self.assertIn("STOP=HTTP_429", out.getvalue())

    @patch.object(probe.shutil, "which", return_value="/usr/bin/docker")
    @patch.object(probe, "backend", return_value=("image", "test_mediahub"))
    @patch.object(Path, "read_text", return_value="MemAvailable: 10000 kB")
    @patch.object(probe, "isolated")
    def test_memory_guard(self, run, *_):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(probe.live(), 1)
        run.assert_not_called()
        self.assertIn("STOP=LOW_MEMORY", out.getvalue())


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires ffmpeg")
class MediaTests(unittest.TestCase):
    def test_audio_video_truncation_and_duration(self):
        with tempfile.TemporaryDirectory() as td:
            full = Path(td) / "av.mp4"
            sample = Path(td) / "sample.mp4"
            cmd = ["ffmpeg", "-v", "error", "-y"]
            subprocess.run(cmd + [
                "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=15",
                "-f", "lavfi", "-i", "sine=frequency=350:sample_rate=44100",
                "-t", "4", "-c:v", "mpeg4", "-threads", "1", "-c:a", "aac",
                "-movflags", "+faststart", str(full),
            ], check=True)
            self.assertEqual(probe.verify(full, 4), full.stat().st_size)
            with self.assertRaises(ValueError):
                probe.verify(full, 900)
            for flag in ["-an", "-vn"]:
                subprocess.run(cmd + ["-i", str(full), flag, "-c", "copy", str(sample)], check=True)
                with self.assertRaises(ValueError):
                    probe.verify(sample, 4)
            for data in [b"", b"<html>not a video</html>", full.read_bytes()[:50000]]:
                sample.write_bytes(data)
                with self.assertRaises(ValueError):
                    probe.verify(sample, 4)
