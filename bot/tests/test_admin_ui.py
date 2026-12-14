import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.handlers import admin as admin_handler
from app.handlers.admin import (
    _admin_panel_text,
    _admin_role_text,
    _backend_error_text,
    _can,
)
from app.keyboards.admin import (
    build_admin_account_detail_keyboard,
    build_admin_home_keyboard,
    build_admin_plan_detail_keyboard,
    build_admin_plans_keyboard,
    build_plan_quality_keyboard,
    build_role_picker_keyboard,
)
from app.services.backend import BackendAPIError


def test_superadmin_sees_all_foundation_menu_entries():
    keyboard = build_admin_home_keyboard(set(), is_superadmin=True)
    callbacks = [button.callback_data for row in keyboard.inline_keyboard for button in row]

    assert callbacks == [
        "affiliate:list:1",
        "coupon:home:1",
        "credit:admin",
        "broadcast:home:1",
        "customer:open",
        "backup:open",
        "admin:accounts",
        "admin:settings",
        "admin:plans",
        "admin:payments",
        "admin:statistics",
        "admin:support",
        "ops:open",
        "reports:audit",
        "admin:close",
    ]


def test_permission_helper_accepts_role_permission():
    context = {
        "is_superadmin": False,
        "permissions": ["settings.view"],
    }

    assert _can(context, "settings.view") is True
    assert _can(context, "settings.manage") is False


def test_role_picker_supports_multiple_role_selection():
    roles = [
        {
            "id": 1,
            "code": "support",
            "name": "Support",
            "is_active": True,
        },
        {
            "id": 2,
            "code": "finance",
            "name": "Finance",
            "is_active": True,
        },
    ]
    keyboard = build_role_picker_keyboard(
        roles,
        {"support", "finance"},
        allow_superadmin=True,
        is_superadmin=False,
    )
    callbacks = [row[0].callback_data for row in keyboard.inline_keyboard]

    assert callbacks[:2] == ["admin:rolepick:1", "admin:rolepick:2"]
    assert keyboard.inline_keyboard[0][0].text.startswith("✅")
    assert keyboard.inline_keyboard[1][0].text.startswith("✅")
    assert "admin:rolepick:super" in callbacks
    assert "admin:rolepick:done" in callbacks


def test_last_superadmin_error_has_safe_persian_message():
    exc = BackendAPIError(
        status_code=409,
        detail={
            "code": "last_superadmin",
            "message": "internal message",
        },
    )

    assert "آخرین سوپرادمین" in _backend_error_text(exc)


def test_account_detail_exposes_soft_deactivation_not_delete():
    keyboard = build_admin_account_detail_keyboard(
        {
            "telegram_id": 123,
            "is_superadmin": False,
            "is_active": True,
        }
    )
    callbacks = [row[0].callback_data for row in keyboard.inline_keyboard]

    assert "admin:account:status:123" in callbacks
    assert not any("delete" in callback for callback in callbacks)



def test_system_roles_and_permissions_are_rendered_in_persian():
    panel_text = _admin_panel_text(
        {
            "is_superadmin": False,
            "roles": ["payment_finance"],
            "permissions": ["payments.view"],
        }
    )
    role_text = _admin_role_text(
        {
            "code": "support",
            "name": "Support Admin",
            "description": "Built-in Support Admin role",
            "is_system": True,
            "is_active": True,
            "assignment_count": 1,
            "permission_codes": ["tickets.view", "tickets.reply"],
        }
    )

    assert "مدیر پرداخت و امور مالی" in panel_text
    assert "مدیر پشتیبانی" in role_text
    assert "مشاهده تیکت‌های پشتیبانی" in role_text
    assert "پاسخ‌گویی به تیکت‌ها" in role_text
    assert "Support Admin" not in role_text


def test_role_and_permission_pickers_use_persian_labels():
    roles = [
        {
            "id": 1,
            "code": "support",
            "name": "Support Admin",
            "is_active": True,
        }
    ]
    role_keyboard = build_role_picker_keyboard(
        roles,
        {"support"},
        allow_superadmin=False,
        is_superadmin=False,
    )

    assert "مدیر پشتیبانی" in role_keyboard.inline_keyboard[0][0].text


def test_unauthorized_admin_command_is_silent(monkeypatch):
    answers: list[str] = []

    async def fake_register(_message):
        return None

    async def fake_context(_telegram_id):
        return None

    async def answer(text, **_kwargs):
        answers.append(text)

    monkeypatch.setattr(
        admin_handler,
        "register_telegram_user",
        fake_register,
    )
    monkeypatch.setattr(
        admin_handler,
        "_context_or_none",
        fake_context,
    )

    message = SimpleNamespace(
        from_user=SimpleNamespace(id=987654321),
        answer=answer,
    )
    asyncio.run(
        admin_handler.admin_command(
            message,
            SimpleNamespace(),
        )
    )

    assert answers == []


def test_admin_panel_reinstalls_the_persistent_bottom_menu(monkeypatch):
    async def fake_context(_telegram_id):
        return {
            "is_admin": True,
            "is_superadmin": True,
            "permissions": [],
            "roles": [],
        }

    restore_menu = AsyncMock()
    monkeypatch.setattr(admin_handler, "_context_or_none", fake_context)
    monkeypatch.setattr(admin_handler, "_send_persistent_home_menu", restore_menu)
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=123456789),
        answer=AsyncMock(),
    )
    state = SimpleNamespace(clear=AsyncMock())

    opened = asyncio.run(
        admin_handler.show_admin_panel_message(
            message,
            state,
            register_user=False,
        )
    )

    assert opened is True
    assert message.answer.await_args.kwargs["reply_markup"].inline_keyboard
    restore_menu.assert_awaited_once_with(
        message,
        123456789,
        include_admin=True,
    )


def test_closing_admin_panel_removes_inline_controls_and_restores_menu(monkeypatch):
    async def fake_context(_telegram_id):
        return {"is_admin": True}

    restore_menu = AsyncMock()
    monkeypatch.setattr(admin_handler, "_context_or_none", fake_context)
    monkeypatch.setattr(admin_handler, "_send_persistent_home_menu", restore_menu)
    monkeypatch.setattr(admin_handler, "Message", SimpleNamespace)
    message = SimpleNamespace(
        edit_text=AsyncMock(),
        edit_reply_markup=AsyncMock(),
    )
    callback = SimpleNamespace(
        from_user=SimpleNamespace(id=123456789),
        message=message,
        answer=AsyncMock(),
    )
    state = SimpleNamespace(clear=AsyncMock())

    asyncio.run(admin_handler.close_admin_panel(callback, state))

    assert message.edit_text.await_args.kwargs["reply_markup"] is None
    restore_menu.assert_awaited_once_with(
        message,
        123456789,
        include_admin=True,
    )
    callback.answer.assert_awaited_once()


def test_plan_list_supports_unlimited_custom_plans():
    plans = [
        {
            "id": 1,
            "name": "Free",
            "duration_days": 0,
            "is_system": True,
            "is_active": True,
        },
        {
            "id": 2,
            "name": "ویژه ۴۵ روزه",
            "duration_days": 45,
            "is_system": False,
            "is_active": True,
        },
    ]
    keyboard = build_admin_plans_keyboard(plans)
    callbacks = [row[0].callback_data for row in keyboard.inline_keyboard]

    assert callbacks[:2] == ["admin:plan:1", "admin:plan:2"]
    assert "admin:plan:add" in callbacks
    assert keyboard.inline_keyboard[0][0].text == "Free — همیشگی"
    assert keyboard.inline_keyboard[1][0].text == "ویژه ۴۵ روزه — 45 روز"
    assert "🟢" not in keyboard.inline_keyboard[0][0].text
    assert "💎" not in keyboard.inline_keyboard[1][0].text


def test_free_plan_only_exposes_limit_editing():
    keyboard = build_admin_plan_detail_keyboard(
        {
            "id": 1,
            "name": "Free",
            "is_system": True,
            "is_active": True,
        }
    )
    callbacks = [
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
    ]

    assert "admin:plan:edit:daily:1" in callbacks
    assert "admin:plan:edit:size:1" in callbacks
    assert "admin:plan:edit:price:1" not in callbacks
    assert "admin:plan:edit:order:1" not in callbacks
    assert "admin:plan:delete:1" not in callbacks


def test_custom_plan_exposes_display_order_editing():
    keyboard = build_admin_plan_detail_keyboard(
        {
            "id": 22,
            "name": "پلن سفارشی",
            "is_system": False,
            "is_active": True,
        }
    )
    callbacks = [
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
    ]

    assert "admin:plan:edit:order:22" in callbacks
    assert "admin:plan:edit:usdt:22" in callbacks
    assert "admin:plan:edit:name_en:22" in callbacks


def test_plan_quality_picker_labels_2160p_as_4k():
    keyboard = build_plan_quality_keyboard(mode="create")
    buttons = [button for row in keyboard.inline_keyboard for button in row]
    quality_button = next(
        button
        for button in buttons
        if button.callback_data == "admin:plan:choice:create:quality:2160"
    )

    assert quality_button.text == "4K (2160p)"
