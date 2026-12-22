"""Exercise the actual customer UI and operator delivery without calling Telegram."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import main, runtime_config
from app.handlers import media_tools
from app.middleware.interface import ui_language
from app.services import instagram_alerts as incidents
from app.services.backend import BackendAPIError
from app.tool_texts import TOOL_TEXTS


URL = "https://www.instagram.com/reel/Example123/?opaque=sensitive123"
ROUTES = {"enabled": True, "chat_id": -1001234567890, "topics": {"monitoring": 91, "support": 92}}


@pytest.fixture
def operator(monkeypatch):
    sender = SimpleNamespace(id=456, send_message=AsyncMock())
    redis = SimpleNamespace(set=AsyncMock(return_value=True))
    alerts = incidents.InstagramAlerts()
    alerts.bind(sender, redis)
    routes = AsyncMock(return_value=ROUTES)
    monkeypatch.setattr(incidents, "notification_routes", routes)
    monkeypatch.setattr(main, "instagram_alerts", alerts)
    monkeypatch.setattr(media_tools, "instagram_alerts", alerts)
    monkeypatch.setattr(runtime_config, "_cache", {})
    return SimpleNamespace(bot=sender, redis=redis, alerts=alerts, routes=routes)


async def finish(op):
    await asyncio.gather(*list(op.alerts.tasks.values()))


@pytest.mark.asyncio
@pytest.mark.parametrize("language,expected", [("fa", "یک ساعت"), ("en", "an hour")])
async def test_real_metadata_error_hides_details_and_only_notifies_monitoring(operator, monkeypatch, language, expected):
    progress = SimpleNamespace(edit_text=AsyncMock())
    message = SimpleNamespace(text=URL, from_user=SimpleNamespace(id=300001234),
                              answer=AsyncMock(return_value=progress))
    monkeypatch.setattr(main, "register_telegram_user", AsyncMock(return_value={}))
    monkeypatch.setattr(main, "get_download_entitlement", AsyncMock(return_value={}))
    error = BackendAPIError(status_code=503, detail={"code": "instagram_rate_limited",
        "retry_after": 355, "message": "Do not forward " + URL})
    monkeypatch.setattr(main, "get_media_info", AsyncMock(side_effect=error))
    token = ui_language.set(language)
    try:
        await main.download_handler(message)
        await finish(operator)
    finally:
        ui_language.reset(token)
    progress.edit_text.assert_awaited_once()
    body = progress.edit_text.await_args.args[0]
    assert body == TOOL_TEXTS["error_instagram_rate_limited"][language] and expected in body
    for private in ("❌", "⚠", "خطا", "محدود", "اینستاگرام", "instagram", "355", "429", "sensitive123"):
        assert private not in body.lower()
    operator.bot.send_message.assert_awaited_once()
    sent = operator.bot.send_message.await_args.kwargs
    assert sent["chat_id"] == ROUTES["chat_id"] and sent["message_thread_id"] == 91
    assert sent["parse_mode"] is None
    assert all(term in sent["text"] for term in ("instagram_rate_limited", "429", "metadata", "355"))
    assert not any(term in str(sent) for term in ("sensitive123", "300001234", "Do not forward", "Example123"))


@pytest.mark.asyncio
async def test_worker_stops_polling_and_reports_job_privately(operator, monkeypatch):
    status = SimpleNamespace(edit_text=AsyncMock())
    job = {"id": 129, "status": "failed", "error_message": "instagram_rate_limited", "source_url": URL}
    monkeypatch.setattr(main, "get_download_job", AsyncMock(return_value=job))
    assert await main.wait_for_download(129, status, "720p") == job
    await finish(operator)
    assert status.edit_text.await_args.args[0] == main.download_error_text(RuntimeError("instagram_rate_limited"))
    report = operator.bot.send_message.await_args.kwargs["text"]
    assert "worker" in report and "129" in report and URL not in report


@pytest.mark.asyncio
async def test_response_is_independent_of_routing_and_send_failures(operator):
    operator.routes.side_effect = RuntimeError("offline")
    status = SimpleNamespace(edit_text=AsyncMock())
    assert await main._instagram_notice(status, "instagram_backup_limit", "admission")
    await finish(operator)
    status.edit_text.assert_awaited_once()
    operator.bot.send_message.assert_not_awaited()
    operator.routes.side_effect = None
    operator.bot.send_message.side_effect = RuntimeError("failed")
    await media_tools.show_result(status, 123, "test", {"kind": "music", "status": "failed",
                                                       "error_code": "instagram_backup_unavailable"})
    await finish(operator)
    assert status.edit_text.await_args.args[0] == media_tools.friendly_error("instagram_backup_unavailable")
    operator.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("routes", [
    {**ROUTES, "enabled": False}, {**ROUTES, "topics": {"support": 92}}, {**ROUTES, "chat_id": 321},
])
async def test_missing_or_disabled_route_never_falls_back_to_general_or_a_private_chat(operator, routes):
    operator.routes.return_value = routes
    operator.alerts.report("instagram_rate_limited", "worker")
    await finish(operator)
    operator.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_burst_and_restart_cannot_repeat_an_alert_for_every_user(operator):
    for delay in range(500, 300, -1):
        operator.alerts.report("instagram_rate_limited", "metadata", retry_after=delay)
    await finish(operator)
    operator.redis.set.assert_awaited_once()
    assert operator.redis.set.await_args.kwargs == {"nx": True, "ex": 900}
    first = operator.redis.set.await_args.args[0]
    await operator.alerts.close()
    operator.alerts.bind(operator.bot, operator.redis)
    operator.redis.set.return_value = False
    operator.alerts.report("instagram_rate_limited", "metadata", retry_after=210)
    await finish(operator)
    assert first == operator.redis.set.await_args.args[0]
    operator.bot.send_message.assert_awaited_once()


def test_legacy_429_is_scoped_to_instagram_and_not_to_other_hosts_or_quotas():
    error = RuntimeError("HTTP Error 429: Too Many Requests")
    assert incidents.instagram_code(error, URL) == "instagram_rate_limited"
    assert incidents.instagram_code(error, "https://instagram.com.example.org/video") is None
    assert incidents.instagram_code(error, "https://www.youtube.com/") is None
    assert incidents.instagram_code("daily_download_limit_reached", URL) is None
    assert incidents.instagram_code("HTTP Error 404", URL) is None
