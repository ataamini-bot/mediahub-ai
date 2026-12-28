"""Offline notice regression, no Telegram or external API calls."""
import json
from pathlib import Path
import unittest
from app.utils.download_notice import source_notice


class NoticeTests(unittest.TestCase):
    def test_recognized_music_download_is_not_server_update(self):
        raw = "Sign in to confirm you're not a bot. private-token"
        for language in ("fa", "en"):
            with self.subTest(language=language):
                message = source_notice(raw, language, formatted=True, stage="music_download")
                self.assertIn("آهنگ شناسایی شد" if language == "fa" else "Song identified", message)
                self.assertNotIn("private-token", message)
                self.assertNotIn("به‌روزرسانی" if language == "fa" else "being updated", message)

    def test_normal_download_and_recognition_notice_unchanged(self):
        for stage in ("worker", "metadata", "music"):
            for lang in ("fa", "en"):
                with self.subTest(stage=stage,lang=lang):
                    msg = source_notice("youtube_human_check",lang,stage=stage)
                    self.assertIn("به‌روزرسانی" if lang == "fa" else "being updated",msg)

    def test_new_errors_are_localized(self):
        path = Path(__file__).resolve().parents[1] / "app/media_tool_texts.json"
        values = json.loads(path.read_text())
        for code in ("music_sample_silent","link_source_verification","link_source_denied",
                     "link_source_rate_limited","link_source_no_audio","link_source_missing"):
            entry=values["error_"+code]
            self.assertTrue(entry["fa"] and entry["en"])
            self.assertEqual(entry["fields"],[])


if __name__ == "__main__":
    unittest.main()
