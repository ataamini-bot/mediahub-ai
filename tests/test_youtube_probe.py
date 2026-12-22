"""Offline regression tests. Run python3 -m unittest discover -s tests -p test_youtube_probe.py."""
import contextlib
import json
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
            ("No matching formats found", "NO_COMPATIBLE_PAIR"),
            ("NO_FORMAT_18", "NO_FORMAT_18"),
            ("Server returned 403", "HTTP_403"),
            ("Server returned 429", "HTTP_429"),
            ("Stream protection attestation rejected", "VERIFICATION_REQUIRED"),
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


    @patch.object(probe.shutil, "which", return_value="/usr/bin/docker")
    @patch.object(probe, "backend", return_value=("image", "test_mediahub"))
    @patch.object(Path, "read_text", return_value="MemAvailable: 999999 kB")
    @patch.object(probe, "isolated", return_value=("CHECK=OK", "OK"))
    def test_select_one_engine(self, run, *_):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(probe.live(("youtube.js",)), 0)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], "youtube.js")
        self.assertIn("TESTED=1/1 VERIFIED=youtube.js", out.getvalue())

    def test_only_numeric_diagnostics_and_selected_format(self):
        log = ("MH:INFO\nMH:DOWNLOAD\nMH:MUXED=0 VIDEO_ONLY=3 AUDIO_ONLY=1 DIRECT=0 SABR=1 MANIFEST=0\n"
               "MH:MODE=SABR HEIGHT=240 ITAGS=133+140\n"
               "MH:MODE=PAIR HEIGHT=144 ITAGS=160+140?token=secret\n"
               "MH:ERROR=VERIFICATION_REQUIRED\n")
        parsed, status = probe.result(process(log, 1))
        self.assertEqual(status, "VERIFICATION_REQUIRED")
        self.assertIn("HEIGHT=240 ITAGS=133+140", parsed)
        self.assertIn("SABR=1", parsed)
        self.assertNotIn("secret", parsed)
        self.assertNotIn("CHECK=OK", parsed)

    def test_must_have_both_input_files(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "combined.mp4"
            Path(str(out) + ".video").write_bytes(b"only video")
            with self.assertRaisesRegex(ValueError, "SHORT_READ"):
                probe.mux(out)

    def test_sabr_diagnostics_are_redacted_and_distinct(self):
        for state in ("PENDING", "REQUIRED", "UNKNOWN"):
            tag = f"SABR_STATUS={state} PENDING_SEEN=1"
            log = f"MH:INFO\nMH:DOWNLOAD\nMH:{tag}\nMH:{tag} token=secret\n"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                probe.js_progress(log)
            self.assertNotIn("secret", out.getvalue())
            summary, code = probe.result(process(out.getvalue() + f"MH:ERROR=VERIFICATION_{state}\n", 1))
            self.assertEqual(code, "VERIFICATION_" + state)
            self.assertIn(tag, summary)
            self.assertIn("CHECK=SKIP", summary)
        self.assertEqual(probe.reason("Stream protection attestation pending"), "VERIFICATION_PENDING")


@unittest.skipUnless(shutil.which("node"), "requires Node for the offline stream state tests")
class SabrStatusTests(unittest.TestCase):
    def observe(self, updates, outcome="end"):
        start = probe.YTJS.index("async function observeSabr(")
        end = probe.YTJS.index("async function saveSabr(", start)
        source = probe.YTJS[start:end] + """
const [updates, outcome] = JSON.parse(process.argv[1]);
let callback, reads = 0, aborts = 0, result = "COMPLETE";
const stream = {
  on(event, handler) {
    if (event !== "streamProtectionStatusUpdate") throw Error("wrong listener");
    callback = handler;
  },
  async abort() { aborts++; }
};
try {
  await observeSabr(stream, async () => {
    reads++;
    for (const status of updates) {
      await Promise.resolve();
      callback({status});
    }
    if (outcome === "hang") await new Promise(() => {});
    if (outcome === "http") throw Error("HTTP 429");
  }, 20);
} catch (e) { result = e.message; }
console.log(JSON.stringify({reads, aborts, result}));
"""
        output = subprocess.check_output([
            "node", "--input-type=module", "-e", source, json.dumps([updates, outcome])
        ], timeout=4, text=True)
        status, summary = output.splitlines()
        data = json.loads(summary)
        self.assertEqual(data["reads"], 1)
        self.assertEqual(data["aborts"], int(data["result"] != "COMPLETE"))
        self.assertTrue(probe.SABR_STATUS.fullmatch(status[3:]))
        return status[3:], data["result"]

    def test_pending_can_resolve_on_the_same_stream(self):
        self.assertEqual(self.observe([2, 2, 1]), ("SABR_STATUS=OK PENDING_SEEN=1", "COMPLETE"))

    def test_explicit_refusal_is_terminal(self):
        for updates in ([3], [2, 3], [2, 1, 3, 1]):
            status, result = self.observe(updates, "hang")
            self.assertIn("SABR_STATUS=REQUIRED", status)
            self.assertEqual(result, "VERIFICATION_REQUIRED")

    def test_pending_at_eof_or_deadline_is_never_success(self):
        for mode in ("end", "hang"):
            self.assertEqual(self.observe([2, 2], mode),
                             ("SABR_STATUS=PENDING PENDING_SEEN=1", "VERIFICATION_PENDING"))

    def test_unrelated_transport_error_remains_visible(self):
        self.assertEqual(self.observe([2], "http")[1], "HTTP 429")

    def test_unrecognized_status_stops_without_a_retry(self):
        self.assertEqual(self.observe([99]), ("SABR_STATUS=UNKNOWN PENDING_SEEN=0", "VERIFICATION_UNKNOWN"))

    def test_no_event_and_explicit_ok_are_distinct(self):
        self.assertEqual(self.observe([]), ("SABR_STATUS=UNREPORTED PENDING_SEEN=0", "COMPLETE"))
        self.assertEqual(self.observe([1]), ("SABR_STATUS=OK PENDING_SEEN=0", "COMPLETE"))


@unittest.skipUnless(shutil.which("node"), "requires Node for offline JS selection")
class SelectionTests(unittest.TestCase):
    # Run the actual selector without loading any npm modules or contacting YouTube.
    def select(self, streams):
        start = probe.YTJS.index("function pick(")
        end = probe.YTJS.index("let bytes = 0;", start)
        source = "const limit = 1000;\n" + probe.YTJS[start:end] + """
try {
  const {mode, v, a} = pick(JSON.parse(process.argv[1]));
  console.log([mode, v.itag, a?.itag].filter(Boolean).join(" "));
} catch (e) { console.log(e.message); }
"""
        return subprocess.check_output(
            ["node", "-e", source, json.dumps(streams)], text=True, timeout=5
        ).splitlines()[-1]

    video = dict(itag=134, height=360, has_video=True, mime_type='video/mp4', content_length=500)
    audio = dict(itag=140, has_audio=True, mime_type='audio/mp4', content_length=150)
    one = dict(video, itag=22, height=720, has_audio=True, url="fixture")

    def test_non_18_muxed(self):
        self.assertEqual(self.select({"formats": [self.one]}), "MUXED 22")

    def test_pair_without_muxed_and_size_fallback(self):
        tracks = [dict(self.video, url="fixture"), dict(self.audio, url="fixture")]
        self.assertEqual(self.select({"adaptive_formats": tracks}), "PAIR 134 140")
        tracks[0]["content_length"] = 900
        self.assertEqual(self.select({"adaptive_formats": tracks}), "SIZE_LIMIT")
        tracks.append(dict(self.video, itag=133, height=240, url="fixture"))
        self.assertEqual(self.select({"adaptive_formats": tracks}), "PAIR 133 140")

    def test_sabr_requires_explicit_stream_url(self):
        data = {"adaptive_formats": [self.video, self.audio]}
        self.assertEqual(self.select(data), "NO_STREAM_URL")
        data["server_abr_streaming_url"] = "fixture"
        self.assertEqual(self.select(data), "SABR 134 140")
        data["adaptive_formats"] = [dict(track, url="fixture") for track in (self.video, self.audio)]
        self.assertEqual(self.select(data), "PAIR 134 140")

    def test_no_protected_incompatible_or_incomplete_fallback(self):
        for data, expected in [
            ({"formats": [dict(self.one, drm_families=["restricted"])]}, "PROTECTED_MEDIA"),
            ({"adaptive_formats": [dict(self.audio, url="fixture")]}, "NO_COMPATIBLE_PAIR"),
            ({"formats": [dict(self.one, height=2160)]}, "NO_COMPATIBLE_PAIR"),
            ({"hls_manifest_url": "fixture"}, "MANIFEST_ONLY"),
            ({}, "NO_STREAMS"),
        ]:
            with self.subTest(expected=expected):
                self.assertEqual(self.select(data), expected)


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

    def test_join_separate_tracks_and_check_actual_selected_height(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "test.mp4"
            cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i"]
            subprocess.run(cmd + ["testsrc2=size=426x240:rate=15", "-t", "4", "-c:v",
                                   "mpeg4", "-threads", "1", "-f", "mp4", str(out) + ".video"], check=True)
            subprocess.run(cmd + ["sine=frequency=350:sample_rate=44100", "-t", "4", "-c:a",
                                   "aac", "-f", "mp4", str(out) + ".audio"], check=True)
            probe.mux(out)
            self.assertEqual(probe.verify(out, 4, 240), out.stat().st_size)
            with self.assertRaises(ValueError):
                probe.verify(out, 4, 360)
