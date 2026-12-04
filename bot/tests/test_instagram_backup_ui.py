import asyncio
from unittest.mock import AsyncMock
import pytest
from aiogram.types import Message
from app.handlers import admin_instagram_backup as panel
from app.main import download_error_text
from app.middleware.interface import ui_language
from tests.test_admin_navigation import ui


@pytest.fixture
def api(monkeypatch):
    row = {"enabled": False, "daily_limit": 30, "monthly_limit": 500, "day_used": 0,
        "month_used": 0, "token_configured": False, "version": 1}
    mock = AsyncMock(return_value=row)
    monkeypatch.setattr(panel, "_context", AsyncMock(return_value={"is_admin": True}))
    monkeypatch.setattr(panel, "_payment_request", mock)
    monkeypatch.setattr(Message, "delete", AsyncMock())
    return mock


def test_key_is_deleted_encrypted_by_backend_and_never_put_in_state(ui, api):
    async def exercise():
        await ui.dispatch(callback="admin:igbackup:token")
        await ui.dispatch(text="private-test-key")
        Message.delete.assert_awaited_once()
        sent = api.await_args.kwargs["payload"]
        assert sent["token"] == "private-test-key" and sent["enabled"] is False
        assert sent["expected_version"] == 1
        assert not await ui.state.get_data()
        assert "private-test-key" not in str(ui.answer.await_args_list)
    asyncio.run(exercise())


def test_revoked_manager_cannot_read_or_change_settings(ui, api, monkeypatch):
    monkeypatch.setattr(panel, "_context", AsyncMock(return_value=None))
    asyncio.run(ui.dispatch(callback="admin:igbackup:toggle"))
    api.assert_not_awaited()


def test_limit_validation_never_calls_backend_for_invalid_amount(ui, api):
    async def exercise():
        await ui.dispatch(callback="admin:igbackup:daily_limit")
        api.reset_mock()
        await ui.dispatch(text="999999")
        api.assert_not_awaited()
    asyncio.run(exercise())


@pytest.mark.parametrize("language", ["fa", "en"])
@pytest.mark.parametrize("reason", ["pending", "limit", "unavailable"])
def test_source_failure_copy_is_localized_and_editable(language, reason):
    token = ui_language.set(language)
    try:
        message = download_error_text(RuntimeError("instagram_backup_"+reason))
        assert "instagram_backup_" not in message
        assert bool(any('\u0600' <= c <= '\u06ff' for c in message)) == (language == "fa")
    finally:
        ui_language.reset(token)
