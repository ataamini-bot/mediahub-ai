"""Private admin controls. No provider calls; secrets never enter FSM data."""
from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, InlineKeyboardButton, InlineKeyboardMarkup

from app.handlers.admin_settings import _context
from app.services.backend import BackendAPIError, _payment_request
from app.tool_texts import tool_text as t

router = Router(name="admin-instagram-backup")
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")


class Edit(StatesGroup):
    value = State()


async def config(actor):
    return await _payment_request("GET", f"/admin/instagram-backup?actor_telegram_id={actor}")


async def save(actor, current, **changes):
    payload = {key: current[key] for key in ("enabled", "daily_limit", "monthly_limit")}
    payload.update(actor_telegram_id=actor, expected_version=current["version"], **changes)
    return await _payment_request("PUT", "/admin/instagram-backup", payload=payload)


def keyboard(row):
    buttons = [("backup_disable" if row["enabled"] else "backup_enable", "toggle"),
               ("backup_key", "token"), ("backup_daily", "daily_limit"),
               ("backup_monthly", "monthly_limit"), ("backup_remove", "remove"),
               ("backup_refresh", "open")]
    rows = [[InlineKeyboardButton(text=t(label), callback_data="admin:igbackup:"+action)]
            for label, action in buttons]
    rows.append([InlineKeyboardButton(text=t("backup_back"), callback_data="admin:settings")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def show(message, row, *, edit=True):
    body = t("backup_panel",
        enabled=t("backup_on" if row["enabled"] else "backup_off"),
        key_status=t("backup_present" if row["token_configured"] else "backup_missing"),
        day_used=row["day_used"], daily=row["daily_limit"],
        month_used=row["month_used"], monthly=row["monthly_limit"])
    waits = row.get("shared_waits")
    if waits is None:
        body += "\n\n" + t("backup_wait_unknown")
    else:
        body += "\n\n" + t("backup_waits", direct=waits["direct"], media=waits["media"])
    if not row["token_configured"]:
        body += "\n" + t("backup_add_key_hint")
    await (message.edit_text if edit else message.answer)(body, reply_markup=keyboard(row), parse_mode=None)


async def open_instagram_backup(message: Message, state: FSMContext):
    """Registered before forms, with the same permission gate as the settings button."""
    if not await _context(message.from_user.id, "settings.manage"):
        await message.answer(t("backup_denied"), parse_mode=None)
        return
    try:
        row = await config(message.from_user.id)
    except BackendAPIError:
        await message.answer(t("backup_read_failed"), parse_mode=None)
        return
    await state.clear()
    await show(message, row, edit=False)


@router.callback_query(F.data.startswith("admin:igbackup:"))
async def action(callback: CallbackQuery, state: FSMContext):
    if not isinstance(callback.message, Message):
        return
    if not await _context(callback.from_user.id, "settings.manage"):
        await callback.answer(t("backup_denied"), show_alert=True)
        return
    await state.clear()
    operation = callback.data.rsplit(":", 1)[-1]
    await callback.answer()
    try:
        row = await config(callback.from_user.id)
        if operation in {"token", "daily_limit", "monthly_limit"}:
            await state.set_state(Edit.value)
            await state.update_data(backup_field=operation)
            await callback.message.answer(t("backup_prompt_" + operation), parse_mode=None,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text=t("cancel"), callback_data="admin:igbackup:open")]]))
            return
        if operation == "toggle":
            row = await save(callback.from_user.id, row, enabled=not row["enabled"])
        elif operation == "remove":
            row = await save(callback.from_user.id, row, enabled=False, token="")
        elif operation != "open":
            return
        # A fresh message also works for refreshes with identical text.
        await show(callback.message, row, edit=False)
    except BackendAPIError:
        await callback.message.answer(t("backup_error"))


@router.message(Edit.value)
async def value(message: Message, state: FSMContext):
    field = (await state.get_data()).get("backup_field")
    if field == "token":
        try:
            await message.delete()
        except Exception:
            pass
    if not await _context(message.from_user.id, "settings.manage"):
        await state.clear()
        await message.answer(t("backup_denied"))
        return
    try:
        raw = (message.text or "").strip()
        if field == "token":
            if not raw or len(raw) > 512 or any(c.isspace() or ord(c) < 32 for c in raw):
                raise ValueError()
            new = raw
        elif field in {"daily_limit", "monthly_limit"}:
            new = int(raw)
            if not 1 <= new <= (500 if field == "daily_limit" else 5000):
                raise ValueError()
        else:
            raise ValueError()
        row = await config(message.from_user.id)
        row = await save(message.from_user.id, row, **{field: new})
        await state.clear()
        await show(message, row, edit=False)
    except (ValueError, BackendAPIError):
        await message.answer(t("backup_error"))
