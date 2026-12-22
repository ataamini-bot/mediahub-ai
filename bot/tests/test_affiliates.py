import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.methods import SendMessage
from aiogram.types import Chat

from app import main
from app.handlers import affiliates
from app.keyboards.admin import build_admin_home_keyboard
from app.middleware.interface import FINAL, InterfaceRequests, ui_actor, ui_language, ui_state
from app.services.backend import referral_code
from tests.test_admin_navigation import ui
from tests.test_credit import message


ITEM = {"id": 11, "name": "Creator <sample>", "telegram_id": 56789, "active": True, "code": "AbC_def-01234567",
        "rate_bps": 1250, "purchase_limit": 5, "version": 1, "referrals": 7,
        "totals": {"IRT": {"orders": 2, "sales": "800", "earned": "100", "paid": "50", "due": "50"}},
        "recent": [], "settlements": []}


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(Bot, "me", AsyncMock(return_value=SimpleNamespace(username="Demo123Bot")))
    monkeypatch.setattr(affiliates, "get_admin_context", AsyncMock(
        return_value={"is_admin": True, "permissions": ["affiliates.manage"]}))
    response = AsyncMock(return_value=ITEM)
    monkeypatch.setattr(affiliates, "_payment_request", response)
    # Telegram sends the wrapped callback, not the raw privileged action.
    redis = main.dp.storage.redis
    gates = {}
    monkeypatch.setattr(redis, "set", AsyncMock(side_effect=lambda k, v, **kw: gates.update({k: v})))
    monkeypatch.setattr(redis, "get", AsyncMock(side_effect=lambda k: gates.get(k)))
    monkeypatch.setattr(redis, "getdel", AsyncMock(side_effect=lambda k: gates.pop(k, None)))
    return response


async def confirmation_button(ui):
    tokens = ui_actor.set(ui.user.id), ui_state.set(ui.state)
    try:
        send = AsyncMock(return_value=message(message_id=10))
        await InterfaceRequests(main.dp.storage.redis)(send, None, SendMessage(
            chat_id=ui.user.id, text="Review", reply_markup=ui.answer.await_args.kwargs["reply_markup"]))
        gate = send.await_args.args[1].reply_markup.inline_keyboard[0][0].callback_data
        assert gate.startswith("gate:")
        return gate
    finally:
        ui_actor.reset(tokens[0])
        ui_state.reset(tokens[1])


@pytest.mark.parametrize("mode,limit", [("first", 1), ("custom", 5), ("all", None)])
def test_private_admin_wizard_and_deep_link(ui, api, mode, limit):
    async def run():
        await ui.dispatch(callback="affiliate:new")
        await ui.dispatch(text="Creator <sample>")
        await ui.dispatch(text="۵۶۷۸۹")
        await ui.dispatch(text="۱۲٫۵٪")
        await ui.dispatch(callback=f"affiliate:cap:{mode}")
        if mode == "custom":
            await ui.dispatch(text="0")
            assert await ui.state.get_state() == affiliates.Form.limit.state
            await ui.dispatch(text="۵")
        assert await ui.state.get_state() == affiliates.Form.review.state
        assert "&lt;sample&gt;" in ui.answer.await_args.args[0]
        gate = await confirmation_button(ui)
        await ui.dispatch(callback="affiliate:confirm")
        api.assert_not_awaited()
        await ui.dispatch(callback=gate)
        assert api.await_args_list[0].args == ("POST", "/admin/affiliates")
        assert api.await_args_list[0].kwargs["payload"] == {
            "name": ITEM["name"], "telegram_id": 56789, "active": True, "rate_bps": 1250,
            "purchase_limit": limit, "actor_telegram_id": ui.user.id, "expected_version": 0}
        assert "https://t.me/Demo123Bot?start=aff_AbC_def-01234567" in ui.answer.await_args.args[0]
        assert await ui.state.get_state() is None
        await ui.dispatch(callback=gate)
        assert sum(c.args[0] == "POST" for c in api.await_args_list) == 1
    asyncio.run(run())


def test_revoking_partner_permission_blocks_commit(ui, api):
    async def run():
        await ui.dispatch(callback="affiliate:mode:11")
        await ui.dispatch(callback="affiliate:cap:all")
        gate = await confirmation_button(ui)
        affiliates.get_admin_context.return_value = {"is_admin": True, "permissions": ["payments.review"]}
        await ui.dispatch(callback=gate)
        assert affiliates.get_admin_context.await_count == 3
        assert [c.args[0] for c in api.await_args_list] == ["GET"]
    asyncio.run(run())


def test_manual_settlement_uses_preview_and_rechecks_access(ui, api):
    async def run():
        await ui.dispatch(callback="affiliate:settle:11:IRT")
        assert "50" in ui.answer.await_args.args[0]
        await ui.dispatch(callback=await confirmation_button(ui))
        post = api.await_args_list[1]
        assert post.args == ("POST", "/admin/affiliates/11/settlements")
        assert post.kwargs["payload"] == {"actor_telegram_id": ui.user.id, "currency": "IRT",
                                          "previous_paid": "50", "earned_to_date": "100"}
    asyncio.run(run())


def test_first_page_access_and_bound_confirmation():
    def first_page(permissions, superadmin=False):
        markup = build_admin_home_keyboard(permissions, is_superadmin=superadmin)
        return {b.callback_data for row in markup.inline_keyboard[:7] for b in row}
    assert affiliates.HOME in first_page(set(), True)
    assert "admin:settings" in first_page(set(), True)
    assert affiliates.HOME in first_page({"affiliates.manage"})
    assert affiliates.HOME not in first_page({"coupons.manage"})
    assert FINAL.fullmatch("affiliate:confirm")


def test_only_valid_private_start_can_supply_attribution():
    payload = "/start aff_" + ITEM["code"]
    assert referral_code(message(text=payload)) == ITEM["code"]
    assert referral_code(message(text="/start@Demo123Bot aff_" + ITEM["code"])) == ITEM["code"]
    assert referral_code(message(text=payload, chat=Chat(id=-100, type="supergroup"))) is None
    for text in ("/start", "/start aff_bad", "forward " + payload, payload + " more", "/menu aff_" + ITEM["code"]):
        assert referral_code(message(text=text)) is None


@pytest.mark.parametrize("value", ["0", "-1", "100.01", "2.345", "nan", "۱۰ هزار", "1e2"])
def test_rate_rejects_bad_input(value):
    assert affiliates.rate(value) is None


def test_english_panel_summary():
    token = ui_language.set("en")
    try:
        assert "First 5 purchases per buyer" in affiliates.summary(ITEM)
        assert "12.5%" in affiliates.summary(ITEM)
    finally:
        ui_language.reset(token)


def test_invite_reaches_registration_before_required_membership(ui, monkeypatch):
    register = AsyncMock(return_value={"effective_language": "fa", "is_admin": False})
    membership = AsyncMock(return_value=False)
    monkeypatch.setattr(main, "register_telegram_user", register)
    monkeypatch.setattr(main, "entry_membership_allowed", membership)
    monkeypatch.setattr(main, "runtime_configuration", AsyncMock(return_value={}))
    asyncio.run(ui.dispatch(text="/start aff_" + ITEM["code"]))
    register.assert_awaited_once()
    assert referral_code(register.await_args.args[0]) == ITEM["code"]
    membership.assert_awaited_once()


def test_direct_command_opens_listing(ui, api):
    api.return_value = {"items": [ITEM], "more": False}
    asyncio.run(ui.dispatch(text="/affiliates"))
    rows = ui.answer.await_args.kwargs["reply_markup"].inline_keyboard
    assert {b.callback_data for row in rows for b in row} >= {"affiliate:new", "affiliate:view:11"}
