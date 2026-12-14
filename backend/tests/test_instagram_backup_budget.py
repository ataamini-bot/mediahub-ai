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
    monkeypatch.setattr(backup.credits, "preflight", lambda _: backup.credits.Balance("ok", 5000, 5000))
    monkeypatch.setattr(backup.credits, "read_balance", lambda _: backup.credits.Balance("ok", 5000, 5000))
    monkeypatch.setattr(backup.credits, "warn", lambda *_: None)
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


def add_second():
    with WorkerSessionLocal() as db, db.begin():
        db.add(ApplicationSetting(key=config.KEYS[2], category="sources", is_sensitive=True,
            encrypted_value=ApplicationSettingsService.encrypt_value("second-test-key")))


def test_one_spendable_credit_under_concurrency_and_lagging_balance(ledger, monkeypatch):
    add_second()
    warnings = []
    # Each account has exactly one usable credit. Provider counts never change.
    monkeypatch.setattr(backup.credits, "preflight", lambda _: backup.credits.Balance("ok", 6, 5000))
    monkeypatch.setattr(backup.credits, "warn", lambda *args: warnings.append(args))
    def attempt(number):
        try:
            return backup.reserve(URL+str(number))[2]
        except backup.BackupError as exc:
            return exc.code
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(8)))
    assert results.count("test-private-key") == results.count("second-test-key") == 1
    assert results.count("instagram_backup_limit") == 6
    assert (1, "stop") in warnings and (2, "stop") in warnings
    with WorkerSessionLocal() as db, db.begin():
        rows = db.scalars(select(SourceRequest)).all()
        assert len(rows) == 2 and len({r.account_ref for r in rows}) == 2
        assert all(r.credits_after == 5 for r in rows)
        for row in rows:
            row.created_at = datetime.now(timezone.utc).replace(
                day=1, hour=0, minute=0, second=0, microsecond=0)-timedelta(days=1)
    assert backup.reserve(URL+"renewed")[2] == "test-private-key"


def test_skip_exhausted_pin_pending_to_original_and_do_not_repeat_on_revocation(ledger, monkeypatch):
    add_second()
    def probe(token):
        left = 5 if token == "test-private-key" else 350
        return backup.credits.Balance("ok", left, 5000)
    monkeypatch.setattr(backup.credits, "preflight", probe)
    row_id, _, token, fresh = backup.reserve(URL)
    assert fresh and token == "second-test-key"
    backup.record(row_id, snapshot_id="sd_account2", status="pending")
    monkeypatch.setattr(backup.credits, "preflight", lambda _: pytest.fail("No new trigger"))
    assert backup.reserve(URL) == (row_id, "sd_account2", "second-test-key", False)
    with WorkerSessionLocal() as db, db.begin():
        db.execute(delete(ApplicationSetting).where(ApplicationSetting.key == config.KEYS[2]))
    with pytest.raises(backup.BackupError):
        backup.reserve(URL)
    with WorkerSessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(SourceRequest)) == 1


def test_unreadable_or_disabled_accounts_never_trigger_and_key_change_cancels_preflight(ledger, monkeypatch):
    add_second()
    monkeypatch.setattr(backup.credits, "preflight", lambda _: backup.credits.Balance("permission"))
    with pytest.raises(backup.BackupError, match="unavailable"):
        backup.reserve(URL)

    def revoke(token):
        with WorkerSessionLocal() as db, db.begin():
            db.execute(delete(ApplicationSetting).where(ApplicationSetting.key == config.KEYS[1]))
        return backup.credits.Balance("ok", 100, 5000)
    monkeypatch.setattr(backup.credits, "preflight", revoke)
    with pytest.raises(backup.BackupError):
        backup.reserve(URL)
    with WorkerSessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(SourceRequest)) == 0


def test_settings_priority_encryption_duplicate_key_balance_and_restore(ledger, monkeypatch):
    from app.api import instagram_backup as api
    from unittest.mock import AsyncMock
    async def exercise():
        async with AsyncSessionLocal() as db:
            user = User(telegram_id=89544223313, first_name="Backup pool test")
            db.add(user)
            await db.flush()
            context = SimpleNamespace(user_id=user.id)
            before = await config.public_config(db)
            assert before["slots"] == [1]

            async def save(current, **changes):
                payload = config.BackupChange(actor_telegram_id=user.telegram_id,
                    expected_version=current["version"], enabled=True, slot=2, **changes)
                return await config.configure(db, payload, context)
            with pytest.raises(ValueError, match="Already configured"):
                await save(before, token="test-private-key")
            added = await save(before, token="secret-two")
            assert added["slots"] == [1, 2] and "secret-two" not in str(added)
            first = await save(added, promote=True)
            assert first["slots"] == [2, 1]
            row = await db.scalar(select(ApplicationSetting).where(ApplicationSetting.key == config.KEYS[2]))
            assert row.is_sensitive and row.value_json is None and "secret-two" not in row.encrypted_value
            actor = user.telegram_id
            await db.commit()
            monkeypatch.setattr(api.AdminAccessService, "require_permission", AsyncMock(return_value=context))
            result = await api.balances(actor, db)
            assert "secret-two" not in str(result) and "test-private-key" not in str(result)
            assert result["accounts"][0]["slot"] == 2 and result["accounts"][0]["usable"] == 4995
            await config.disable_after_restore(db)
            assert not (await config.public_config(db))["enabled"]
            await db.rollback()
        await engine.dispose()
    asyncio.run(exercise())
    assert backup.reserve(URL)[2] == "secret-two"


def test_legacy_snapshot_reused_without_reading_billing(ledger, monkeypatch):
    import hashlib
    key = hashlib.sha256(f"{settings.telegram_bot_token}|test-private-key|{URL}".encode()).hexdigest()
    with WorkerSessionLocal() as db, db.begin():
        db.add(SourceRequest(provider="brightdata", source_key=key, status="pending", snapshot_id="sd_legacy"))
    monkeypatch.setattr(backup.credits, "preflight", lambda _: pytest.fail("No new trigger"))
    assert backup.reserve(URL)[1:] == ("sd_legacy", "test-private-key", False)
