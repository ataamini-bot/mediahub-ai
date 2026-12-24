"""Offline checks. Integration tests require disposable PostgreSQL and Redis only."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import os
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, func, select

os.environ.setdefault("SECRET_KEY", "test")
os.environ.setdefault("JWT_SECRET_KEY", "test")
os.environ.setdefault("POSTGRES_DB", "test")
os.environ.setdefault("POSTGRES_USER", "test")
os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123:test")

from app.api import downloads, youtube_backup as api
from app.db.session import AsyncSessionLocal, engine
from app.db.worker_session import WorkerSessionLocal
from app.models.admin import AdminAccount
from app.models.app_setting import ApplicationSetting
from app.models.audit_log import AuditLog
from app.models.download_job import DownloadJob, DownloadJobStatus
from app.models.user import User
from app.services import tunelio_config as cfg, tunelio_http as http, youtube_backup as yt
from app.services.download import DownloadService
from app.workers.tasks import download as worker

VIDEO = "YE7VzlLtp-4"
URL = http.canonical(VIDEO)
SHORT = "https://youtu.be/" + VIDEO + "?si=tracking"
PROBLEM = "Sign in to confirm you’re not a bot."
KEY = "test-key-not-a-real-credential"
DATA = {"duration_seconds": 2, "title": "Sample", "formats": [
    {"quality": "360p", "height": 360, "width": 640, "file_size": 20480},
    {"quality": "1080p", "height": 1080, "width": 1920, "file_size": 204800},
    {"quality": "720p", "height": 720, "file_size": 1500 * 1024**2},
    {"quality": "audio", "url": "do-not-cache"}]}


@pytest.mark.parametrize("url", [
    "https://www.facebook.com/reel/" + VIDEO, "https://www.instagram.com/reel/" + VIDEO,
    "https://www.youtube.com.attacker.invalid/watch?v=" + VIDEO, URL + "&list=x",
    "https://user@youtu.be/" + VIDEO, URL + "&v=" + VIDEO, "https://youtu.be/x", None,
])
def test_other_sources_are_never_offered(url):
    assert not yt.eligible(url, PROBLEM)


@pytest.mark.parametrize("text", [
    "Private video", "age-restricted", "members-only", "not available in your country",
    "Sign in to watch", "DRM", "Access denied", "Unlisted", "Login required", "Video unavailable",
])
def test_no_backup_for_restricted_videos(text):
    assert not yt.eligible(URL, "unable to extract. " + text)


def test_anonymous_primary_outage_and_clean_urls():
    assert yt.eligible(SHORT, PROBLEM)
    assert yt.eligible(URL, TimeoutError())
    assert yt.eligible("https://www.youtube.com/shorts/" + VIDEO, "HTTP Error 503")
    assert not yt.eligible(URL, "Unknown problem")
    assert http.canonical(http.video_id(SHORT)) == URL
    assert http.tunnel("https://a.tunelio.dev/tunnel?x=1") == ("a.tunelio.dev", "/tunnel?x=1")
    for value in ("https://tunelio.dev.invalid/tunnel?x", "https://user@tunelio.dev/tunnel?x",
                  "http://tunelio.dev/tunnel?x", "https://127.0.0.1/tunnel?x", "/info?key"):
        with pytest.raises(cfg.Unavailable):
            http.tunnel(value)


def test_http_limits_and_auth_separation(monkeypatch, tmp_path):
    requests = []
    class Response(BytesIO):
        status = 200

        def getheader(self, name, default=None):
            return default

    class Connection:
        def __init__(self, host, **kwargs):
            self.host = host

        def request(self, method, path, headers):
            requests.append((self.host, path, headers))

        def getresponse(self):
            if requests[-1][1].startswith("/create?"):
                return Response(json.dumps({"mode": "video", "quality": "360p",
                                             "url": "/tunnel?token=short-lived"}).encode())
            return Response(b"x" * 17)

        def close(self):
            pass

    monkeypatch.setattr(http.http.client, "HTTPSConnection", Connection)
    with pytest.raises(cfg.Unavailable):
        http.fetch(KEY, VIDEO, "360p", tmp_path / "too-big", 16, Mock())
    assert requests[0][2]["Authorization"] == "Bearer " + KEY
    assert "Authorization" not in requests[1][2]
    assert len(requests) == 2 and KEY not in requests[0][1]
    Response.status = 302
    with pytest.raises(cfg.Unavailable):
        http.balance(KEY)
    assert len(requests) == 3


def test_strict_settings_and_metadata(monkeypatch):
    assert cfg.Limits().model_dump() == dict(enabled=False, daily=32, monthly=64, per_user=16, reserve=4)
    for bad in ({"enabled": 1}, {"daily": True}, {"monthly": -1}, {"extra": "abc"}):
        with pytest.raises(ValueError):
            cfg.Limits(**bad)
    monkeypatch.setattr(http, "api", lambda *args, **kwargs: dict(DATA, is_private=True))
    with pytest.raises(cfg.Unavailable):
        http.metadata(KEY, VIDEO)


@pytest.fixture
def isolated(monkeypatch):
    if cfg.settings.app_env != "test" or os.getenv("RUN_TUNELIO_INTEGRATION") != "1":
        pytest.skip("Set APP_ENV=test and RUN_TUNELIO_INTEGRATION=1 with disposable DB + Redis")
    from cryptography.fernet import Fernet
    monkeypatch.setattr(cfg.settings, "data_encryption_key", Fernet.generate_key().decode())
    monkeypatch.setattr(yt, "PREFIX", "test:yt:" + uuid4().hex + ":")
    monkeypatch.setattr(http, "connection", Mock(side_effect=AssertionError("network disabled")))
    actor = 6_000_000_000_000 + uuid4().int % 100_000_000
    with WorkerSessionLocal.begin() as db:
        assert not db.scalars(cfg.ROWS).first()
        assert db.scalar(select(cfg.Request.id).where(cfg.Request.provider.in_([cfg.INFO, cfg.CREATE]))) is None
        users = [User(telegram_id=actor + i, is_admin=(i == 0)) for i in range(4)]
        db.add_all(users)
        db.flush()
        ids = [row.id for row in users]
        db.add(AdminAccount(user_id=ids[0], is_superadmin=True, is_active=True, created_by_user_id=ids[0]))
    calls = []

    def fake(key, endpoint, **params):
        assert key == KEY
        calls.append(endpoint)
        if endpoint == "/credits":
            return {"credits": 68, "plan": "trial"}
        if endpoint == "/info":
            assert params["url"].startswith("https://www.youtube.com/watch?v=")
            return DATA
        raise AssertionError("Unexpected endpoint")

    monkeypatch.setattr(http, "api", fake)
    try:
        yield SimpleNamespace(users=users, calls=calls, admin=actor)
    finally:
        with yt.storage() as cache:
            for name in cache.scan_iter(yt.PREFIX + "*"):
                cache.delete(name)
        with WorkerSessionLocal.begin() as db:
            db.execute(delete(DownloadJob).where(DownloadJob.user_id.in_(ids)))
            db.execute(delete(cfg.Request).where(cfg.Request.account_ref.in_([yt.account(i) for i in ids])))
            db.execute(delete(ApplicationSetting).where(ApplicationSetting.updated_by_user_id == ids[0]))
            db.execute(delete(AuditLog).where(AuditLog.actor_user_id == ids[0]))
            db.execute(delete(AdminAccount).where(AdminAccount.user_id == ids[0]))
            db.execute(delete(User).where(User.id.in_(ids)))


def enable(test, **limits):
    with WorkerSessionLocal.begin() as db:
        db.add(ApplicationSetting(category="sources", key=cfg.TOKEN, is_sensitive=True,
                                  encrypted_value=cfg.Settings.encrypt_value(KEY), updated_by_user_id=test.users[0].id))
        db.add(ApplicationSetting(category="sources", key=cfg.CONFIG, is_sensitive=False,
                                  value_json=cfg.Limits(enabled=True, **limits).model_dump(),
                                  updated_by_user_id=test.users[0].id))


def menu(ticket, user):
    return yt.choices(ticket, SimpleNamespace(user_id=user.id, max_quality=720, max_file_size_mb=300))


def counts(user):
    with WorkerSessionLocal() as db:
        return db.execute(cfg.usage(db.scalar(select(func.clock_timestamp())), yt.account(user.id))).one()


def test_limits_duplicate_requests_and_expiry(isolated):
    a, b, c = isolated.users[1:]
    enable(isolated)
    first = yt.offer(SHORT, PROBLEM, telegram_id=a.telegram_id)
    assert first and first == yt.offer(URL, PROBLEM, user_id=a.id)
    assert not isolated.calls
    with pytest.raises(cfg.Unavailable):
        menu(first, b)
    assert not isolated.calls
    assert menu(first, a) == menu(first, a)
    assert isolated.calls == ["/credits", "/info"]
    assert yt.offer(URL.replace(VIDEO, "aqz-KE-bpKQ"), PROBLEM, user_id=a.id) is None
    with yt.storage() as cache:
        raw = cache.get(yt.PREFIX + first)
        assert not any(s in raw for s in ("do-not-cache", "tracking", KEY))
    second = yt.offer(SHORT, PROBLEM, user_id=b.id)
    third = yt.offer(SHORT, PROBLEM, user_id=c.id)
    def attempt(ticket, user):
        try:
            return bool(menu(ticket, user))
        except cfg.Unavailable:
            return False
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(attempt, [second, third], [b, c])) == [False, True]
    assert isolated.calls.count("/info") == 2
    assert tuple(counts(a))[:4] == (32, 32, 16, 2)
    with WorkerSessionLocal.begin() as db:
        row = db.scalar(select(cfg.Request).where(cfg.Request.account_ref == yt.account(a.id)))
        row.created_at = datetime.now(timezone.utc) - timedelta(minutes=11)
    assert counts(a).holds == 1
    assert counts(a).per_user in (0, 6)


def test_no_debit_if_credit_unknown_or_below_floor(isolated, monkeypatch):
    enable(isolated)
    for user, remaining in zip(isolated.users[1:], [None, 19, -1]):
        api_mock = Mock(return_value={"credits": remaining})
        monkeypatch.setattr(http, "api", api_mock)
        ticket = yt.offer(URL, PROBLEM, user_id=user.id)
        with pytest.raises(cfg.Unavailable):
            menu(ticket, user)
        api_mock.assert_called_once_with(KEY, "/credits")
        assert counts(user).daily == 0


def test_twin_menu_clicks_have_one_billable_lookup(isolated):
    enable(isolated)
    a = isolated.users[1]
    ticket = yt.offer(URL, PROBLEM, user_id=a.id)
    def attempt(_):
        try:
            return bool(menu(ticket, a))
        except cfg.Unavailable:
            return False
    with ThreadPoolExecutor(2) as pool:
        assert any(list(pool.map(attempt, range(2))))
    assert isolated.calls == ["/credits", "/info"]


def test_monthly_cap_is_shared_and_excludes_other_providers(isolated):
    enable(isolated, daily=1000, monthly=16)
    a, b = isolated.users[1:3]
    with WorkerSessionLocal.begin() as db:
        db.add(cfg.Request(provider="brightdata", account_ref=yt.account(a.id),
                           source_key="a" * 64, status="started"))
    first = yt.offer(URL, PROBLEM, user_id=a.id)
    second = yt.offer(URL, PROBLEM, user_id=b.id)
    assert menu(first, a)
    with pytest.raises(cfg.Unavailable):
        menu(second, b)
    assert counts(a).monthly == 16 and isolated.calls.count("/info") == 1
    assert not yt.offer(SHORT, PROBLEM, user_id=isolated.users[3].id)


def test_disable_after_choice_stops_create_before_preflight(isolated, tmp_path):
    enable(isolated)
    a = isolated.users[1]
    ticket = yt.offer(URL, PROBLEM, user_id=a.id)
    menu(ticket, a)
    with WorkerSessionLocal.begin() as db:
        config = db.scalar(select(ApplicationSetting).where(ApplicationSetting.key == cfg.CONFIG))
        config.value_json = {**config.value_json, "enabled": False}
        config.version += 1
    with pytest.raises(cfg.Unavailable):
        yt.download(job_id=42, user_id=a.id, url=URL, format_id=yt.FORMAT + ticket,
                    quality="360p", directory=tmp_path, maximum=1000000, progress=Mock(), check=Mock())
    assert isolated.calls == ["/credits", "/info"]
    assert not list(tmp_path.iterdir())


def test_shared_cooldown_and_no_retry_on_provider_error(isolated, monkeypatch):
    enable(isolated)
    a, b = isolated.users[1:3]
    failed = Mock(side_effect=http.Cooldown("125"))
    monkeypatch.setattr(http, "metadata", failed)
    ticket = yt.offer(URL, PROBLEM, user_id=a.id)
    for _ in range(2):
        with pytest.raises(cfg.Unavailable):
            menu(ticket, a)
    assert failed.call_count == 1
    assert not yt.offer(URL, PROBLEM, user_id=b.id)
    assert counts(a).daily == 16


def test_create_claim_is_atomic_and_does_not_retry(isolated, monkeypatch, tmp_path):
    enable(isolated)
    a = isolated.users[1]
    ticket = yt.offer(URL, PROBLEM, user_id=a.id)
    menu(ticket, a)
    def fail(key, video, quality, path, maximum, progress):
        path.write_bytes(b"partial")
        raise TimeoutError("do not expose the signed URL")
    create = Mock(side_effect=fail)
    monkeypatch.setattr(http, "fetch", create)
    def run(job):
        with pytest.raises(cfg.Unavailable, match="youtube_backup_unavailable"):
            yt.download(job_id=job, user_id=a.id, url=URL, format_id=yt.FORMAT + ticket, quality="360p",
                        directory=tmp_path, maximum=1000000, progress=Mock(), check=Mock())
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(run, [1, 2]))
    run(3)
    assert create.call_count == 1
    assert not list(tmp_path.iterdir())
    assert tuple(counts(a))[:4] == (16, 16, 16, 0)


@pytest.mark.asyncio
async def test_off_key_admin_permissions_and_restore(isolated):
    admin, a = isolated.users[:2]
    try:
        async with AsyncSessionLocal() as db:
            assert not (await cfg.public_config(db))["enabled"]
            assert not yt.offer(URL, PROBLEM, user_id=a.id)
            context = await api.manager(db, admin.telegram_id)
            with pytest.raises(ValueError):
                await cfg.configure(db, context, 0, {"enabled": True})
            await db.rollback()
            state = await cfg.configure(db, context, 0, {"enabled": True}, new_key=KEY)
            await db.commit()
            assert state["token_configured"] and not state["enabled"] and KEY not in str(state)
            assert not yt.offer(URL, PROBLEM, user_id=a.id)
            edit = api.Edit(actor_telegram_id=admin.telegram_id, expected_version=state["version"],
                            field="monthly", value=32)
            with pytest.raises(HTTPException) as exc:
                await api.change(edit.model_copy(update={"actor_telegram_id": a.telegram_id}), db)
            assert exc.value.status_code == 403
            state = await api.change(edit, db)
            assert not state["enabled"] and state["monthly"] == 32
            with pytest.raises(HTTPException) as exc:
                await api.change(edit, db)
            assert exc.value.status_code == 409
            await api.change(api.Edit(actor_telegram_id=admin.telegram_id, expected_version=state["version"],
                                      field="enabled", value=True), db)
            ticket = yt.offer(URL, PROBLEM, user_id=a.id)
            assert ticket
            await cfg.disable_after_restore(db)
            await db.commit()
            with pytest.raises(cfg.Unavailable):
                menu(ticket, a)
            assert not isolated.calls
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_primary_failure_selection_through_worker(isolated, monkeypatch, tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("requires ffmpeg and ffprobe")
    enable(isolated)
    user = isolated.users[1]
    monkeypatch.setattr(worker, "DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(worker.download_task, "apply_async", Mock(return_value=SimpleNamespace(id="offline")))
    monkeypatch.setattr(downloads, "bounded_media_info", Mock(side_effect=RuntimeError(PROBLEM)))
    sample = tmp_path / "synthetic.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=640x360:r=10",
                    "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", "2", "-threads", "1",
                    "-c:v", "mpeg4", "-c:a", "aac", str(sample)], check=True)
    with pytest.raises(cfg.Unavailable):
        http.verify(sample, 2, "720p")

    @contextmanager
    def tunnel(host, path, key=None):
        assert host == "tunelio.dev" and path == "/tunnel?token=test" and not key
        response = BytesIO(sample.read_bytes())
        response.getheader = lambda name, default=None: default
        yield response

    try:
        async with AsyncSessionLocal() as db:
            with pytest.raises(HTTPException) as exc:
                await downloads.get_media_info(SHORT, None, user.telegram_id, db)
            assert exc.value.detail["code"] == "youtube_backup_offered"
            ticket = exc.value.detail["ticket"]
            assert isolated.calls == []
            result = await api.choices(api.Selection(telegram_id=user.telegram_id, ticket=ticket), db)
            assert result["qualities"] == [{"height": 360, "size": 20480}]
            assert result["source_url"] == URL
            job = await DownloadService(db).create_job(
                source_url=URL, telegram_id=user.telegram_id, format_id=yt.FORMAT + ticket,
                quality="360p", media_type="video", estimated_size_bytes=20480)
            monkeypatch.setattr(http, "connection", tunnel)
            api_mock = Mock(side_effect=[{"credits": 62}, {"url": "/tunnel?token=test", "quality": "360p"}])
            monkeypatch.setattr(http, "api", api_mock)
            worker.download_task.run(job.id)
            await db.refresh(job)
            assert job.status == DownloadJobStatus.COMPLETED
            assert api_mock.call_count == 2
            api_mock.assert_called_with(KEY, "/create", url=URL, quality="360p")
            assert (tmp_path / f"{job.id}.mp4").read_bytes() == sample.read_bytes()
            assert counts(user).per_user == 16
    finally:
        await engine.dispose()
