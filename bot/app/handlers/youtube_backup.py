"""Private, localized YouTube backup controls. No API credentials in Telegram."""
import html
import re

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.handlers.admin_settings import _context
from app.keyboards.quality import build_quality_keyboard
from app.middleware.interface import ui_language
from app.services.backend import BackendAPIError, _payment_request
from app.state.pending import add_pending_selection, PENDING_SELECTIONS

router = Router(name="youtube-backup")
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")
FIELDS = {
    "daily": ("سقف روزانه", "Daily limit"),
    "monthly": ("سقف ماهانه", "Monthly limit"),
    "per_user": ("سقف روزانه هر کاربر", "Daily limit per user"),
    "reserve": ("حداقل موجودی", "Minimum balance"),
}


def tr(fa, en):
    return en if ui_language.get() == "en" else fa


def title():
    return tr("📺 پشتیبان یوتیوب", "📺 YouTube backup")


class Edit(StatesGroup):
    limit = State()
    activation = State()


def button(label, action):
    return InlineKeyboardButton(text=label, callback_data="admin:ytbackup:" + action)


async def config(actor):
    return await _payment_request("GET", f"/admin/youtube-backup?actor_telegram_id={actor}")


async def save(actor, version, field, value):
    return await _payment_request("PUT", "/admin/youtube-backup", payload={
        "actor_telegram_id": actor, "expected_version": version, "field": field, "value": value,
    })


async def panel(message, row, superadmin):
    on = row["enabled"]
    key = row["token_configured"]
    version = row["version"]
    lines = [
        title() + " · Tunelio",
        tr("🟢 فعال", "🟢 Enabled") if on else tr("⚪️ خاموش", "⚪️ Off"),
        tr("کلید ثبت شده", "Key configured") if key else tr("کلید ثبت نشده", "No key configured"),
        "",
        tr("اعتبار مصرف‌شده یا رزروشده بر اساس UTC", "Used or reserved credits in UTC"),
        tr("امروز", "Today") + f"  {row['daily_used']} / {row['daily']}",
        tr("این ماه", "This month") + f"  {row['monthly_used']} / {row['monthly']}",
        tr(*FIELDS["per_user"]) + f"  {row['per_user']}",
        tr(*FIELDS["reserve"]) + f"  {row['reserve']}",
        "",
        tr("فقط پس از اختلال مسیر اصلی و انتخاب کاربر. دریافت کیفیت‌ها ۶ اعتبار و ساخت لینک ۱۰ اعتبار است. "
           "۱۰ اعتبار برای انتخاب کیفیت تا ۱۰ دقیقه کنار گذاشته می‌شود. تلاش ناموفق هم در سقف محلی حساب می‌شود. "
           "تنظیم سقف یا ثبت کلید، اتصال را فعال نمی‌کند.",
           "Only after a primary failure and user confirmation. A quality lookup costs 6 credits. "
           "We hold 10 more for link creation for up to 10 minutes. Failed attempts count against local limits. "
           "Setting a key or editing limits does not activate the backup."),
    ]
    if not key:
        lines.extend(["", tr("کلید را فقط در ترمینال سرور وارد کنید.", "Set the key only in the server terminal."),
                      "docker compose exec backend python -m app.services.tunelio_config set-key"])
    rows = []
    if on:
        rows.append([button(tr("خاموش کردن", "Disable"), f"off:{version}")])
    elif key and superadmin:
        rows.append([button(tr("بررسی و فعال‌سازی", "Review activation"), f"review:{version}")])
    for field in FIELDS:
        rows.append([button(tr(*FIELDS[field]), f"{field}:{version}")])
    rows.append([button(tr("تازه‌سازی", "Refresh"), "open"),
                 InlineKeyboardButton(text=tr("بازگشت", "Back"), callback_data="admin:settings")])
    await message.answer("\n".join(lines), parse_mode=None, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def error(message):
    await message.answer(tr("تنظیمات ذخیره نشد. مقدار و دسترسی را بررسی کنید و پنل را دوباره باز کنید.",
                            "Could not save settings. Check the value and your permissions, then reopen the panel."),
                         parse_mode=None)


async def open_panel(message: Message, state: FSMContext):
    context = await _context(message.from_user.id, "settings.manage")
    if context:
        await state.clear()
        try:
            await panel(message, await config(message.from_user.id), context.get("is_superadmin"))
        except BackendAPIError:
            await error(message)


@router.callback_query(F.data.startswith("admin:ytbackup:"))
async def action(callback: CallbackQuery, state: FSMContext):
    actor = callback.from_user.id
    context = await _context(actor, "settings.manage")
    if not context or not isinstance(callback.message, Message):
        return await callback.answer(tr("دسترسی ندارید.", "Access denied."), show_alert=True)
    await callback.answer()
    reviewed = (await state.get_data()).get("yt_review") if await state.get_state() == Edit.activation.state else None
    await state.clear()
    message = callback.message
    op, _, arg = callback.data.removeprefix("admin:ytbackup:").partition(":")
    try:
        row = await config(actor)
        version = row["version"]
        if op != "open" and arg != str(version):
            raise ValueError()
        if op in FIELDS:
            await state.set_state(Edit.limit)
            await state.set_data({"yt_field": op, "yt_version": version})
            await message.answer(tr(*FIELDS[op]) + "\n" + tr(
                "تعداد اعتبار را به عدد بفرستید. برای فعال‌سازی هر سقف باید حداقل ۱۶ باشد.",
                "Enter credits as a whole number. Each spending limit must be at least 16 to enable."),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button(tr("لغو", "Cancel"), "open")]]))
            return
        if op == "review" and context.get("is_superadmin") and not row["enabled"] and row["token_configured"]:
            await state.set_state(Edit.activation)
            await state.set_data({"yt_review": version})
            await message.answer(tr(
                f"پس از تأیید، کاربران می‌توانند از اعتبار Tunelio استفاده کنند. سقف روزانه {row['daily']} و ماهانه {row['monthly']} است. فعال شود؟",
                f"Users will be able to spend Tunelio credits. Daily limit {row['daily']}, monthly limit {row['monthly']}. Enable now?"),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    button(tr("تأیید فعال‌سازی", "Confirm activation"), f"enable:{version}"),
                    button(tr("لغو", "Cancel"), "open")]]))
            return
        if op == "enable" and context.get("is_superadmin") and reviewed == version:
            row = await save(actor, version, "enabled", True)
        elif op == "off":
            row = await save(actor, version, "enabled", False)
        elif op != "open":
            raise ValueError()
        await panel(message, row, context.get("is_superadmin"))
    except (ValueError, BackendAPIError):
        await error(message)


@router.message(Edit.limit)
async def change_limit(message: Message, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    actor = message.from_user.id
    context = await _context(actor, "settings.manage")
    raw = (message.text or "").strip()
    if not context or not raw.isdecimal() or len(raw) > 9 or data.get("yt_field") not in FIELDS:
        return await error(message)
    try:
        row = await save(actor, data["yt_version"], data["yt_field"], int(raw))
        await panel(message, row, context.get("is_superadmin"))
    except BackendAPIError:
        await error(message)


async def show_offer(message, ticket):
    if (getattr(getattr(message, "chat", None), "type", None) != "private"
            or not isinstance(ticket, str) or not re.fullmatch(r"[a-f0-9]{32}", ticket)):
        return False
    await message.edit_text(tr(
        "🔄 مسیر اصلی دانلود یوتیوب موقتاً در دسترس نیست.\n\n"
        "اگر ویدئو عمومی است و اجازهٔ دانلودش را دارید، می‌توانید مسیر پشتیبان را انتخاب کنید. "
        "با انتخاب این گزینه، شناسهٔ ویدئو برای بررسی کیفیت‌ها به Tunelio ارسال می‌شود.",
        "🔄 The primary YouTube download service is temporarily unavailable.\n\n"
        "For public videos you have permission to download, you can use the backup. "
        "Selecting it sends the video ID to Tunelio to check available qualities."),
        parse_mode=None, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text=tr("بررسی کیفیت‌ها با پشتیبان", "Check qualities using the backup"),
            callback_data="ytbackup:" + ticket)]]))
    return True


async def pick(callback, ticket):
    await callback.answer(tr("در حال بررسی کیفیت‌ها…", "Checking qualities…"))
    message = callback.message
    try:
        info = await _payment_request("POST", "/downloads/youtube-backup/choices", payload={
            "telegram_id": callback.from_user.id, "ticket": ticket})
    except BackendAPIError:
        await message.edit_text(tr(
            "🔄 پشتیبان یوتیوب در دسترس نیست یا زمان انتخاب تمام شده است. لطفاً بعداً دوباره تلاش کنید.",
            "The backup is unavailable or this selection expired. Please try again later."), parse_mode=None)
        return
    options = [(q["height"], q["size"]) for q in info["qualities"]]
    token = add_pending_selection(info["source_url"], options, media_info=info, telegram_id=callback.from_user.id)
    PENDING_SELECTIONS[token]["youtube_ticket"] = ticket
    await message.edit_text("🎬 <b>" + html.escape(info["title"]) + "</b>\n\n" + tr(
        "یک کیفیت ویدئو را انتخاب کنید. این درخواست تا ۱۰ دقیقه معتبر است.",
        "Choose a video quality. This request is valid for up to 10 minutes."),
        parse_mode="HTML", reply_markup=build_quality_keyboard(options, token, language=ui_language.get()))
