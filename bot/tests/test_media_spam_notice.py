import pytest
from app import main
from app.handlers.media_tools import friendly_error
from app.services.backend import BackendAPIError
from app.middleware.interface import ui_language
from app.admin_runtime_settings import RUNTIME_SETTINGS


@pytest.mark.parametrize("language,expected",[("fa","17 ثانیه"),("en","17 seconds")])
def test_rate_limit_notice(language,expected):
    token=ui_language.set(language)
    try:
        exc=BackendAPIError(status_code=429, detail={"code":"media_rate_limited","retry_after":17})
        assert expected in main.download_error_text(exc)
        assert ("60 seconds" if language == "en" else "60 ثانیه") in friendly_error("media_rate_limited")
        items=[x for x in RUNTIME_SETTINGS if x.key.startswith("downloads.spam_")]
        assert len(items)==3
        assert all(x.minimum == 0 and x.maximum == 120 for x in items)
        if language == "en":
            assert all("per minute" in x.label for x in items)
    finally:
        ui_language.reset(token)


@pytest.mark.asyncio
async def test_rate_limited_replay_preserves_uncertain_handoff(monkeypatch, tmp_path):
    from app.handlers import media_tools as tools
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    request_id=uuid4().hex
    monkeypatch.setattr(tools, "ROOT", tmp_path)
    path=tools.tool_folder(42,request_id)
    path.mkdir()
    (path/"input").write_bytes(b"synthetic")
    data={"tool_request_id":request_id,"tool_owner":42,"tool_kind":"music","tool_queued":True}
    state=SimpleNamespace(get_data=AsyncMock(return_value=data),update_data=AsyncMock(),set_state=AsyncMock(),clear=AsyncMock())
    message=SimpleNamespace(answer=AsyncMock())
    monkeypatch.setattr(tools,"access",AsyncMock(return_value=True))
    monkeypatch.setattr(tools,"_payment_request",AsyncMock(side_effect=BackendAPIError(
        status_code=429,detail={"code":"media_rate_limited","retry_after":17})))
    await tools.submit_tool(message,42,state,request_id)
    assert (path/"input").exists()
    state.clear.assert_not_awaited()
    assert message.answer.await_args.kwargs["reply_markup"] is not None
