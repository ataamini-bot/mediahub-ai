"""Public download failures are readable even when the extractor includes a signed URL."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.types import Message

from app import main
from app.utils.download_notice import source_notice, verification_required


URL = "https://youtu.be/403test0000"
RAW = ("ERROR: [youtube] 403test0000: Sign in to confirm you’re not a bot. "
       "Use --cookies-from-browser https://example.invalid/?token=hidden")
NOTICE = ("🔄 <b>سرور دانلود در حال به‌روزرسانی است</b>\n\n"
          "لطفاً کمی بعد دوباره تلاش کنید.\nاز شکیبایی شما سپاسگزاریم. 💙")


@pytest.mark.parametrize("detail", [RAW, RAW.replace("’", "'"), {"code": "youtube_human_check"}, {"message": RAW}])
def test_verification_is_distinct_from_format_errors(detail):
    assert verification_required(detail)
    assert not verification_required("HTTP Error 403")
    assert source_notice(detail, "fa", formatted=True) == NOTICE
    assert "server is being updated" in source_notice(detail, "en")


@pytest.mark.parametrize("url", [URL, "https://www.facebook.com/reel/123/", "https://x.com/u/status/123"])
def test_failed_lookup(url, capsys):
    status = SimpleNamespace(edit_text=AsyncMock())
    message = SimpleNamespace(text=url, answer=AsyncMock(return_value=status))
    with patch.object(main, "get_media_info", AsyncMock(side_effect=RuntimeError(RAW))), \
         patch.object(main, "create_download_job", AsyncMock()) as create:
        asyncio.run(main.download_handler(message))
        status.edit_text.assert_awaited_once_with(NOTICE, parse_mode="HTML", reply_markup=None)
        create.assert_not_awaited()
    log = capsys.readouterr().out
    assert "stage=metadata" in log
    assert all(value not in log for value in ("403test0000", "token=", "cookies", "example.invalid"))


@pytest.mark.parametrize("problem,offer", [(RAW, False), ("HTTP Error 403", True)])
def test_retry_option_only_for_format_failures(problem, offer):
    message = MagicMock(spec=Message)
    message.edit_text = AsyncMock()
    callback = SimpleNamespace(data="quality:test:720", answer=AsyncMock(), message=message)
    selection = {"source_url": URL, "sizes": {720: 2000, 360: 800}}
    job = {"id": 8, "status": "failed", "error_message": problem}
    with patch.dict(main.PENDING_SELECTIONS, {"test": selection}), \
         patch.object(main, "create_download_job", AsyncMock(return_value={"id": 8})), \
         patch.object(main, "get_download_job", AsyncMock(return_value=job)) as poll, \
         patch.object(main, "send_downloaded_file", AsyncMock()) as send:
        asyncio.run(main.quality_callback(callback))
        poll.assert_awaited_once()
        send.assert_not_awaited()
        assert message.edit_text.await_args.args[0] == NOTICE
        assert (message.edit_text.await_args.kwargs["reply_markup"] is not None) == offer


@pytest.mark.parametrize("url", [URL, "https://www.facebook.com/reel/123/", "https://www.instagram.com/reel/123/"])
def test_normal_quality_selection(url):
    message = SimpleNamespace(text=url, answer=AsyncMock())
    status = SimpleNamespace(edit_text=AsyncMock())
    message.answer.return_value = status
    info = {"title": "Public media", "media_type": "video", "duration": 12, "formats": [
        {"format_id": "720", "resolution": "1280x720", "has_video": True, "has_audio": True,
         "extension": "mp4", "filesize": 1000}]}
    with patch.dict(main.PENDING_SELECTIONS, {}, clear=True), \
         patch.object(main, "get_media_info", AsyncMock(return_value=info)) as lookup:
        asyncio.run(main.download_handler(message))
        lookup.assert_awaited_once_with(url)
        selection, = main.PENDING_SELECTIONS.values()
        assert selection["source_url"] == url
        assert status.edit_text.await_args.kwargs["reply_markup"] is not None
