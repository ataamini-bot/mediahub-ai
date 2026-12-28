"""Offline SQL and admission backoff checks using synthetic job records."""
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock

from app.services.music_download_backoff import (
    COOLDOWN_SECONDS, cache_only_for_music, is_youtube_source, recent_challenge,
)


class MusicDownloadBackoffTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE media_tool_requests (kind TEXT, created_at TIMESTAMP, download_job_id INTEGER);
            CREATE TABLE download_jobs (id INTEGER PRIMARY KEY, updated_at TIMESTAMP,
                status TEXT, source_url TEXT, error_message TEXT);
        """)

    def insert(self, *, kind="music", status="FAILED", url="https://www.youtube.com/watch?v=synthetic",
               error="youtube_human_check", age=0, linked=True):
        job = self.db.execute("INSERT INTO download_jobs(updated_at,status,source_url,error_message) VALUES(?,?,?,?)",
                              (self.now - timedelta(seconds=age), status, url, error)).lastrowid
        if linked:
            self.db.execute("INSERT INTO media_tool_requests VALUES(?,?,?)",
                            (kind, self.now - timedelta(seconds=age + 20), job))

    def active(self):
        query, params = recent_challenge(self.now)
        return self.db.execute(query, params).fetchone() is not None

    def test_exact_verification_triggers(self):
        self.insert(error="ERROR: Sign in to confirm you’re not a bot.")
        self.assertTrue(self.active())

    def test_worker_code_triggers_on_youtu_be(self):
        self.insert(url="https://youtu.be/synthetic")
        self.assertTrue(self.active())

    def test_old_failure_expires(self):
        self.insert(age=COOLDOWN_SECONDS + 1)
        self.assertFalse(self.active())

    def test_other_failures_and_unrelated_jobs_do_not_trigger(self):
        self.insert(error="HTTP 403 Forbidden")
        self.insert(error="HTTP 429 Too Many Requests")
        self.insert(error="ffmpeg failed")
        self.insert(kind="portrait")
        self.insert(status="COMPLETED")
        self.insert(linked=False)
        self.insert(url="https://www.instagram.com/reel/synthetic/")
        self.insert(url="https://www.youtube.com.example.invalid/watch")
        self.assertFalse(self.active())

    def test_host_validation(self):
        for url in ("https://www.youtube.com/watch?v=synthetic", "https://youtu.be/synthetic"):
            self.assertTrue(is_youtube_source(url))
        for url in ("https://youtube.com.example.invalid/", "https://youtube.com@other.invalid/",
                    "https://user@youtube.com/", "https://youtube.com:444/", "file:///tmp/test"):
            self.assertFalse(is_youtube_source(url))


class AdmissionGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_unrelated_source_does_not_query(self):
        db = SimpleNamespace(execute=AsyncMock())
        self.assertFalse(await cache_only_for_music(db, "https://example.invalid/audio"))
        db.execute.assert_not_awaited()

    async def test_youtube_queries_once_and_reflects_result(self):
        for value in (1, None):
            with self.subTest(value=value), patch.dict(sys.modules, {"sqlalchemy": SimpleNamespace(text=lambda sql: sql)}):
                db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar=lambda: value)))
                self.assertEqual(await cache_only_for_music(db, "https://www.youtube.com/watch?v=synthetic"), value is not None)
                db.execute.assert_awaited_once()


class DownloadEndpointIsolationTests(unittest.IsolatedAsyncioTestCase):
    """Execute the actual endpoint with only its infrastructure stubbed."""
    def endpoint(self, blocked, cache_miss=False):
        import ast
        from pathlib import Path
        from unittest.mock import AsyncMock
        from types import ModuleType

        class AccessError(Exception):
            pass

        class CacheMiss(AccessError):
            pass

        class FormatError(Exception):
            pass

        class HTTPError(Exception):
            def __init__(self, status_code, detail):
                self.status_code, self.detail = status_code, detail

        row = SimpleNamespace(kind="music", status="completed", options={},
                              result={"candidates": [{"url": "https://www.youtube.com/watch?v=synthetic"}]},
                              downloads={}, download_state=None, download_job_id=None)
        db = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())
        create = AsyncMock(side_effect=CacheMiss() if cache_miss else None,
                           return_value=SimpleNamespace(id=12))
        modules = {
            "app.models.download_job": {"DownloadJob": object, "DownloadJobStatus": SimpleNamespace(FAILED="FAILED")},
            "app.schemas.download": {"DownloadResponse": SimpleNamespace(model_validate=lambda job: job)},
            "app.services.download": {"DownloadService": lambda db: SimpleNamespace(create_job=create),
                                      "DownloadFormatError": FormatError},
            "app.services.download_access": {"DownloadAccessError": AccessError},
            "app.services.download_capacity": {"CachedOutputExpired": CacheMiss},
            "app.services.music_download_backoff": {"cache_only_for_music": AsyncMock(return_value=blocked)},
        }
        stubs = {}
        for name, attrs in modules.items():
            module = ModuleType(name)
            module.__dict__.update(attrs)
            stubs[name] = module
        path = Path(__file__).resolve().parents[1] / "app/api/media_tools.py"
        fn = next(node for node in ast.parse(path.read_text()).body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "download_song")
        fn.decorator_list = []
        for arg in fn.args.args:
            arg.annotation = None
        fn.args.defaults = []
        ns = {"owned": AsyncMock(return_value=row), "MediaToolError": RuntimeError,
              "HTTPException": HTTPError, "enforce_media_rate": AsyncMock()}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), str(path), "exec"), ns)
        data = SimpleNamespace(telegram_id=1, candidate=0, output_format="mp3",
                               automatic=False, retry_failed_job_id=None)
        return ns["download_song"], data, db, row, create, stubs, HTTPError

    async def test_blocked_cache_miss_restores_selection(self):
        fn, data, db, row, create, stubs, error = self.endpoint(True, cache_miss=True)
        with patch.dict(sys.modules, stubs), self.assertRaises(error) as caught:
            await fn("test", data, db)
        self.assertEqual(caught.exception.detail, {"code": "youtube_human_check"})
        self.assertEqual(caught.exception.status_code, 503)
        self.assertTrue(create.call_args.kwargs["cache_only"])
        db.rollback.assert_awaited_once()
        self.assertEqual(db.commit.await_count, 2)
        self.assertEqual(row.download_state, "rejected")
        self.assertIsNone(row.download_job_id)
        self.assertEqual(row.status, "completed")
        self.assertEqual(row.downloads["0:mp3"], {"state": "rejected"})

    async def test_cached_hit_keeps_normal_delivery(self):
        fn, data, db, row, create, stubs, _ = self.endpoint(True)
        with patch.dict(sys.modules, stubs):
            result = await fn("test", data, db)
        self.assertTrue(create.call_args.kwargs["cache_only"])
        self.assertEqual(result.id, 12)
        self.assertEqual(row.download_job_id, 12)
        self.assertEqual(row.download_state, "created")
        db.rollback.assert_not_awaited()

    async def test_no_backoff_preserves_existing_service_call(self):
        fn, data, db, row, create, stubs, _ = self.endpoint(False)
        with patch.dict(sys.modules, stubs):
            await fn("test", data, db)
        self.assertNotIn("cache_only", create.call_args.kwargs)
        self.assertEqual(row.download_job_id, 12)


if __name__ == "__main__":
    unittest.main()
