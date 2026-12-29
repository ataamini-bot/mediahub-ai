"""Offline regression: the report uses only current linked job states."""
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone

from app.services.music_delivery_metrics import report_query, summarize


class DeliveryMetricsTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE media_tool_requests (kind TEXT, status TEXT, created_at TEXT,
                download_job_id INTEGER, download_state TEXT);
            CREATE TABLE download_jobs (id INTEGER PRIMARY KEY, source_url TEXT, status TEXT,
                delivered_at TEXT, delivery_started_at TEXT, error_message TEXT);
        """)
        self.now = datetime(2026, 12, 29, tzinfo=timezone.utc)
        self.hosts = {"youtube": ("www.youtube.com", "youtu.be"), "sample_catalog": ("audio.example.invalid",)}

    def insert(self, status=None, *, source="https://www.youtube.com/watch?v=synthetic",
               delivered=False, started=False, error=None, kind="music", recognition="completed",
               age=0, state="created"):
        job = None
        if status:
            job = self.db.execute("INSERT INTO download_jobs(source_url,status,delivered_at,delivery_started_at,error_message) VALUES(?,?,?,?,?)",
                                  (source,status,"time" if delivered else None,"time" if started else None,error)).lastrowid
        self.db.execute("INSERT INTO media_tool_requests VALUES(?,?,?,?,?)",
                        (kind,recognition,(self.now-timedelta(minutes=age)).isoformat(),job,state))

    def result(self):
        sql, params = report_query((self.now-timedelta(minutes=60)).isoformat(), self.hosts)
        return summarize(self.db.execute(sql,params).fetchall())

    def test_denominators_and_stage_separation(self):
        for _ in range(40):
            self.insert("FAILED", error="Sign in to confirm you're not a bot. secret")
        for _ in range(6):
            self.insert("COMPLETED", delivered=True)
        for _ in range(31):
            self.insert()
        report = self.result()
        self.assertEqual(report["recognized_without_job"],31)
        self.assertEqual(report["totals"]["success_percent"],13.0)
        self.assertEqual(report["totals"]["delivery_percent"],100.0)
        self.assertEqual(report["sources"]["youtube"]["human_check"],40)
        self.assertNotIn("secret",str(report))

    def test_waiting_and_unconfirmed_not_failed_downloads(self):
        self.insert("COMPLETED", started=True)
        self.insert("COMPLETED")
        self.insert("PENDING")
        self.insert("CANCELLED")
        self.insert(state="rejected")
        report = self.result()
        self.assertEqual(report["totals"]["success_percent"],100.0)
        self.assertEqual(report["totals"]["unconfirmed"],1)
        self.assertEqual(report["totals"]["not_started"],1)
        self.assertEqual(report["totals"]["delivery_percent"],0.0)
        self.assertEqual(report["rejected_without_job"],1)

    def test_other_networks_and_old_records_excluded(self):
        self.insert("FAILED", kind="portrait")
        self.insert("FAILED", recognition="failed")
        self.insert("FAILED", age=61)
        self.assertEqual(self.result()["totals"]["submitted"],0)
        self.assertIsNone(self.result()["totals"]["success_percent"])

    def test_allowlisted_sources_only(self):
        self.insert("COMPLETED", source="https://audio.example.invalid/synthetic.mp3")
        self.insert("FAILED", source="https://www.youtube.com.secret.invalid/request")
        self.insert("FAILED", source="https://sensitive-token.example.invalid/test")
        report = self.result()
        self.assertEqual(set(report["sources"]),{"sample_catalog","other"})
        self.assertEqual(report["sources"]["other"]["failed"],2)
        self.assertNotIn("sensitive-token",str(report))


if __name__ == "__main__":
    unittest.main()
