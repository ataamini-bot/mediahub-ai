"""Distributed anti-spam; no real media, providers, or financial state."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import redis
from fastapi import HTTPException

from app.services import media_spam as spam
from app.services.managed_settings import MANAGED_SETTINGS, MUSIC_CAPACITY_KEYS, validate_managed_setting


@pytest.fixture
def config(monkeypatch):
    cfg = {key: item.default for key,item in MANAGED_SETTINGS.items() if key.startswith("downloads.spam_")}
    monkeypatch.setattr(spam, "configuration", lambda: cfg)
    return cfg


@pytest.fixture
def live(monkeypatch, config):
    if os.getenv("RUN_REDIS_INTEGRATION") != "1":
        pytest.skip("Requires isolated Redis")
    prefix = "mediahub:test-spam:" + uuid4().hex + ":"
    monkeypatch.setattr(spam, "PREFIX", prefix)
    with spam.storage() as client:
        assert client.ping()
        try:
            yield client
        finally:
            keys = list(client.scan_iter(prefix + "*"))
            if keys:
                client.delete(*keys)


@pytest.mark.parametrize("scope,default", [("metadata",20),("download",12),("music",8)])
def test_settings(scope, default):
    key = "downloads.spam_" + scope + "_per_minute"
    assert key in MUSIC_CAPACITY_KEYS
    assert MANAGED_SETTINGS[key].default == default
    assert validate_managed_setting(key, 0) == 0
    assert validate_managed_setting(key, 120) == 120
    for bad in (-1, 121, True):
        with pytest.raises(ValueError):
            validate_managed_setting(key, bad)


def test_disabled_and_missing_identity_do_not_touch_redis(monkeypatch,config):
    config["downloads.spam_music_per_minute"] = 0
    monkeypatch.setattr(spam, "storage", lambda: pytest.fail("No Redis needed"))
    assert spam.retry_after("music", 5) == 0
    assert spam.retry_after("metadata", None) == 0


def test_outage_keeps_existing_checks_in_control(monkeypatch,config):
    monkeypatch.setattr(spam, "storage", Mock(side_effect=redis.ConnectionError("synthetic")))
    assert spam.retry_after("music", 5) == 0
    assert spam.stats() == {"available": False}


def test_parallel_requests_atomic_and_isolated(live):
    with ThreadPoolExecutor(max_workers=24) as pool:
        result = list(pool.map(lambda _:spam.retry_after("music", 42), range(200)))
    assert result.count(0) == 8
    assert all(1 <= wait <= 60 for wait in result if wait)
    assert spam.stats() == {"music":192,"metadata":0,"download":0}
    assert spam.retry_after("music", 43) == 0
    assert spam.retry_after("metadata", 42) == 0
    assert spam.retry_after("download", 42) == 0
    assert live.zcard(spam._key("music", 42)) == 8
    assert 0 < live.pttl(spam._key("music", 42)) <= 61000
    assert live.ttl(spam._stats_key()) <= 259200


def test_expired_entries_and_denial_does_not_extend_window(live, config):
    config["downloads.spam_music_per_minute"] = 1
    key = spam._key("music", 70)
    seconds, micros = live.time()
    now = seconds*1000 + micros//1000
    live.zadd(key, {"old":now-60001, "recent":now-59000})
    live.pexpire(key,1500)
    assert spam.retry_after("music", 70) in (1, 2)
    assert 0 < live.pttl(key) <= 1500
    assert live.zrange(key,0,-1) == ["recent"]
    live.zadd(key, {"recent":now-61000})
    assert spam.retry_after("music", 70) == 0
    assert live.zcard(key) == 1


@pytest.mark.asyncio
async def test_http_response(monkeypatch):
    monkeypatch.setattr(spam,"retry_after",lambda *_:17)
    with pytest.raises(HTTPException) as raised:
        await spam.enforce("download", 42)
    assert raised.value.status_code == 429
    assert raised.value.headers == {"Retry-After":"17"}
    assert raised.value.detail == {"code":"media_rate_limited","retry_after":17}


@pytest.mark.asyncio
async def test_rejection_precedes_expensive_work(monkeypatch):
    from app.api import downloads, media_tools
    from app.schemas.download import DownloadCreate
    monkeypatch.setattr(spam,"retry_after",lambda *_:10)
    create = Mock(side_effect=AssertionError("Must not instantiate downloader"))
    metadata = Mock(side_effect=AssertionError("Must not fetch"))
    submit = AsyncMock(side_effect=AssertionError("Must not create a request"))
    monkeypatch.setattr(downloads,"DownloadService",create)
    monkeypatch.setattr(downloads,"bounded_media_info",metadata)
    monkeypatch.setattr(media_tools,"submit",submit)
    with pytest.raises(HTTPException) as raised:
        await downloads.create_download(DownloadCreate(telegram_id=42,source_url="https://example.invalid/video"),db=None)
    assert raised.value.status_code == 429
    with pytest.raises(HTTPException) as raised:
        await downloads.get_media_info("https://example.invalid/video",telegram_id=42,db=None)
    assert raised.value.status_code == 429
    with pytest.raises(HTTPException) as raised:
        await media_tools.start(media_tools.ToolSubmit(telegram_id=42,request_id=uuid4(),kind="music"),db=None)
    assert raised.value.status_code == 429
    row=SimpleNamespace(kind="music",status="completed",downloads={},download_state=None,
                        result={"candidates":[{"url":"https://example.invalid/audio"}]})
    db=SimpleNamespace(commit=AsyncMock())
    monkeypatch.setattr(media_tools,"owned",AsyncMock(return_value=row))
    with pytest.raises(HTTPException) as raised:
        await media_tools.download_song(uuid4(),media_tools.SongDownload(telegram_id=42,candidate=0,output_format="mp3"),db)
    assert raised.value.status_code == 429
    assert not row.downloads and row.download_state is None
    db.commit.assert_not_awaited()


def test_50000_attempts_model(live, monkeypatch):
    if os.getenv("RUN_SPAM_STRESS") != "1":
        pytest.skip("Opt-in Redis stress test")
    # Use the same Lua and actual Redis server, with shared connections to
    # isolate admission performance from per-request socket setup.
    monkeypatch.setattr(spam,"storage",lambda: nullcontext(live))
    started = time.monotonic()
    def user(i):
        return sum(spam.retry_after("music", i+1000) == 0 for _ in range(50))
    with ThreadPoolExecutor(max_workers=24) as pool:
        counts = list(pool.map(user, range(1000)))
    elapsed = time.monotonic()-started
    assert counts == [8]*1000
    assert spam.stats()["music"] == 42000
    print(f"SPAM_STRESS attempts=50000 admitted=8000 denied=42000 seconds={elapsed:.2f} attempts_per_second={50000/elapsed:.1f}")


def test_report_displays_aggregate_without_identifiers():
    from app.monitoring.capacity_report import format_report
    from tests.test_capacity_monitoring import sample
    row=sample()
    row["anti_spam_utc_today"]={"metadata":10,"download":20,"music":30}
    assert "لینک 10 | دانلود 20 | موزیک 30" in format_report({}, {}, row)
