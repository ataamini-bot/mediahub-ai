import os
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor

import pytest
import redis

from app.services import music_recognition_cache as cache
from app.services import source_capacity
from app.workers.launcher import commands, guarded_music_processes


@pytest.fixture
def isolated_cache(monkeypatch):
    if os.getenv("RUN_REDIS_INTEGRATION") != "1":
        pytest.skip("Redis integration is opt-in")
    prefix = "mediahub:test-music:" + uuid4().hex + ":"
    monkeypatch.setattr(cache, "PREFIX", prefix)
    config = {"downloads.metadata_seconds": 120,
              "downloads.music_public_cache_seconds": 86400,
              "downloads.music_cache_entries": 128}
    monkeypatch.setattr(cache, "configuration", lambda: config)
    monkeypatch.setattr(cache, "public_verified", lambda url: "instagram.com" in url)
    with source_capacity.storage() as client:
        assert client.ping()
        yield client, config
        keys = list(client.scan_iter(prefix + "*"))
        if keys:
            client.delete(*keys)


def test_metadata_ttl_scope_and_no_raw_media(isolated_cache, tmp_path):
    client, config = isolated_cache
    public = cache.link_key("https://instagram.com/reel/SyntheticPost/", "shazamio", 12)
    assert public == cache.link_key("https://instagram.com/reel/SyntheticPost/", "shazamio", 99)
    assert cache.link_key("https://instagram.com/reel/SyntheticPost/", "audd", 12) is None
    private = cache.link_key("https://youtube.com/watch?v=AAAAAAAAAAA", "shazamio", 12)
    assert private != cache.link_key("https://youtube.com/watch?v=AAAAAAAAAAA", "shazamio", 99)
    sample = tmp_path / "synthetic-input"
    sample.write_bytes(b"not a real media file")
    upload = cache.upload_key(sample, "shazamio", 12)
    assert upload == cache.upload_key(sample, "shazamio", 12)
    assert upload != cache.upload_key(sample, "shazamio", 99)
    symlink = tmp_path / "symlink"
    symlink.symlink_to(sample)
    assert cache.upload_key(symlink, "shazamio", 12) is None
    value = {"title": "Synthetic title", "artist": "Synthetic artist", "recognition_provider": "shazamio",
             "recognition_key": "123", "candidates": [{"url": "https://example.invalid"}],
             "preview": {"telegram_file_id": "private"}, "raw_audio": "never stored"}
    for key in (public, private, upload):
        cache.save(key, value)
        result = cache.read(key)
        assert result["title"] == "Synthetic title"
        assert set(result) == {"title", "artist", "album", "duration", "recognition_key", "recognition_provider"}
    assert 86390 <= client.ttl(cache.PREFIX + public[0]) <= 86400
    assert 110 <= client.ttl(cache.PREFIX + private[0]) <= 120
    assert 110 <= client.ttl(cache.PREFIX + upload[0]) <= 120
    config["downloads.music_public_cache_seconds"] = 0
    assert cache.link_key("https://instagram.com/reel/SyntheticPost/", "shazamio", 12) is None


def test_bounded_concurrent_cache_and_counters(isolated_cache):
    client, _ = isolated_cache
    def write(i):
        key = (f"synthetic-{i:04d}", True)
        cache.save(key, {"title": f"Test {i}", "artist": "Test artist"})
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, range(256)))
    assert client.zcard(cache.PREFIX + "index") == 128
    assert len(list(client.scan_iter(cache.PREFIX + "synthetic-*"))) == 128
    cache.record("link_hit")
    cache.record("identity_hit")
    cache.record("recognition_attempt")
    assert cache.stats() == {"entries": 128, "link_hit": 1, "identity_hit": 1, "recognition_attempt": 1}


def test_cache_outage_falls_back_without_faking_a_match(monkeypatch):
    monkeypatch.setattr(cache, "configuration", lambda: {"downloads.metadata_seconds": 120,
        "downloads.music_public_cache_seconds": 86400, "downloads.music_cache_entries": 128})
    monkeypatch.setattr(cache, "storage", lambda: (_ for _ in ()).throw(redis.ConnectionError("test")))
    assert cache.read(("test", True)) is None
    cache.save(("test", True), {"title": "a", "artist": "b"})
    cache.record("identity_hit")
    assert cache.stats() == {"available": False}


def test_guard_preserves_existing_small_server_and_download_pool():
    assert guarded_music_processes(24, 927, 2) == 1
    assert guarded_music_processes(24, 0, 2) == 1
    assert guarded_music_processes(8, 4096, 2) == 8
    download, music = commands(2, 4)
    assert "--queues=downloads" in download and "--concurrency=2" in download
    assert "--queues=music,celery" in music and "--concurrency=4" in music
    assert "--max-memory-per-child=524288" in music
    from app.workers.celery_app import celery_app
    assert celery_app.conf.task_routes["media_tools.run"]["queue"] == "music"
    assert celery_app.conf.task_routes["mediahub.download"]["queue"] == "downloads"


def test_music_queue_reserves_shared_download_capacity():
    from app.services.media_tools import music_queue_capacity
    assert music_queue_capacity(200, 40) == 40
    assert music_queue_capacity(200, 5000) == 100
    assert music_queue_capacity(5, 40) == 2


@pytest.mark.asyncio
async def test_virtual_music_defaults_and_create_only_version(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from app.api import admin
    from app.services.application_settings import ApplicationSettingsService, SettingConflict
    from app.services.managed_settings import MUSIC_CAPACITY_KEYS
    from app.schemas.admin import ApplicationSettingUpdate
    from app.models.app_setting import ApplicationSetting
    monkeypatch.setattr(admin.AdminAccessService, "require_permission", AsyncMock())
    monkeypatch.setattr(ApplicationSettingsService, "list_settings", AsyncMock(return_value=[]))
    rows = await admin.list_application_settings(actor_telegram_id=1, category="downloads", db=MagicMock())
    assert {row.key for row in rows} == MUSIC_CAPACITY_KEYS
    assert all(row.version == 0 and not row.is_sensitive for row in rows)
    payload = ApplicationSettingUpdate(actor_telegram_id=1, category="downloads", value=2, expected_version=0)
    assert payload.expected_version == 0
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock())
    session.flush = AsyncMock()
    session.execute.return_value.scalar_one_or_none.return_value = None
    service = ApplicationSettingsService(session)
    args = dict(key="downloads.music_worker_processes", category="downloads", value=2, is_sensitive=False,
                actor_user_id=1, actor_telegram_id=1, expected_version=0)
    row = await service.set_value(**args)
    assert row.version == 1 and row.value_json == 2
    session.execute.return_value.scalar_one_or_none.return_value = ApplicationSetting(key=args["key"], category="downloads", version=1)
    with pytest.raises(SettingConflict):
        await service.set_value(**args)
    with pytest.raises(SettingConflict):
        await service.set_value(**{**args, "key": "downloads.worker_processes"})


@pytest.mark.asyncio
async def test_music_virtual_default_write_in_disposable_postgres():
    if os.getenv("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("Disposable PostgreSQL integration is opt-in")
    from sqlalchemy import delete
    from app.core.config import settings
    from app.db.session import AsyncSessionLocal, engine
    from app.models.user import User, UserStatus
    from app.models.app_setting import ApplicationSetting
    from app.services.application_settings import ApplicationSettingsService, SettingConflict
    assert settings.app_env == "test"
    async with AsyncSessionLocal() as db:
        tx = await db.begin()
        try:
            key = "downloads.music_worker_processes"
            await db.execute(delete(ApplicationSetting).where(ApplicationSetting.key == key))
            actor = User(telegram_id=9_500_000_000_000 + uuid4().int % 100000000, status=UserStatus.ACTIVE)
            db.add(actor)
            await db.flush()
            service = ApplicationSettingsService(db)
            args = dict(key=key, category="downloads", is_sensitive=False,
                        actor_user_id=actor.id, actor_telegram_id=actor.telegram_id)
            row = await service.set_value(**args, value=2, expected_version=0)
            assert row.version == 1 and await service.get_value(key) == 2
            with pytest.raises(SettingConflict):
                await service.set_value(**args, value=3, expected_version=0)
            row = await service.set_value(**args, value=3, expected_version=1)
            assert row.version == 2 and await service.get_value(key) == 3
        finally:
            await tx.rollback()
    await engine.dispose()
