"""Private account controls. Only an explicit balance check contacts the provider."""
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


def button(label, action, **data):
    return InlineKeyboardButton(text=t(label, **data), callback_data="admin:igbackup:"+action)


def keyboard(row):
    rows = [[button("backup_disable" if row["enabled"] else "backup_enable", f"toggle:{row['version']}")]]
    if not row["token_configured"]:
        rows.append([button("backup_key", "token")])
    else:
        rows.extend([[button("backup_accounts", "accounts")],
                     [button("backup_check", "balance")]])
    rows.extend([[button("backup_daily", "daily_limit"), button("backup_monthly", "monthly_limit")],
                 [button("backup_refresh", "open")],
                 [InlineKeyboardButton(text=t("backup_back"), callback_data="admin:settings")]])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def accounts(message, row, report=None):
    slots = row["slots"]
    version = row["version"]
    lines = [t("backup_pool", count=len(slots), maximum=row["max_slots"])]
    if report:
        if report["version"] != version:
            raise ValueError()
        lines.append(t("backup_reserve", reserve=report["reserve"]))
        for item in report["accounts"]:
            if item["status"] == "ok":
                line = t("backup_credit", slot=item["slot"], left=item["left"],
                         included=item["included"], usable=item["usable"])
            else:
                line = t("backup_credit_" + item["status"], slot=item["slot"])
            lines.append(line)
    buttons = [[button("backup_account", f"detail:{slot}:{version}", rank=i, slot=slot)]
               for i, slot in enumerate(slots, 1)]
    if len(slots) < row["max_slots"]:
        slot = next(n for n in range(1, row["max_slots"] + 1) if n not in slots)
        buttons.append([button("backup_add", f"set:{slot}:{version}")])
    if slots:
        buttons.append([button("backup_check", "balance")])
    buttons.append([button("backup_main", "open")])
    await message.answer("\n\n".join(lines), parse_mode=None,
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


async def account_menu(message, row, slot, remove=False):
    key = f"{slot}:{row['version']}"
    if remove:
        prompt = t("backup_confirm_delete", slot=slot)
        rows = [[button("backup_delete", "drop:"+key)]]
    else:
        prompt = t("backup_detail", slot=slot, rank=row["slots"].index(slot)+1)
        rows = [[button("backup_key", "set:"+key)]]
        if slot != row["slots"][0]:
            rows.append([button("backup_first", "first:"+key)])
        rows.append([button("backup_delete", "delete:"+key)])
    rows.append([button("backup_accounts", "accounts")])
    await message.answer(prompt, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode=None)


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
    operation, *params = callback.data.removeprefix("admin:igbackup:").split(":")
    await callback.answer()
    try:
        actor = callback.from_user.id
        row = await config(actor)
        slot = 1
        if operation in {"detail", "set", "delete", "drop", "first"}:
            slot, version = map(int, params)
            if (version != row["version"] or not 1 <= slot <= row["max_slots"]
                    or (operation != "set" and slot not in row["slots"])):
                raise ValueError()
        elif operation == "toggle":
            if params != [str(row["version"])]:
                raise ValueError()
        elif params:
            raise ValueError()
        if operation in {"detail", "delete"}:
            return await account_menu(callback.message, row, slot, remove=operation == "delete")
        if operation in {"accounts", "balance", "remove"}:
            report = None
            if operation == "balance":
                report = await _payment_request(
                    "GET", f"/admin/instagram-backup/credits?actor_telegram_id={actor}")
            return await accounts(callback.message, row, report)
        if operation == "first":
            saved = await save(actor, row, slot=slot, promote=True)
            return await accounts(callback.message, saved)
        if operation == "set":
            operation = "token"
        elif operation == "token" and row["token_configured"]:
            return await accounts(callback.message, row)  # Legacy button, no blind replacement.
        if operation in {"token", "daily_limit", "monthly_limit"}:
            await state.set_state(Edit.value)
            await state.update_data(backup_field=operation, backup_slot=slot, backup_version=row["version"])
            await callback.message.answer(t("backup_prompt_" + operation, slot=slot), parse_mode=None,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    button("cancel", "open")]]))
            return
        if operation == "toggle":
            row = await save(actor, row, enabled=not row["enabled"])
        elif operation == "drop":
            row = await save(actor, row, enabled=row["enabled"] and len(row["slots"]) > 1,
                             token="", slot=slot)
        elif operation != "open":
            return
        await show(callback.message, row, edit=False)
    except (ValueError, BackendAPIError):
        await callback.message.answer(t("backup_error"), parse_mode=None)


@router.message(Edit.value)
async def value(message: Message, state: FSMContext):
    data = await state.get_data()
    field = data.get("backup_field")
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
            if not raw or len(raw) > 512 or any(not 33 <= ord(c) <= 126 for c in raw):
                raise ValueError()
            new = raw
        elif field in {"daily_limit", "monthly_limit"}:
            new = int(raw)
            if not 1 <= new <= (500 if field == "daily_limit" else 5000):
                raise ValueError()
        else:
            raise ValueError()
        row = await config(message.from_user.id)
        if data.get("backup_version") != row["version"]:
            await state.clear()
            raise ValueError()
        row = await save(message.from_user.id, row, slot=data["backup_slot"], **{field: new})
        await state.clear()
        await show(message, row, edit=False)
    except (ValueError, BackendAPIError):
        await message.answer(t("backup_error"))
