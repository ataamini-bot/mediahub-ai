import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import main
from app.middleware.interface import ui_language
from app.services.backend import BackendAPIError
from tests.test_admin_navigation import ui


@pytest.mark.parametrize("language", ["fa", "en"])
def test_cached_reel_menu_offers_the_video_without_showing_an_incident(language):
    async def exercise():
        status = SimpleNamespace(chat=SimpleNamespace(id=1), message_id=10, edit_text=AsyncMock())
        error = BackendAPIError(status_code=503, detail={"code": "instagram_rate_limited",
            "retry_after": 355, "cached_reels": [{"height": 720, "size": 1536, "output_format": None}]})
        assert await main._instagram_notice(status, error, "metadata",
            source_url="https://www.instagram.com/reel/Example123/", offer_to=1)
        body = status.edit_text.await_args.args[0]
        assert all(term not in body.lower() for term in ("محدود", "ساعت", "instagram", "limited", "hour", "355"))
        buttons = status.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
        assert "720p" in buttons[0][0].text
        main.PENDING_SELECTIONS.pop(buttons[0][0].callback_data.split(":")[1])
    token = ui_language.set(language)
    try:
        asyncio.run(exercise())
    finally:
        ui_language.reset(token)


def test_confirmed_reel_button_is_scoped_one_shot_and_uses_exact_variant(ui, monkeypatch):
    async def exercise():
        url = "https://www.instagram.com/reel/Example123/"
        error = BackendAPIError(status_code=503, detail={"code": "instagram_rate_limited",
            "retry_after": 355, "cached_reels": [
                {"height": 1080, "output_format": "mp4", "size": 1234567},
                {"height": 720, "output_format": None, "size": 654321}]})
        status = SimpleNamespace(chat=SimpleNamespace(id=ui.user.id), message_id=10, edit_text=AsyncMock())
        assert await main._offer_cached_reel(status, url, ui.user.id, error)
        buttons = status.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
        assert len(buttons) == 2 and "1080p" in buttons[0][0].text and "720p" in buttons[1][0].text
        create = AsyncMock(return_value={"id": 41})
        send = AsyncMock()
        monkeypatch.setattr(main, "get_download_entitlement", AsyncMock(return_value={}))
        monkeypatch.setattr(main, "create_download_job", create)
        monkeypatch.setattr(main, "wait_for_download", AsyncMock(return_value={"status": "completed"}))
        monkeypatch.setattr(main, "send_downloaded_file", send)
        monkeypatch.setattr(main.Message, "delete", AsyncMock())
        callback = buttons[0][0].callback_data
        selection = main.PENDING_SELECTIONS[callback.split(":")[1]]
        selection["telegram_id"] = ui.user.id + 1
        await ui.dispatch(callback=callback)
        create.assert_not_awaited()
        selection["telegram_id"] = ui.user.id
        await ui.dispatch(callback=callback)
        await ui.dispatch(callback=buttons[1][0].callback_data)
        create.assert_awaited_once_with(source_url=url, telegram_id=ui.user.id, quality="1080p",
            output_format="mp4", media_type="video", playlist_index=None, estimated_size_bytes=1234567,
            cache_only=True)
        send.assert_awaited_once()
    asyncio.run(exercise())
