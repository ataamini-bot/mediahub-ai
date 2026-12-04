"""Disposable PostgreSQL gates: concurrency, restart and restore accounting."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import delete, func, select
from app.core.config import settings
from app.db.worker_session import WorkerSessionLocal, worker_engine
from app.db.session import AsyncSessionLocal, engine
from app.models.app_setting import ApplicationSetting
from app.models.source_request import SourceRequest
from app.models.user import User
from app.services.application_settings import ApplicationSettingsService
from app.services import instagram_backup as backup, instagram_backup_config as config

URL = "https://www.instagram.com/reel/BudgetTest/"


@pytest.fixture
def ledger(monkeypatch):
    assert settings.app_env == "test"
    monkeypatch.setattr(settings, "data_encryption_key", Fernet.generate_key().decode())
    monkeypatch.setattr("app.services.instagram_metadata._ttl", lambda: 120)
    def clear(db):
        db.execute(delete(SourceRequest).where(SourceRequest.provider == "brightdata"))
        db.execute(delete(ApplicationSetting).where(ApplicationSetting.key.startswith(config.PREFIX)))
    with WorkerSessionLocal() as db, db.begin():
        clear(db)
        db.add(ApplicationSetting(key=config.PREFIX+"config", category="sources", is_sensitive=False,
            value_json={"enabled": True, "daily_limit": 3, "monthly_limit": 5}))
        db.add(ApplicationSetting(key=config.PREFIX+"token", category="sources", is_sensitive=True,
            encrypted_value=ApplicationSettingsService.encrypt_value("test-private-key")))
    yield
    with WorkerSessionLocal() as db, db.begin():
        clear(db)
    worker_engine.dispose()


def test_concurrent_budget_reserves_only_three_before_network(ledger):
    def attempt(number):
        try:
            return backup.reserve(URL+str(number))
        except backup.BackupError as exc:
            return exc.code
    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(attempt, range(10)))
    assert sum(isinstance(r, tuple) and r[-1] for r in results) == 3
    assert results.count("instagram_backup_limit") == 7
    with WorkerSessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(SourceRequest)) == 3


def test_concurrent_same_link_and_restart_share_uncertain_reservation(ledger):
    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = list(pool.map(lambda _: backup.reserve(URL), range(8)))
    assert len({r[0] for r in rows}) == 1 and sum(r[-1] for r in rows) == 1
    worker_engine.dispose()  # A new process/session can resume the durable snapshot.
    assert backup.reserve(URL)[1:] == (None, "test-private-key", False)
    backup.record(rows[0][0], status="pending", snapshot_id="sd_test")
    assert backup.reserve(URL)[1:] == ("sd_test", "test-private-key", False)


def test_failed_calls_count_token_change_cannot_reset_cap_and_month_rollover(ledger):
    ids = [backup.reserve(URL+str(i))[0] for i in range(3)]
    for row_id in ids:
        backup.record(row_id, status="failed")
    with WorkerSessionLocal() as db, db.begin():
        token = db.scalar(select(ApplicationSetting).where(ApplicationSetting.key == config.PREFIX+"token"))
        token.encrypted_value = ApplicationSettingsService.encrypt_value("different-private-key")
    with pytest.raises(backup.BackupError, match="backup_limit"):
        backup.reserve(URL+"new")
    # Prior UTC months do not consume the new month's allowance.
    with WorkerSessionLocal() as db, db.begin():
        for row in db.scalars(select(SourceRequest)):
            row.created_at = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)-timedelta(days=1)
    assert backup.reserve(URL+"nextmonth")[-1]


def test_month_cap_survives_daily_rollover(ledger):
    now = datetime.now(timezone.utc)
    if now.day == 1:
        pytest.skip("No earlier day in the current UTC month")
    with WorkerSessionLocal() as db, db.begin():
        for i in range(5):
            db.add(SourceRequest(provider="brightdata", source_key=str(i), status="failed",
                created_at=now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)))
    with pytest.raises(backup.BackupError, match="backup_limit"):
        backup.reserve(URL)


def test_restore_disables_fallback_and_invalidates_snapshots(ledger):
    row_id = backup.reserve(URL)[0]
    backup.record(row_id, status="pending", snapshot_id="sd_test")
    async def restore():
        async with AsyncSessionLocal() as db:
            await config.disable_after_restore(db)
            await db.commit()
            public = await config.public_config(db)
            assert public["enabled"] is False and public["day_used"] == 1
            assert "test-private-key" not in str(public)
        await engine.dispose()
    asyncio.run(restore())
    assert not backup.configured(URL)
    with WorkerSessionLocal() as db:
        row = db.get(SourceRequest, row_id)
        assert row.status == "restored" and row.snapshot_id is None
    with pytest.raises(backup.BackupError):
        backup.record(row_id, status="ready")


def test_expired_result_creates_new_bounded_request(ledger):
    first = backup.reserve(URL)[0]
    backup.record(first, status="ready", snapshot_id="sd_test", first_result_at=datetime.now(timezone.utc))
    assert backup.reserve(URL)[0] == first
    with WorkerSessionLocal() as db, db.begin():
        db.get(SourceRequest, first).first_result_at -= timedelta(minutes=3)
    second = backup.reserve(URL)
    assert second[0] != first and second[-1]


def test_admin_permission_and_configuration_version_reject_stale_write(ledger, monkeypatch):
    from app.api import instagram_backup as api
    from app.services.admin_access import AdminAccessDenied
    from unittest.mock import AsyncMock
    from fastapi import HTTPException
    async def exercise():
        async with AsyncSessionLocal() as db:
            current = await config.public_config(db)
            payload = config.BackupChange(actor_telegram_id=9, expected_version=current["version"]-1,
                enabled=False, daily_limit=30, monthly_limit=500)
            with pytest.raises(ValueError, match="changed"):
                await config.configure(db, payload, SimpleNamespace(user_id=None))
            await db.rollback()
            monkeypatch.setattr(api.AdminAccessService, "require_permission", AsyncMock(side_effect=AdminAccessDenied()))
            with pytest.raises(HTTPException) as error:
                await api.change(payload, db)
            assert error.value.status_code == 403
        await engine.dispose()
    asyncio.run(exercise())


def test_key_rotation_and_disabling_are_encrypted_atomic_settings(ledger):
    async def exercise():
        async with AsyncSessionLocal() as db:
            user = User(telegram_id=89544223311, first_name="Backup settings test")
            db.add(user)
            await db.flush()
            before = await config.public_config(db)
            result = await config.configure(db, config.BackupChange(actor_telegram_id=user.telegram_id,
                expected_version=before["version"], enabled=False, daily_limit=30, monthly_limit=500,
                token="replacement-private-key"), SimpleNamespace(user_id=user.id))
            assert result["enabled"] is False and result["token_configured"] is True
            assert result["version"] == before["version"]+1
            assert "replacement-private-key" not in str(result)
            row = await db.scalar(select(ApplicationSetting).where(ApplicationSetting.key == config.PREFIX+"token"))
            assert row.is_sensitive and row.value_json is None
            assert "replacement-private-key" not in row.encrypted_value
            assert ApplicationSettingsService.decrypt_value(row.encrypted_value) == "replacement-private-key"
            await db.rollback()
        await engine.dispose()
    asyncio.run(exercise())
