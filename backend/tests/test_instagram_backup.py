"""Synthetic Bright Data responses and MP4s; no paid or public-network calls."""
import copy
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from app.services import instagram_backup as backup, instagram_mp4 as mp4, instagram_metadata as cache
from app.services import instagram_access as guard
from app.services.download import DownloadService
from app.workers.tasks import download as worker
from tests.test_instagram_metadata import memory, runtime, media_bytes, URL, CDN


@pytest.fixture
def provider(monkeypatch, media_bytes):
    state = SimpleNamespace(calls=[], polls=0, status="ready", trigger_error=False, cdn_status=206,
        row={"url": URL, "shortcode": "PublicTest", "video_url": CDN+"1080.mp4", "description": "Public title"},
        snapshot=None, reservations=0, records=[], first=None)
    def handle(request):
        state.calls.append(request)
        if request.url.host == "api.brightdata.com":
            assert request.headers["authorization"] == "Bearer private-test-key"
            if request.method == "POST":
                assert request.url.params["dataset_id"] == backup.DATASET
                assert json.loads(request.content) == [{"url": URL}]
                if state.trigger_error:
                    raise httpx.ReadTimeout("sensitive upstream message")
                return httpx.Response(200, json={"snapshot_id": "sd_test"})
            if "/progress/" in str(request.url):
                state.polls += 1
                return httpx.Response(200, json={"status": state.status})
            return httpx.Response(200, json=[state.row])
        assert "authorization" not in request.headers and "cookie" not in request.headers
        data = media_bytes[str(request.url)]
        start, end = map(int, request.headers["range"][6:].split("-"))
        return httpx.Response(state.cdn_status,
            headers={"Content-Range": f"bytes {start}-{end}/{len(data)}"}, content=data[start:end+1])
    def client():
        return httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=False)
    def reserve(url):
        state.reservations += 1
        if state.reservations == 1:
            return 1, None, "private-test-key", True
        return 1, state.snapshot, "private-test-key", False
    def record(request_id, **values):
        state.records.append(values)
        if "snapshot_id" in values:
            state.snapshot = values["snapshot_id"]
        if values.get("first_result_at") and state.first is None:
            state.first = values["first_result_at"]
        return state.first
    monkeypatch.setattr(backup, "client", client)
    monkeypatch.setattr(mp4, "client", client)
    monkeypatch.setattr(backup, "reserve", reserve)
    monkeypatch.setattr(backup, "record", record)
    monkeypatch.setattr(backup, "media_access", Mock())
    monkeypatch.setattr(cache, "remember", Mock(return_value=True))
    monkeypatch.setattr(cache, "_ttl", lambda: 120)
    return state


def test_real_mp4_ranges_and_single_trigger(provider):
    info = backup.metadata(URL + "?tracking=test")
    form = info["formats"][0]
    assert (form["width"], form["height"]) == (1920, 1080)
    assert 1.9 <= info["duration"] <= 2.1
    assert info["__mediahub_provider"] == "brightdata"
    info2 = backup.metadata(URL)
    assert info2["__mediahub_origin_time"] == info["__mediahub_origin_time"]
    assert sum(r.method == "POST" for r in provider.calls) == 1


def test_pending_resumes_snapshot_without_new_post(provider, monkeypatch):
    now = [0]
    def sleep(seconds):
        now[0] += seconds
    monkeypatch.setattr(backup, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep, time=lambda: 0))
    provider.status = "running"
    with pytest.raises(backup.BackupError, match="backup_pending"):
        backup.metadata(URL)
    provider.status = "ready"
    backup.metadata(URL)
    assert sum(r.method == "POST" for r in provider.calls) == 1


def test_unknown_post_outcome_never_retriggers_or_leaks_error(provider):
    provider.trigger_error = True
    with pytest.raises(backup.BackupError, match="backup_unavailable") as error:
        backup.metadata(URL)
    assert "sensitive" not in str(error.value)
    with pytest.raises(backup.BackupError, match="backup_pending"):
        backup.metadata(URL)
    assert len(provider.calls) == 1


@pytest.mark.parametrize("changes", [{"url": URL.replace("PublicTest", "Different")},
    {"video_url": "https://127.0.0.1/private"}, {"video_url": "https://example.com/file.mp4"},
    {"shortcode": "OtherPost"}, {"is_private": True}, {"error": "private"}])
def test_untrusted_result_cannot_reach_media_network(provider, changes):
    provider.row.update(changes)
    with pytest.raises(backup.BackupError):
        backup.metadata(URL)
    assert all(r.url.host == "api.brightdata.com" for r in provider.calls)
    assert {"status": "failed"} in provider.records


def test_ignored_range_is_rejected_without_full_media(provider):
    provider.cdn_status = 200
    with pytest.raises(backup.BackupError):
        backup.metadata(URL)


def test_unsafe_redirect_never_receives_authorization(monkeypatch):
    calls = []
    def redirect(request):
        calls.append(request)
        return httpx.Response(302, headers={"location": "https://attacker.invalid/"})
    with httpx.Client(transport=httpx.MockTransport(redirect), follow_redirects=False) as http:
        with pytest.raises(backup.BackupError):
            backup.request_json(http, "POST", "/trigger", "private", json=[])
    assert len(calls) == 1


@pytest.mark.parametrize("url", ["https://instagram.com/p/PublicTest/", "https://instagram.com/stories/user/1/",
    "https://instagram.com.evil.invalid/reel/PublicTest/", "https://user:pass@instagram.com/reel/PublicTest/",
    "https://instagram.com:444/reel/PublicTest/", "http://127.0.0.1/reel/PublicTest/", None])
def test_only_individual_public_reel_paths_are_eligible(url):
    assert backup.canonical(url) is None


def test_real_worker_uses_cached_backup_during_direct_cooldown(runtime, memory, monkeypatch, tmp_path):
    raw = copy.deepcopy(runtime.raw)
    raw["__mediahub_provider"] = "brightdata"
    raw["formats"] = raw["formats"][:2]
    assert cache.remember(URL, raw)
    memory.cooldown = memory.now + 900
    monkeypatch.setattr(backup, "media_access", lambda *_: None)
    monkeypatch.setattr(backup, "metadata", lambda _: pytest.fail("Backup was requested twice"))
    menu = DownloadService.get_media_info(URL)
    assert menu["formats"] and not runtime.extractions
    assert worker.download_task.run(15) == "Download job 15 completed"
    assert runtime.transfers == [CDN+"1080.mp4"] and not runtime.extractions
    assert (tmp_path/"15.mp4").is_file()
    assert memory.writes == 1


def test_direct_metadata_429_switches_only_once_and_preserves_cooldown(runtime, memory, monkeypatch):
    # A previously rejected direct metadata route is sufficient to activate fallback.
    memory.cooldown = memory.now + 900
    monkeypatch.setattr(backup, "configured", lambda _: True)
    monkeypatch.setattr(backup, "media_access", lambda *_: None)
    raw = {**copy.deepcopy(runtime.raw), "__mediahub_provider": "brightdata"}
    fetch = Mock(return_value=raw)
    monkeypatch.setattr(backup, "metadata", fetch)
    info = DownloadService.get_media_info(URL)
    assert info["formats"] and not runtime.extractions
    assert guard.remaining_seconds() == 900
    fetch.assert_called_once_with(URL)


def test_expired_snapshot_does_not_refresh_cache_age(provider, monkeypatch):
    provider.first = datetime(2000, 1, 1, tzinfo=timezone.utc)
    with pytest.raises(backup.BackupError):
        backup.metadata(URL)
    cache.remember.assert_not_called()


def test_disabling_metadata_storage_still_allows_snapshot_delivery(provider, monkeypatch):
    monkeypatch.setattr(cache, "_ttl", lambda: 0)
    assert backup.metadata(URL)["formats"]
    assert backup.metadata(URL)["formats"]
    assert sum(r.method == "POST" for r in provider.calls) == 1


def test_cdn_429_stops_worker_without_new_vendor_trigger(runtime, memory, monkeypatch, tmp_path):
    raw = {**copy.deepcopy(runtime.raw), "__mediahub_provider": "brightdata"}
    assert cache.remember(URL, raw)
    memory.cooldown = memory.now + 900
    paused = []
    def media_access(seconds=None):
        if seconds:
            paused.append(seconds)
            raise backup.BackupError()
    monkeypatch.setattr(backup, "media_access", media_access)
    monkeypatch.setattr(backup, "metadata", lambda _: pytest.fail("A CDN rejection must not trigger the vendor"))
    runtime.fail = True
    with pytest.raises(backup.BackupError):
        worker.download_task.run(15)
    assert len(paused) == 1 and paused[0] >= 120
    assert len(runtime.transfers) == 1 and not runtime.extractions
    runtime.failed.assert_called_once()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("code,expected", [(76, "instagram_backup_pending"),
    (77, "instagram_backup_limit"), (78, "instagram_backup_unavailable")])
def test_music_child_preserves_typed_backup_failures(monkeypatch, tmp_path, code, expected):
    from app.services import media_tool_links as links
    from app.services.media_tool_providers import ToolError
    monkeypatch.setattr(links, "check_instagram_access", lambda _: None)
    monkeypatch.setattr(links.subprocess, "Popen", lambda *_args, **_kwargs: SimpleNamespace(wait=lambda **_: code))
    with pytest.raises(ToolError) as error:
        links.fetch_music_link(URL, tmp_path/"sample.mp4")
    assert error.value.code == expected
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("key,value,sensitive", [("config", {"enabled":"yes"}, False),
    ("config", {"daily_limit":501}, False), ("config", {"monthly_limit":5001}, False),
    ("config", {"daily_limit":-1}, False), ("token", "private", False),
    ("token", "bad\nkey", True)])
def test_settings_cannot_bypass_validation(key, value, sensitive):
    from app.services.instagram_backup_config import validate, PREFIX
    with pytest.raises(ValueError):
        validate(PREFIX+key, value, sensitive, "sources")


def test_panel_timers_report_absent_key_and_do_not_confuse_outage_with_zero(monkeypatch):
    from unittest.mock import MagicMock
    import redis
    from app.api.instagram_backup import _shared_waits
    from app.services import source_capacity
    store = MagicMock()
    pipe = store.return_value.__enter__.return_value.pipeline.return_value.__enter__.return_value
    pipe.ttl.return_value = pipe
    pipe.execute.return_value = [355, -2]
    monkeypatch.setattr(source_capacity, "storage", store)
    assert _shared_waits() == {"direct": 355, "media": 0}
    assert pipe.ttl.call_count == 2
    pipe.execute.side_effect = redis.ConnectionError("offline")
    assert _shared_waits() is None
