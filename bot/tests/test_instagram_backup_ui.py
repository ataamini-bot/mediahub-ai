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


def test_private_shortcut_reads_real_timers_without_saving_a_key(ui, api):
    async def exercise():
        await ui.dispatch(callback="admin:igbackup:token")
        api.reset_mock()
        api.return_value.update(shared_waits={"direct": 355, "media": 0})
        await ui.dispatch(text="/igbackup")
        api.assert_awaited_once_with("GET", "/admin/instagram-backup?actor_telegram_id=12345")
        assert "355" in ui.answer.await_args.args[0]
        assert "admin:igbackup:token" in str(ui.answer.await_args.kwargs["reply_markup"])
        assert await ui.state.get_state() is None
        assert not await ui.state.get_data()
    asyncio.run(exercise())


def test_shortcut_denies_non_manager_without_reading_or_clearing_form(ui, api, monkeypatch):
    context = AsyncMock(return_value=None)
    monkeypatch.setattr(panel, "_context", context)
    async def exercise():
        await ui.state.update_data(previous="draft")
        await ui.dispatch(text="/igbackup")
        context.assert_awaited_once_with(12345, "settings.manage")
        api.assert_not_awaited()
        assert ui.answer.await_args.args[0] == panel.t("backup_denied")
        assert await ui.state.get_data() == {"previous": "draft"}
    asyncio.run(exercise())


def test_old_form_cannot_replace_secret_after_another_admin_changes_it(ui, api):
    api.return_value.update(slots=[1], max_slots=5, token_configured=True)

    async def exercise():
        await ui.dispatch(callback="admin:igbackup:set:2:1")
        api.return_value["version"] = 2
        await ui.dispatch(text="stale-secret")
        Message.delete.assert_awaited_once()
        assert all(call.args[0] == "GET" for call in api.await_args_list)
        assert not await ui.state.get_data()
        assert "stale-secret" not in str(ui.answer.await_args_list)
        await ui.dispatch(callback="admin:igbackup:drop:1:1")
        await ui.dispatch(callback="admin:igbackup:toggle:1")
        assert all(call.args[0] == "GET" for call in api.await_args_list)
    asyncio.run(exercise())


def test_add_promote_and_remove_with_confirmation(ui, api):
    api.return_value.update(slots=[1], max_slots=5, token_configured=True, enabled=True)

    async def exercise():
        await ui.dispatch(callback="admin:igbackup:accounts")
        assert "admin:igbackup:set:2:1" in str(ui.answer.await_args.kwargs["reply_markup"])
        await ui.dispatch(callback="admin:igbackup:set:2:1")
        await ui.dispatch(text="new-account-key")
        payload = api.await_args.kwargs["payload"]
        assert payload["slot"] == 2 and payload["token"] == "new-account-key"
        assert "new-account-key" not in str(ui.answer.await_args_list)
        assert not await ui.state.get_data()
        api.return_value.update(slots=[1, 2], version=2)
        await ui.dispatch(callback="admin:igbackup:first:2:2")
        assert api.await_args.kwargs["payload"]["promote"]
        await ui.dispatch(callback="admin:igbackup:delete:2:2")
        assert api.await_args.args[0] == "GET"
        await ui.dispatch(callback="admin:igbackup:drop:2:2")
        assert api.await_args.kwargs["payload"]["token"] == ""
        assert api.await_args.kwargs["payload"]["enabled"]
        api.return_value.update(slots=[1], version=3)
        await ui.dispatch(callback="admin:igbackup:drop:1:3")
        assert api.await_args.kwargs["payload"]["enabled"] is False
    asyncio.run(exercise())


@pytest.mark.parametrize("language", ["en", "fa"])
def test_balance_is_an_explicit_read_only_action(ui, api, language):
    config = dict(api.return_value, slots=[2, 1], max_slots=5, token_configured=True)
    report = {"version": 1, "reserve": 5, "accounts": [
        {"slot": 2, "status": "permission"},
        {"slot": 1, "status": "ok", "included": 5000, "left": 989, "usable": 984}]}
    api.side_effect = [config, report]

    async def exercise():
        await ui.dispatch(callback="admin:igbackup:balance")
        assert api.await_args.args == ("GET", "/admin/instagram-backup/credits?actor_telegram_id=12345")
        shown = ui.answer.await_args.args[0]
        assert "billing.read" in shown and "989" in shown and "984" in shown
        assert ui.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data.endswith("detail:2:1")
    token = ui_language.set(language)
    try:
        asyncio.run(exercise())
    finally:
        ui_language.reset(token)
