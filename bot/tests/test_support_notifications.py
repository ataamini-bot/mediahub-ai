import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.middleware.interface import ui_language
from app.runtime_config import clear_runtime_configuration_cache
from app.services import topic_delivery as delivery


TICKET = {
    "id": 123, "category": "download", "status": "new", "plan_name": "Pro",
    "user": {"telegram_id": 900, "first_name": "Example", "username": "example"},
    "messages": [{"body": "Earlier message"}, {"body": "Latest <b>literal</b> & text"}],
    "recipients": [101, 102, 101], "recipient_languages": {"101": "fa", "102": "en"},
}


@pytest.fixture
def setup(monkeypatch):
    clear_runtime_configuration_cache()
    monkeypatch.setattr(delivery, "runtime_configuration", AsyncMock(return_value={}))
    monkeypatch.setattr(delivery, "notification_routes", AsyncMock(return_value={"enabled": False}))
    patch = AsyncMock()
    monkeypatch.setattr(delivery, "_payment_request", patch)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=17)),
                          send_photo=AsyncMock(), send_voice=AsyncMock())
    yield bot, patch
    clear_runtime_configuration_cache()


@pytest.mark.asyncio
async def test_private_tickets_do_not_require_a_topic_and_use_each_admins_language(setup):
    bot, patch = setup
    token = ui_language.set("en")
    try:
        assert await delivery.send_support_notification(bot, TICKET, initial=True)
        assert ui_language.get() == "en"
    finally:
        ui_language.reset(token)
    calls = [call.kwargs for call in bot.send_message.await_args_list]
    assert [call["chat_id"] for call in calls] == [101, 102]
    assert "تیکت پشتیبانی جدید" in calls[0]["text"]
    assert "New support ticket #123" in calls[1]["text"]
    for call in calls:
        assert "Latest <b>literal</b> & text" in call["text"]
        assert "Earlier" not in call["text"]
        assert call["parse_mode"] is None and "message_thread_id" not in call
        actions = {button.callback_data for row in call["reply_markup"].inline_keyboard for button in row}
        assert actions == {"support_admin:reply:123", "support_admin:close:123", "admin:support:ticket:123"}
    patch.assert_not_called()


@pytest.mark.asyncio
async def test_blocked_administrator_and_unavailable_topic_do_not_block_other_alerts(setup, monkeypatch):
    bot, _ = setup
    async def send(**kwargs):
        if kwargs["chat_id"] == 101:
            raise RuntimeError("blocked")
        return SimpleNamespace(message_id=18)
    bot.send_message.side_effect = send
    monkeypatch.setattr(delivery, "notification_routes", AsyncMock(side_effect=RuntimeError("offline")))
    assert await delivery.send_support_notification(bot, TICKET)
    assert bot.send_message.await_count == 2
    assert "New user reply" in bot.send_message.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_attachment_arrives_as_reply_to_each_private_notification(setup):
    bot, _ = setup
    ticket = copy.deepcopy(TICKET)
    ticket["messages"].append({"body": None, "file_type": "voice", "telegram_file_id": "voice-fixture"})
    assert await delivery.send_support_notification(bot, ticket)
    assert bot.send_voice.await_count == 2
    for call in bot.send_voice.await_args_list:
        assert call.kwargs["voice"] == "voice-fixture"
        assert call.kwargs["reply_parameters"].message_id == 17
        assert "message_thread_id" not in call.kwargs


@pytest.mark.asyncio
async def test_attachment_or_topic_bookkeeping_failure_keeps_delivered_status(setup, monkeypatch):
    bot, patch = setup
    ticket = copy.deepcopy(TICKET)
    ticket["messages"] = [{"file_type": "photo", "telegram_file_id": "photo-fixture"}]
    bot.send_photo.side_effect = RuntimeError("bad file")
    monkeypatch.setattr(delivery, "notification_routes", AsyncMock(return_value={
        "enabled": True, "chat_id": -100123, "topics": {"support": 42}}))
    patch.side_effect = RuntimeError("backend unavailable")
    assert await delivery.send_support_notification(bot, ticket, initial=True)
    assert bot.send_message.await_count == 3 and bot.send_photo.await_count == 3
    assert bot.send_message.await_args.kwargs["message_thread_id"] == 42
    assert patch.await_args.kwargs["payload"]["admin_chat_id"] == -100123


@pytest.mark.asyncio
async def test_empty_private_recipients_still_use_configured_topic(setup, monkeypatch):
    bot, _ = setup
    ticket = {**TICKET, "recipients": [False, -100123, "101", 0]}
    assert not await delivery.send_support_notification(bot, ticket)
    bot.send_message.assert_not_called()
    monkeypatch.setattr(delivery, "notification_routes", AsyncMock(return_value={
        "enabled": True, "chat_id": -100123, "topics": {"support": 42}}))
    assert await delivery.send_support_notification(bot, ticket)
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_custom_copy_and_long_emoji_are_safe_plain_text(setup, monkeypatch):
    from app import runtime_config
    bot, _ = setup
    runtime_config._cache["fa"] = (float("inf"), {"tool_texts": {
        "support_private_reply": "درخواست #{ticket_id}: {body} {body} {body}"}})
    ticket = copy.deepcopy(TICKET)
    ticket["recipients"] = [101]
    ticket["messages"] = [{"body": "🎵<&" * 4000}]
    assert await delivery.send_support_notification(bot, ticket)
    text = bot.send_message.await_args.kwargs["text"]
    assert text.startswith("درخواست #123:")
    assert len(text.encode("utf-16-le")) <= 3900 * 2
    assert text.endswith("…")
    assert text.count("نام کاربری: @example") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", [True, False])
@pytest.mark.parametrize("username,display", [("User_9", "@User_9"), (None, "—")])
async def test_sender_in_private_alerts_topic_and_details(setup, monkeypatch, initial, username, display):
    from app.handlers.experience import _ticket_detail_text

    bot, _ = setup
    monkeypatch.setattr(delivery, "notification_routes", AsyncMock(return_value={
        "enabled": True, "chat_id": -100123, "topics": {"support": 42}}))
    ticket = copy.deepcopy(TICKET)
    ticket["user"]["username"] = username
    ticket["status"] = "new" if initial else "in_progress"
    assert await delivery.send_support_notification(bot, ticket, initial=initial)
    sent = {call.kwargs["chat_id"]: call.kwargs for call in bot.send_message.await_args_list}
    assert set(sent) == {101, 102, -100123}
    assert sent[-100123]["message_thread_id"] == 42
    for chat_id in (101, -100123):
        text = sent[chat_id]["text"]
        assert f"کاربر: 900\nنام کاربری: {display}\nموضوع:" in text
        assert text.count("نام کاربری:") == 1
        assert "وضعیت: " + ("جدید" if initial else "در حال بررسی") in text
    text = sent[102]["text"]
    assert f"User: 900\nUsername: {display}\nSubject:" in text
    assert text.count("Username:") == 1
    assert f"Status: {ticket['status']}\nPlan: Pro" in text
    assert f"User: <code>900</code>\nUsername: {display}\nSubject:" in _ticket_detail_text(ticket, "en")
    token = ui_language.set("fa")
    try:
        assert f"کاربر: <code>900</code>\nنام کاربری: {display}\nموضوع:" in _ticket_detail_text(ticket, "fa")
    finally:
        ui_language.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("custom,expected", [
    ("User: {telegram_id}\nSubject: {category}", "User: 900\nUsername: @example\nSubject:"),
    ("ID {telegram_id}\nHandle: @{username}", "ID 900\nHandle: @example"),
    ("ID {telegram_id}\n🔗 {username}", "ID 900\n🔗 @example"),
    ("{{username}} ID {telegram_id}", "{username} ID 900\nUsername: @example"),
])
async def test_custom_template_inserts_only_missing_username(setup, custom, expected):
    from app import runtime_config

    bot, _ = setup
    runtime_config._cache["en"] = (float("inf"), {"tool_texts": {"support_private_new": custom + "\n{body}"}})
    ticket = copy.deepcopy(TICKET)
    ticket["recipients"] = [102]
    ticket["user"]["username"] = "@example"
    ticket["messages"] = [{"body": "Username: @other {username} <test>"}]
    assert await delivery.send_support_notification(bot, ticket, initial=True)
    text = bot.send_message.await_args.kwargs["text"]
    assert expected in text and text.count("@example") == 1
    assert "@@example" not in text
    assert text.endswith("Username: @other {username} <test>")


@pytest.mark.asyncio
@pytest.mark.parametrize("initial,username", [(True, "Fresh_name"), (False, None)])
async def test_support_uses_current_telegram_sender_even_when_username_is_removed(
    setup, monkeypatch, initial, username
):
    from app.handlers import experience
    from app.runtime_config import fallback_configuration
    from app.services import backend

    bot, _ = setup
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=900, username=username), bot=bot, answer=AsyncMock(),
        photo=None, document=None, video=None, voice=None, text="Help", caption=None,
    )
    state = SimpleNamespace(clear=AsyncMock(), get_data=AsyncMock(return_value={
        "support_ticket_id": 123, "support_category": "download"}))
    monkeypatch.setattr(experience, "_user_and_configuration", AsyncMock(
        return_value=({"username": "Old_name"}, fallback_configuration("en"))))
    request = AsyncMock(return_value=TICKET)
    monkeypatch.setattr(backend, "_payment_request", request)
    monkeypatch.setattr(experience, "send_support_notification", AsyncMock(return_value=True))
    handler = experience.receive_support_message if initial else experience.receive_user_ticket_reply
    await handler(message, state)
    assert request.await_args.args == ("POST", "/support/tickets" if initial else "/support/tickets/123/reply")
    payload = request.await_args.kwargs["payload"]
    assert payload["telegram_id"] == 900 and payload["username"] == username
    state.clear.assert_awaited_once()
