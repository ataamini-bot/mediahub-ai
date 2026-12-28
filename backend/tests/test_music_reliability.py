"""Offline regression tests; actual local FFmpeg, synthetic PCM, no upstream calls."""
import io
import tempfile
import unittest
import wave
from array import array
from pathlib import Path
from unittest.mock import patch

from app.services import media_tool_shazam as shazam
from app.services.media_tool_providers import ToolError
from app.services.media_tool_diagnostics import link_failure_exit, LINK_FAILURE_EXIT


def wav_file(path, amplitudes):
    with wave.open(str(path), "wb") as target:
        target.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        for amplitude in amplitudes:
            # Alternating synthetic signal, no existing music.
            target.writeframes(array("h", [amplitude, -amplitude] * 8000).tobytes() * 12)


class MusicReliabilityTests(unittest.TestCase):
    def exercise(self, amplitudes, results, expected, attempted):
        calls = []
        response = iter(results)
        async def mock_recognizer(content):
            with wave.open(io.BytesIO(content), "rb") as audio:
                calls.append(abs(int.from_bytes(audio.readframes(1), "little", signed=True)))
            item = next(response)
            if isinstance(item, Exception):
                raise item
            return item
        with tempfile.TemporaryDirectory() as root:
            file = Path(root) / "uploaded.wav"
            wav_file(file, amplitudes)
            with patch.object(shazam, "recognize_sample", mock_recognizer):
                if isinstance(expected, str):
                    with self.assertRaisesRegex(ToolError, "^"+expected+"$"):
                        shazam.recognize_shazam(file)
                else:
                    self.assertEqual(shazam.recognize_shazam(file), expected)
            self.assertTrue(file.exists())
            self.assertFalse((file.parent / "sample.wav").exists())
            self.assertEqual(calls, attempted)

    def test_silence_never_calls_provider(self):
        self.exercise([0, 4, 16], [], "music_sample_silent", [])

    def test_silent_intro_skipped_without_repeating_active_window(self):
        match = {"matches":[{}], "track":{"title":"Synthetic title","subtitle":"Synthetic artist"}}
        identity = {"title":"Synthetic title","artist":"Synthetic artist","album":"","duration":None}
        self.exercise([0, 1000, 2000], [match], identity, [1000])

    def test_quiet_but_non_silent_is_not_discarded(self):
        self.exercise([17, 0, 0], [{"matches":[]}], "music_not_found", [17])

    def test_three_active_windows_no_extra_calls(self):
        self.exercise([1000,2000,3000], [{"matches":[]}] * 3, "music_not_found", [1000,2000,3000])

    def test_provider_error_stops_immediately(self):
        self.exercise([0,1000,2000], [ToolError("provider_rate_limited")], "provider_rate_limited", [1000])

    def test_short_clip_one_window(self):
        self.exercise([1000], [{"matches":[]}], "music_not_found", [1000])

    def test_link_diagnostics_fixed_codes(self):
        cases = [
            ("Sign in to confirm you’re not a bot. secret",79),
            ("HTTP Error 403: Forbidden",80),
            ("HTTP status code 401",80),
            ("HTTP Error 429: Too Many Requests",81),
            ("No audio stream",82),
            ("HTTP Error 404",83),
            ("media no longer available",83),
            ("private video",80),
            ("https://example.invalid/403?token=private",1),
            ("unrecognized failure",1)]
        for message, code in cases:
            with self.subTest(message=message):
                self.assertEqual(link_failure_exit(RuntimeError(message)),code)
                if code != 1:
                    self.assertIn(code, LINK_FAILURE_EXIT)


if __name__ == "__main__":
    unittest.main()
