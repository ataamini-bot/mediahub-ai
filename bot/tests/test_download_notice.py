"""Public error copy must not include the underlying media extractor response."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import Message

from app import main
from app.handlers import conversion
from app.middleware.interface import ui_language
from app.services.backend import BackendAPIError
from app.state.pending import PENDING_SELECTIONS

URL = "https://youtu.be/403test0000?si=opaque"
RAW = ("Failed to extract media information: ERROR: [youtube] 403test0000: "
       "Sign in to confirm you’re not a bot. Use --cookies-from-browser "
       "https://example.invalid/secret?token=hidden")
FA = ("🔄 <b>سرور دانلود در حال به‌روزرسانی است</b>\n\n"
      "لطفاً کمی بعد دوباره تلاش کنید.\nاز شکیبایی شما سپاسگزاریم. 💙")
EN = ("🔄 <b>The download server is being updated</b>\n\n"
      "Please try again later.\nThank you for your patience. 💙")


def cb(data):
    message = MagicMock(spec=Message)
    message.chat = SimpleNamespace(type="private", id=42)
    message.answer = AsyncMock()
    message.edit_text = AsyncMock()
    return SimpleNamespace(id="cb", data=data, message=message, from_user=SimpleNamespace(id=42),
                           answer=AsyncMock())


@pytest.fixture(params=["fa", "en"])
def notice(monkeypatch, request):
    token = ui_language.set(request.param)
    for action in ("register_telegram_user", "get_download_entitlement", "create_download_job",
                   "send_downloaded_file", "get_download_job"):
        monkeypatch.setattr(main, action, AsyncMock(return_value={}))
    try:
        yield FA if request.param == "fa" else EN
    finally:
        ui_language.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("url,detail", [
    (URL, RAW),
    ("https://www.youtube.com/watch?v=403test0000", RAW.replace("’", "'")),
    (URL, {"code": "youtube_human_check"}),
    (URL, {"message": RAW}),
    ("https://www.facebook.com/reel/123/", "ERROR: [facebook] Please log in: token=private"),
    ("https://x.com/u/status/123", {"message": "<html>private upstream error</html>"}),
    ("https://www.instagram.com/reel/123/", "Failed to extract media information: HTTP Error 500"),
])
async def test_link_lookup(monkeypatch, notice, url, detail, capsys):
    status = SimpleNamespace(edit_text=AsyncMock())
    message = SimpleNamespace(text=url, from_user=SimpleNamespace(id=42), answer=AsyncMock(return_value=status))
    monkeypatch.setattr(main, "get_media_info", AsyncMock(side_effect=BackendAPIError(status_code=400, detail=detail)))
    await main.download_handler(message)
    main.get_media_info.assert_awaited_once()
    main.create_download_job.assert_not_awaited()
    status.edit_text.assert_awaited_once_with(notice, parse_mode="HTML", reply_markup=None)
    log = capsys.readouterr().out
    assert "stage=metadata" in log
    assert all(s not in log for s in ("403test0000", "opaque", "cookies", "example.invalid", "token=", "private"))


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [RAW, "youtube_human_check", RAW.replace("you’re", "you are")])
async def test_login_is_terminal_even_with_403_in_id(notice, raw, capsys, monkeypatch):
    bot = cb("video_os:sample:android")
    job = {"id": 12, "status": "failed", "source_url": URL, "error_message": raw}
    main.get_download_job.return_value = job
    main.create_download_job.return_value = {"id": 12}
    selection = {"source_url": URL, "sizes": {720: 2000, 360: 800}, "device_height": 720}
    before = set(PENDING_SELECTIONS)
    monkeypatch.setitem(PENDING_SELECTIONS, "sample", selection)
    monkeypatch.setattr(main, "_selection_for_callback", AsyncMock(return_value=selection))
    await main.video_device_callback(bot)
    main.get_download_job.assert_awaited_once()
    main.send_downloaded_file.assert_not_awaited()
    assert set(PENDING_SELECTIONS) == before
    assert bot.message.edit_text.await_args.args[0] == notice
    assert bot.message.edit_text.await_args.kwargs["reply_markup"] is None
    assert "HUMAN_CHECK stage=worker" in capsys.readouterr().out


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["download_again:12", "download_compatible:12", "download_more:audio:12",
                                    "download_more:cover:12", "download_more:description:12"])
async def test_followups_sent_as_new_message(monkeypatch, notice, action):
    bot = cb(action)
    monkeypatch.setattr(main, "_download_actions_allowed", AsyncMock(return_value=True))
    main.get_download_job.return_value = {"status": "completed", "source_url": URL}
    monkeypatch.setattr(main, "get_media_info", AsyncMock(side_effect=RuntimeError(RAW)))
    handler = main.download_more_callback if "more" in action else main.download_again_callback
    await handler(bot)
    main.create_download_job.assert_not_awaited()
    bot.message.answer.assert_awaited_once_with(notice, parse_mode="HTML", reply_markup=None)
    bot.message.edit_text.assert_not_awaited()
    assert (42, 12) not in main.REPEAT_DOWNLOADS


@pytest.mark.asyncio
async def test_audio_selector(monkeypatch, notice):
    bot = cb("audio:format:test:mp3")
    selection = {"source_url": URL}
    monkeypatch.setitem(PENDING_SELECTIONS, "test", selection)
    monkeypatch.setattr(main, "_selection_for_callback", AsyncMock(return_value=selection))
    main.create_download_job.side_effect = BackendAPIError(status_code=400, detail=RAW)
    await main.audio_format_callback(bot)
    assert bot.message.edit_text.await_args.args[0] == notice
    main.send_downloaded_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_cached_preview_still_works(monkeypatch, notice, capsys):
    monkeypatch.setattr(main, "get_media_info", AsyncMock(side_effect=RuntimeError(RAW)))
    selection = {"source_url": URL, "media_info": {"title": "Original"}}
    assert await main._selection_media_info(selection) == {"title": "Original"}
    log = capsys.readouterr().out
    assert "HUMAN_CHECK stage=refresh" in log and "cookies" not in log
    selection.pop("media_info")
    with pytest.raises(RuntimeError):
        await main._selection_media_info(selection)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError(RAW), BackendAPIError(status_code=502, detail=RAW)])
async def test_conversion_keeps_backend_details_private(monkeypatch, notice, error):
    bot = cb("convert:format:test:mp3")
    state = SimpleNamespace(clear=AsyncMock(), get_data=AsyncMock(return_value={
        "conversion_token": "test", "has_audio": True, "has_video": True, "source_ref": "upload:test"}))
    monkeypatch.setattr(conversion, "create_download_job", AsyncMock(side_effect=error))
    monkeypatch.setattr(conversion, "_download_runtime", {"download_error_text": main.download_error_text,
                                                        "download_error_markup": main.download_error_markup})
    await conversion.choose_conversion_format(bot, state)
    assert bot.message.edit_text.await_args.args[0] == notice.replace("<b>", "").replace("</b>", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [URL, "https://www.facebook.com/reel/12345/", "https://www.instagram.com/reel/123/",
                                 "https://www.tiktok.com/@demo/video/12", "https://x.com/demo/status/123",
                                 "https://www.threads.com/@user/post/abcd", "https://soundcloud.com/test/demo"])
async def test_regular_picker_unchanged(monkeypatch, notice, url):
    status = SimpleNamespace(edit_text=AsyncMock())
    message = SimpleNamespace(text=url, from_user=SimpleNamespace(id=42), answer=AsyncMock(return_value=status))
    info = {"title": "Demo", "media_type": "video", "duration": 12, "formats": [
        {"format_id": "720", "resolution": "1280x720", "has_video": True, "has_audio": True, "extension": "mp4", "filesize": 1000}]}
    monkeypatch.setattr(main, "get_media_info", AsyncMock(return_value=info))
    before = set(PENDING_SELECTIONS)
    try:
        await main.download_handler(message)
        main.get_media_info.assert_awaited_once_with(url)
        token, = set(PENDING_SELECTIONS) - before
        assert PENDING_SELECTIONS[token]["source_url"] == url
        assert PENDING_SELECTIONS[token]["sizes"] == {720: 1000}
        assert status.edit_text.await_args.kwargs["reply_markup"] is not None
    finally:
        for key in set(PENDING_SELECTIONS) - before:
            PENDING_SELECTIONS.pop(key)


def test_user_guidance(notice):
    for detail in ["Unsupported URL", "Private video", "download_file_size_limit_exceeded",
                   {"code": "download_queue_full"}, {"code": "daily_download_limit_reached", "limit": 5, "used": 5}]:
        msg = main.download_error_text(BackendAPIError(status_code=400, detail=detail), formatted=True)
        assert msg and msg != notice


@pytest.mark.asyncio
async def test_redownload_preserves_ig_notification_and_does_not_duplicate_status(notice, monkeypatch):
    from unittest.mock import Mock
    bot = cb("download_again:12")
    status = SimpleNamespace(edit_text=AsyncMock())
    bot.message.answer.return_value = status
    url = "https://www.instagram.com/reel/123/"
    main.get_download_job.return_value = {"status": "completed", "source_url": url}
    monkeypatch.setattr(main, "get_media_info", AsyncMock(return_value={}))
    monkeypatch.setattr(main, "_download_actions_allowed", AsyncMock(return_value=True))
    main.create_download_job.side_effect = BackendAPIError(
        status_code=503, detail={"code": "instagram_rate_limited", "retry_after": 15})
    monkeypatch.setattr(main.instagram_alerts, "report", Mock())
    await main.download_again_callback(bot)
    main.instagram_alerts.report.assert_called_once_with("instagram_rate_limited", "admission",
                                                         retry_after=15, job_id=None)
    bot.message.answer.assert_awaited_once()
    status.edit_text.assert_awaited_once()
    assert "instagram_rate_limited" not in status.edit_text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["entitlement", "upload"])
async def test_upload_keeps_server_details_private(notice, monkeypatch, tmp_path, stage):
    message = SimpleNamespace(from_user=SimpleNamespace(id=42), bot=object(), answer=AsyncMock())
    item = SimpleNamespace(file_id="placeholder")
    monkeypatch.setattr(conversion, "_attachment", lambda _: (item, "clip.mp4", 1024))
    monkeypatch.setattr(conversion, "DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(conversion, "_download_runtime", {
        "download_error_text": main.download_error_text,
        "download_error_markup": main.download_error_markup,
    })
    monkeypatch.setattr(conversion, "register_telegram_user", AsyncMock(return_value={}))
    error = BackendAPIError(status_code=403, detail={"message": RAW})
    check = AsyncMock(return_value={}, side_effect=error if stage == "entitlement" else None)
    fetch = AsyncMock(side_effect=RuntimeError(RAW))
    monkeypatch.setattr(conversion, "get_download_entitlement", check)
    monkeypatch.setattr(conversion, "_download_telegram_file", fetch)
    await conversion.receive_conversion_media(message, AsyncMock())
    message.answer.assert_awaited_once()
    assert message.answer.await_args.args[0] == notice.replace("<b>", "").replace("</b>", "")
    assert fetch.await_count == int(stage == "upload")
    assert not list(tmp_path.rglob("*.mp4"))


@pytest.mark.asyncio
async def test_verification_during_polling_is_not_retried(notice, monkeypatch, capsys):
    bot = cb("video_os:sample:android")
    selection = {"source_url": URL, "sizes": {720: 2000, 360: 800}, "device_height": 720}
    monkeypatch.setitem(PENDING_SELECTIONS, "sample", selection)
    monkeypatch.setattr(main, "_selection_for_callback", AsyncMock(return_value=selection))
    monkeypatch.setattr(main, "MAX_WAIT_TIME", main.POLL_INTERVAL)
    main.create_download_job.return_value = {"id": 9}
    main.get_download_job.side_effect = BackendAPIError(status_code=403, detail=RAW)
    await main.video_device_callback(bot)
    main.get_download_job.assert_awaited_once_with(9)
    main.send_downloaded_file.assert_not_awaited()
    assert bot.message.edit_text.await_args.args[0] == notice
    assert bot.message.edit_text.await_args.kwargs["reply_markup"] is None
    assert "cookies" not in capsys.readouterr().out


@pytest.mark.asyncio
async def test_ordinary_format_retry_remains_available(notice, monkeypatch):
    bot = cb("video_os:sample:android")
    selection = {"source_url": URL, "sizes": {720: 2000, 360: 800}, "device_height": 720}
    monkeypatch.setitem(PENDING_SELECTIONS, "sample", selection)
    monkeypatch.setattr(main, "_selection_for_callback", AsyncMock(return_value=selection))
    main.create_download_job.side_effect = RuntimeError("HTTP Error 403 https://example.invalid/?token=test")
    before = set(PENDING_SELECTIONS) - {"sample"}
    try:
        await main.video_device_callback(bot)
        edit = bot.message.edit_text.await_args
        assert edit.args[0] == notice and edit.kwargs["reply_markup"] is not None
        token, = set(PENDING_SELECTIONS) - before
        assert PENDING_SELECTIONS[token]["sizes"] == {360: 800}
    finally:
        for key in set(PENDING_SELECTIONS) - before:
            PENDING_SELECTIONS.pop(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["submission", "poll", "worker"])
async def test_music_download_verification_never_sends_a_file(notice, monkeypatch, stage):
    from uuid import uuid4

    from app.handlers import media_tools

    message = SimpleNamespace(answer=AsyncMock(), edit_text=AsyncMock(), video=None)
    message.answer.return_value = message
    monkeypatch.setattr(media_tools, "access", AsyncMock(return_value=True))
    monkeypatch.setattr(conversion, "_download_runtime", {
        "wait_for_download": main.wait_for_download,
        "send_downloaded_file": main.send_downloaded_file,
    })
    post = AsyncMock(return_value={"id": 99})
    monkeypatch.setattr(media_tools, "_payment_request", post)
    if stage == "submission":
        post.side_effect = BackendAPIError(status_code=403, detail={"message": RAW})
    elif stage == "poll":
        main.get_download_job.side_effect = RuntimeError(RAW)
    else:
        main.get_download_job.return_value = {"status": "failed", "error_message": RAW}
    row = {"kind": "music", "status": "completed", "result": {"candidates": [{"duration": 120}]}}
    await media_tools.run_track_download(message, 42, uuid4().hex, 0, "mp3", row=row)
    final = message.answer if stage == "submission" else message.edit_text
    from app.utils.download_notice import source_notice
    assert final.await_args.args[0] == source_notice(RAW, ui_language.get(), formatted=True, stage="music_download")
    post.assert_awaited_once()
    main.send_downloaded_file.assert_not_awaited()
    assert not media_tools._song_downloads_in_progress


@pytest.mark.asyncio
async def test_music_recognition_reports_verification_without_an_extractor_error(notice):
    from app.handlers import media_tools

    message = SimpleNamespace(answer=AsyncMock(), edit_text=AsyncMock(), video=None)
    row = {"kind": "music", "status": "failed", "error_code": "youtube_human_check"}
    await media_tools.show_result(message, 42, "unused", row)
    body = message.edit_text.await_args.args[0]
    assert body == notice.replace("<b>", "").replace("</b>", "")
