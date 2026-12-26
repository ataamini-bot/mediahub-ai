"""Global admissions are optional, but upstream and per-user protection remain."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models.user import UserStatus
from app.services import media_tools as tools, recognition_access, download_capacity, installation
from app.services.media_tool_config import ToolConfiguration, PlanToolLimit, DEFAULTS
from app.services.media_tool_providers import ToolError


@pytest.mark.parametrize("provider,limit,valid", [
    ("shazamio", -1, True), ("shazamio", 0, False),
    ("shazamio", -2, False), ("shazamio", 10000, True),
    ("shazamio", 10001, False), ("audd", -1, False), ("audd", 10000, True),
])
def test_config(provider, limit, valid):
    payload = dict(kind="music", enabled=True, provider=provider, global_daily=limit)
    if valid:
        assert ToolConfiguration(**payload).global_daily == limit
    else:
        with pytest.raises(ValidationError):
            ToolConfiguration(**payload)


def test_defaults_and_plan_caps_unchanged():
    assert DEFAULTS["global_daily"] == 30
    with pytest.raises(ValidationError):
        PlanToolLimit(limit=10001)


@pytest.fixture
def admission(monkeypatch):
    user = SimpleNamespace(id=1, telegram_id=42, status=UserStatus.ACTIVE)
    data = SimpleNamespace(request_id=uuid4(), telegram_id=42, kind="music", source_url=None, auto_mp3=False)
    cfg = {**DEFAULTS, "enabled": True, "global_daily": -1}
    db = SimpleNamespace(
        execute=AsyncMock(side_effect=[None, SimpleNamespace(scalar_one=lambda: 50000)]),
        scalar=AsyncMock(side_effect=[user, 0, None, 0]),
        get=AsyncMock(return_value=None), add=Mock(), commit=AsyncMock())
    monkeypatch.setattr(tools, "ensure_public_operation", AsyncMock())
    monkeypatch.setattr(tools, "read_config", AsyncMock(return_value=cfg))
    monkeypatch.setattr(tools, "plan_tool_limit", AsyncMock(return_value=(2, "daily")))
    monkeypatch.setattr(tools, "get_managed_setting", AsyncMock(side_effect=lambda db, key: {
        "quota.timezone": "UTC", "downloads.queue_limit": 80, "downloads.music_queue_limit": 40}[key]))
    monkeypatch.setattr(tools, "input_file", Mock())
    check = Mock()
    monkeypatch.setattr(recognition_access, "check", check)
    monkeypatch.setattr(download_capacity, "ensure_queue_space", AsyncMock())
    return db, data, cfg, check


@pytest.mark.asyncio
async def test_unlimited_skips_global_count_but_checks_upstream_and_queue(admission):
    db, data, cfg, check = admission
    row, created = await tools.submit(db, data)
    assert created and row.status == "pending"
    assert db.execute.await_count == 1  # only the admission lock, not the global COUNT
    check.assert_called_once_with("shazamio")
    download_capacity.ensure_queue_space.assert_awaited_once()
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_finite_cap_still_rejects_50000(admission):
    db, data, cfg, _ = admission
    cfg["global_daily"] = 10000
    with pytest.raises(tools.MediaToolError, match="tool_global_limit"):
        await tools.submit(db, data)
    assert db.execute.await_count == 2
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("period,code", [("daily", "tool_daily_limit"), ("weekly", "tool_weekly_limit")])
async def test_unlimited_preserves_personal_limits(admission, period, code):
    db, data, _, _ = admission
    tools.plan_tool_limit.return_value = (2, period)
    db.scalar.side_effect = [SimpleNamespace(id=1, telegram_id=42, status=UserStatus.ACTIVE), 2]
    with pytest.raises(tools.MediaToolError, match=code):
        await tools.submit(db, data)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_unlimited_preserves_music_queue(admission):
    db, data, _, _ = admission
    db.scalar.side_effect = [SimpleNamespace(id=1, telegram_id=42, status=UserStatus.ACTIVE), 0, None, 40]
    with pytest.raises(tools.MediaToolError, match="download_queue_full"):
        await tools.submit(db, data)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_unlimited_preserves_cooldown(admission):
    db, data, _, check = admission
    check.side_effect = ToolError("provider_rate_limited")
    with pytest.raises(tools.MediaToolError, match="provider_rate_limited"):
        await tools.submit(db, data)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [-1, 10000])
async def test_console_changes_only_global_limit_and_audits(monkeypatch, limit):
    user = SimpleNamespace(id=1)
    row = SimpleNamespace(key="tools.music.config", is_sensitive=False, version=9, description="existing",
        value_json={"enabled": True, "provider": "shazamio", "per_user_daily": 37, "global_daily": 10000})
    db = SimpleNamespace(scalar=AsyncMock(side_effect=[user, row]), flush=AsyncMock())
    monkeypatch.setattr(installation.settings, "telegram_superadmin_id", 42)
    access = SimpleNamespace(ensure_bootstrap_superadmin=AsyncMock(),
        get_context=AsyncMock(return_value=SimpleNamespace(is_superadmin=True)))
    monkeypatch.setattr(installation, "AdminAccessService", lambda db: access)
    setter = AsyncMock()
    monkeypatch.setattr(installation, "ApplicationSettingsService", lambda db: SimpleNamespace(set_value=setter))
    result = await installation.configure(db, {"action":"music_global_daily", "limit":limit})
    assert result == {"configured_daily_limit":limit, "provider":"shazamio"}
    setter.assert_awaited_once_with(key=row.key, category="tools",
        value={**row.value_json, "global_daily":limit}, is_sensitive=False, actor_user_id=1,
        actor_telegram_id=42, description="existing", expected_version=9)
