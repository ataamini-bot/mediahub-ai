"""Route the backup through the real Telegram dispatcher without making API calls."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import main
from app.handlers import youtube_backup as yt
from app.keyboards.admin_settings import build_runtime_settings_keyboard
from app.middleware.interface import ui_language
from app.services.backend import BackendAPIError
from app.state.pending import PENDING_SELECTIONS
from tests.test_admin_navigation import ui

TICKET = "c" * 32
URL = "https://www.youtube.com/watch?v=YE7VzlLtp-4"


def actions(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


@pytest.fixture
def settings(monkeypatch):
    context = AsyncMock(return_value={"is_superadmin": True})
    monkeypatch.setattr(yt, "_context", context)
    row = dict(enabled=False, token_configured=False, version=5, daily=32, monthly=64, per_user=16,
               reserve=4, daily_used=0, monthly_used=0)
    api = AsyncMock(return_value=row)
    monkeypatch.setattr(yt, "_payment_request", api)
    return api


def test_settings_entry_and_no_key_no_enable(ui, settings):
    assert "admin:ytbackup:open" in actions(build_runtime_settings_keyboard([], can_manage=True))
    assert "admin:ytbackup:open" not in actions(build_runtime_settings_keyboard([], can_manage=False))
    asyncio.run(ui.dispatch(text="/ytbackup"))
    assert "خاموش" in ui.answer.await_args.args[0]
    assert "admin:ytbackup:review:5" not in actions(ui.answer.await_args.kwargs["reply_markup"])
    settings.assert_awaited_once_with("GET", "/admin/youtube-backup?actor_telegram_id=12345")


def test_superadmin_has_separate_review_and_enable(ui, settings):
    settings.return_value.update(token_configured=True)

    async def run():
        await ui.dispatch(callback="admin:ytbackup:enable:5")
        assert [c.args[0] for c in settings.await_args_list] == ["GET"]
        settings.reset_mock()
        await ui.dispatch(callback="admin:ytbackup:review:5")
        assert "admin:ytbackup:enable:5" in actions(ui.answer.await_args.kwargs["reply_markup"])
        assert [c.args[0] for c in settings.await_args_list] == ["GET"]
        await ui.dispatch(callback="admin:ytbackup:enable:5")
        settings.assert_awaited_with("PUT", "/admin/youtube-backup", payload={
            "actor_telegram_id": 12345, "expected_version": 5, "field": "enabled", "value": True})
    asyncio.run(run())


def test_settings_manager_can_edit_limit_without_activation(ui, settings, monkeypatch):
    monkeypatch.setattr(yt, "_context", AsyncMock(return_value={"is_superadmin": False}))
    settings.return_value.update(token_configured=True)

    async def run():
        await ui.dispatch(callback="admin:ytbackup:enable:5")
        await ui.dispatch(callback="admin:ytbackup:daily:5")
        await ui.dispatch(text="۴۸")
        writes = [c.kwargs["payload"] for c in settings.await_args_list if c.args[0] == "PUT"]
        assert writes == [dict(actor_telegram_id=12345, expected_version=5, field="daily", value=48)]
        assert await ui.state.get_state() is None
    asyncio.run(run())


@pytest.mark.parametrize("language", ["en", "fa"])
def test_primary_to_explicit_offer_quality_and_device(ui, monkeypatch, language):
    paid = AsyncMock(return_value=dict(source_url=URL, title="A <title>", duration=30,
                                       qualities=[dict(height=360, size=10000)]))
    create = AsyncMock(return_value={"id": 234})
    safe_edit = AsyncMock(return_value=True)
    monkeypatch.setattr(yt, "_payment_request", paid)
    monkeypatch.setattr(main, "get_download_entitlement", AsyncMock(return_value={}))
    monkeypatch.setattr(main, "create_download_job", create)
    monkeypatch.setattr(main, "wait_for_download", AsyncMock(return_value={"status": "cancelled"}))
    monkeypatch.setattr(main, "safe_edit_message", safe_edit)

    async def run():
        notice = BackendAPIError(status_code=503, detail={"code": "youtube_backup_offered", "ticket": TICKET})
        msg = SimpleNamespace(chat=SimpleNamespace(type="private"), edit_text=ui.edit)
        await main._show_download_problem(msg, notice, "metadata", source_url=URL, offer_to=12345)
        assert "Tunelio" in ui.edit.await_args.args[0]
        assert ("شناسه" in ui.edit.await_args.args[0]) == (language == "fa")
        paid.assert_not_awaited()
        await ui.dispatch(callback=actions(ui.edit.await_args.kwargs["reply_markup"])[0])
        paid.assert_awaited_once_with("POST", "/downloads/youtube-backup/choices",
                                      payload={"telegram_id": 12345, "ticket": TICKET})
        assert "&lt;title&gt;" in ui.edit.await_args.args[0]
        qualities = actions(ui.edit.await_args.kwargs["reply_markup"])
        assert len(qualities) == 1 and qualities[0].endswith(":360")
        await ui.dispatch(callback=qualities[0])
        devices = actions(safe_edit.await_args.kwargs["reply_markup"])
        await ui.dispatch(callback=next(c for c in devices if c.endswith(":back")))
        again = actions(safe_edit.await_args.kwargs["reply_markup"])
        assert len(again) == 1
        await ui.dispatch(callback=again[0])
        devices = actions(safe_edit.await_args.kwargs["reply_markup"])
        apple = next(c for c in devices if c.endswith(":ios"))
        await ui.dispatch(callback=apple)
        await ui.dispatch(callback=apple)
        create.assert_awaited_once_with(source_url=URL, telegram_id=12345, quality="360p",
            format_id="ytbackup:" + TICKET, media_type="video", output_format="mp4",
            playlist_index=None, estimated_size_bytes=10000)
    language_token = ui_language.set(language)
    try:
        asyncio.run(run())
    finally:
        ui_language.reset(language_token)
        PENDING_SELECTIONS.clear()
