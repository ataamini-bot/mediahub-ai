"""Private, permission-checked affiliate management."""
import html
import re
from datetime import date
from decimal import Decimal
from urllib.parse import urlencode

import aiohttp
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from app.handlers.customers import SupportFormInput, own_private_chat, tr
from app.handlers.operations import keyboard
from app.middleware.interface import ui_language
from app.services.backend import BACKEND_URL, BackendAPIError, _internal_headers, _payment_request, get_admin_context

router = Router(name="affiliates")
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")
ROOT = "/admin/affiliates"
HOME = "affiliate:list:1"


class Form(StatesGroup):
    name = State()
    telegram_id = State()
    rate = State()
    mode = State()
    limit = State()
    review = State()
    report_dates = State()


def digits(text):
    return text.strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٫", "01234567890123456789."))


def rate(text):
    value = digits(text).removesuffix("%").removesuffix("٪").strip()
    if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2})?", value):
        return None
    bps = int(Decimal(value) * 100)
    return bps if 1 <= bps <= 10000 else None


def number(value):
    fixed = format(Decimal(value), ",f")
    return fixed.rstrip("0").rstrip(".") if "." in fixed else fixed


def percent(bps):
    return number(Decimal(bps) / 100) + "%"


def cap(limit):
    if limit is None:
        return tr("همهٔ خریدها", "All purchases")
    if limit == 1:
        return tr("فقط خرید اول", "First purchase only")
    return tr(f"{limit} خرید اول هر کاربر", f"First {limit} purchases per buyer")


def unit(currency):
    return tr("تومان", "IRT") if currency == "IRT" else "USDT"


def status(active):
    return tr("🟢 فعال", "🟢 Active") if active else tr("⚪️ متوقف", "⚪️ Paused")


def summary(item):
    return (f"<b>{html.escape(item['name'])}</b> · {status(item['active'])}\n"
            f"Telegram ID: <code>{item['telegram_id']}</code>\n"
            f"{tr('پورسانت', 'Commission')}: <b>{percent(item['rate_bps'])}</b> · {cap(item['purchase_limit'])}")


async def allowed(event):
    message = event.message if isinstance(event, CallbackQuery) else event
    if not isinstance(message, Message) or message.chat.type != "private":
        return False
    try:
        ctx = await get_admin_context(event.from_user.id)
        if ctx.get("is_admin") and (ctx.get("is_superadmin") or "affiliates.manage" in ctx.get("permissions", [])):
            return True
    except BackendAPIError:
        pass
    await event.answer(tr("به بخش همکاری در فروش دسترسی ندارید.", "Affiliate management access required."))
    return False


async def detail(message, bot, item):
    partner = item["id"]
    me = await bot.me()
    link = f"https://t.me/{me.username}?start=aff_{item['code']}"
    lines = [summary(item), "", tr("لینک اختصاصی برای معرفی کاربران جدید:", "Invite link for new users:"),
             f"<code>{link}</code>", "", tr("کاربران معرفی‌شده", "Referred users") + f": {item['referrals']}"]
    rows = [[(tr("📊 گزارش عملکرد", "📊 Performance report"), f"affiliate:report:{partner}:all")]]
    if not item["totals"]:
        lines.append(tr("هنوز پورسانتی ثبت نشده است.", "No commissions yet."))
    for currency, totals in item["totals"].items():
        lines.extend(["", f"<b>{unit(currency)}</b> · {totals['orders']} " + tr("خرید مشمول", "eligible orders"),
            tr("فروش مشمول", "Eligible sales") + ": " + number(totals["sales"]),
            tr("کل پورسانت", "Commission earned") + ": " + number(totals["earned"]),
            tr("تسویه‌شده", "Settled") + ": " + number(totals["paid"]),
            tr("مانده", "Outstanding") + ": <b>" + number(totals["due"]) + "</b>"])
        if Decimal(totals["due"]) > 0:
            rows.append([(tr("ثبت تسویهٔ ", "Record payment in ") + unit(currency),
                          f"affiliate:settle:{partner}:{currency}")])
    if item["recent"]:
        lines.extend(["", tr("آخرین پورسانت‌ها (UTC):", "Recent commissions (UTC):")])
    for c in item["recent"]:
        lines.append(f"{c['time'][:16].replace('T', ' ')} · #{c['payment_id']} · "
                     + tr("خرید ", "Order ") + f"{c['purchase_no']} · {percent(c['rate_bps'])} · "
                     + f"{number(c['amount'])} {unit(c['currency'])}")
    if item["settlements"]:
        lines.extend(["", tr("آخرین تسویه‌ها (UTC):", "Recent settlements (UTC):")])
    for s in item["settlements"]:
        lines.append(f"{s['time'][:16].replace('T', ' ')} · #{s['id']} · {number(s['amount'])} {unit(s['currency'])}")
    rows += [[(tr("✏️ درصد", "✏️ Rate"), f"affiliate:rate:{partner}"),
              (tr("🔢 تعداد خرید", "🔢 Purchase limit"), f"affiliate:mode:{partner}")],
             [(tr("ویرایش نام", "Edit name"), f"affiliate:name:{partner}"),
              (tr("توقف", "Pause") if item["active"] else tr("فعال‌سازی", "Activate"), f"affiliate:toggle:{partner}")],
             [(tr("فهرست بلاگرها", "Affiliates"), HOME)]]
    await message.answer("\n".join(lines), parse_mode="HTML", reply_markup=keyboard(rows))


async def listing(message, actor, page):
    data = await _payment_request("GET", f"{ROOT}?actor_telegram_id={actor}&page={page}")
    rows = [[(tr("➕ افزودن بلاگر", "➕ Add affiliate"), "affiliate:new")]]
    for item in data["items"]:
        mark = "🟢" if item["active"] else "⚪️"
        rows.append([(f"{mark} {item['name'][:30]} · {percent(item['rate_bps'])}", f"affiliate:view:{item['id']}")])
    nav = []
    if page > 1:
        nav.append(("◀️", f"affiliate:list:{page-1}"))
    if data["more"]:
        nav.append(("▶️", f"affiliate:list:{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([(tr("پنل مدیریت", "Admin panel"), "admin:open")])
    await message.answer(tr(
        "🤝 همکاری در فروش\n\nفقط کاربری که اولین بار با لینک اختصاصی وارد شود به همان بلاگر تعلق می‌گیرد. "
        "سقف خرید برای هر کاربر جداست و پورسانت از مبلغ نهایی خرید موفق محاسبه می‌شود.",
        "🤝 Affiliates\n\nOnly new users who start via a partner link are attributed. "
        "The limit applies per buyer. Commission is based on the final approved price."), reply_markup=keyboard(rows))


def cancel(data):
    return [(tr("انصراف", "Cancel"), f"affiliate:view:{data['id']}" if data.get("id") else HOME)]


async def prompt(message, state, data, step):
    prompts = {
        Form.name: tr("نام نمایشی بلاگر را بنویسید (حداکثر ۶۰ حرف).", "Enter a display name (up to 60 characters)."),
        Form.telegram_id: tr("شناسهٔ عددی تلگرام بلاگر را بفرستید. این شناسه بعداً قابل تغییر نیست.",
                             "Enter the blogger’s numeric Telegram ID. It cannot be changed later."),
        Form.rate: tr("چند درصد از هر خرید؟ عددی بین ۰٫۰۱ تا ۱۰۰ بنویسید، مثلاً ۱۲٫۵.",
                      "Enter a percentage from 0.01 to 100, for example 12.5."),
        Form.mode: tr("برای هر کاربر معرفی‌شده، کدام خریدها پورسانت داشته باشند؟",
                      "Which purchases qualify for each referred buyer?"),
        Form.limit: tr("تعداد خرید اول هر کاربر را بنویسید. مثلاً ۵ یعنی خریدهای اول تا پنجم.",
                       "Enter the purchase count. For example, 5 means purchases 1 through 5."),
    }
    rows = []
    if step == Form.mode:
        rows = [[(tr("فقط خرید اول", "First purchase only"), "affiliate:cap:first")],
                [(tr("تعداد دلخواه", "Custom count"), "affiliate:cap:custom")],
                [(tr("همهٔ خریدها", "All purchases"), "affiliate:cap:all")]]
    await state.set_data(data)
    await state.set_state(step)
    await message.answer(prompts[step], reply_markup=keyboard(rows + [cancel(data)]))


async def review(message, state, data):
    text = summary(data)
    if "settlement" in data:
        info = data["settlement"]
        due = Decimal(info["earned_to_date"]) - Decimal(info["previous_paid"])
        text += ("\n\n" + tr("مبلغ تسویه", "Payout") + f": <b>{number(due)} {unit(info['currency'])}</b>\n"
                 + tr("فقط اگر این مبلغ را قبلاً به بلاگر پرداخت کرده‌اید تأیید کنید. ربات پولی انتقال نمی‌دهد.",
                      "Confirm only if you already paid the blogger. No funds will be transferred."))
        label = tr("✅ پرداخت کردم؛ ثبت شود", "✅ Already paid — record")
    else:
        text += "\n\n" + tr("تنظیمات برای خریدهای موفق بعدی است. شمارش هر کاربر از اولین خریدش شروع می‌شود و از نو آغاز نمی‌شود.",
                              "Changes apply to future approvals. Each buyer’s purchase count never resets.")
        if not data["active"]:
            text += "\n" + tr("در زمان توقف، معرفی و پورسانت جدید ثبت نمی‌شود. خریدهای این مدت در شمارش می‌مانند.",
                                "While paused there are no new referrals or commissions. Purchases still count.")
        label = tr("✅ تأیید و ذخیره", "✅ Confirm and save")
    await state.set_data(data)
    await state.set_state(Form.review)
    await message.answer(text, parse_mode="HTML", reply_markup=keyboard([[(label, "affiliate:confirm")], cancel(data)]))


@router.message(Command("affiliates"))
async def open_panel(message: Message, state: FSMContext):
    if not await allowed(message):
        return
    await state.clear()
    try:
        await listing(message, message.from_user.id, 1)
    except BackendAPIError:
        await message.answer(tr("فهرست باز نشد. دوباره تلاش کنید.", "Could not load affiliates. Try again."))


@router.message(Form.name, SupportFormInput())
@router.message(Form.telegram_id, SupportFormInput())
@router.message(Form.rate, SupportFormInput())
@router.message(Form.limit, SupportFormInput())
async def receive(message: Message, state: FSMContext):
    if not await allowed(message):
        return
    data = await state.get_data()
    step = await state.get_state()
    value = digits(message.text)
    if step == Form.name.state:
        name = message.text.strip()
        if not re.fullmatch(r"[^\x00-\x1f\x7f]{1,60}", name):
            return await prompt(message, state, data, Form.name)
        data["name"] = name
        if not data.get("id"):
            return await prompt(message, state, data, Form.telegram_id)
    elif step == Form.telegram_id.state:
        if not re.fullmatch(r"[0-9]{1,16}", value) or not 0 < int(value) < 2**52:
            return await prompt(message, state, data, Form.telegram_id)
        data["telegram_id"] = int(value)
        return await prompt(message, state, data, Form.rate)
    elif step == Form.rate.state:
        bps = rate(value)
        if bps is None:
            return await prompt(message, state, data, Form.rate)
        data["rate_bps"] = bps
        if not data.get("id"):
            return await prompt(message, state, data, Form.mode)
    elif step == Form.limit.state:
        if not re.fullmatch(r"[0-9]{1,7}", value) or not 1 <= int(value) <= 1_000_000:
            return await message.answer(tr("عدد صحیح بین ۱ تا ۱٬۰۰۰٬۰۰۰ وارد کنید.", "Enter a whole number from 1 to 1,000,000."))
        data["purchase_limit"] = int(value)
    else:
        return
    await review(message, state, data)


@router.callback_query(Form.mode, F.data.regexp(r"^affiliate:cap:(first|custom|all)$"))
async def select_mode(callback: CallbackQuery, state: FSMContext):
    if not await allowed(callback):
        return
    await callback.answer()
    data = await state.get_data()
    mode = callback.data.split(":")[-1]
    if mode == "custom":
        return await prompt(callback.message, state, data, Form.limit)
    data["purchase_limit"] = 1 if mode == "first" else None
    await review(callback.message, state, data)


async def commit(data, actor):
    partner = data.get("id")
    if "settlement" in data:
        await _payment_request("POST", f"{ROOT}/{partner}/settlements",
                               payload={"actor_telegram_id": actor, **data["settlement"]})
        return partner
    payload = {key: data[key] for key in ("telegram_id", "name", "rate_bps", "purchase_limit",
                                          "active", "expected_version")}
    saved = await _payment_request("PUT" if partner else "POST", f"{ROOT}/{partner}" if partner else ROOT,
                                    payload={"actor_telegram_id": actor, **payload})
    return saved["id"]


def report_text(data):
    t = data["totals"]
    period = (data["start"] or tr("از ابتدا", "All time")) + " → " + data["end"]
    conversion = t["conversion_pct"]
    ratio = "—" if conversion is None else number(conversion) + "%"
    lines = [
        "📊 <b>" + tr("عملکرد ", "Performance · ") + html.escape(data["name"]) + "</b>",
        f"{period} · " + tr("به وقت تهران", "Tehran time"),
        "",
        tr("👥 عضویت جدید", "👥 New registrations") + f": <b>{t['joins']:,}</b>",
        tr("از این تعداد خریدار شدند", "Converted by period end") + f": {t['converted']:,} ({ratio})",
        tr("کل خریداران یکتا در بازه", "Unique buyers in period") + f": {t['buyers']:,}",
        "",
        tr("✅ خرید موفق", "✅ Approved purchases") + f": <b>{t['approved']:,}</b>",
        tr("اولین خرید", "First purchases") + f": {t['first']:,}  ·  "
            + tr("خرید مجدد", "Repeat purchases") + f": {t['repeat']:,}",
        tr("تمدید اشتراک", "Renewals") + f": {t['renewals']:,}  ·  "
            + tr("ارتقای پلن", "Upgrades") + f": {t['upgrades']:,}",
        tr("با پورسانت", "Commissioned") + f": {t['commissioned']:,}  ·  "
            + tr("بدون پورسانت", "No commission") + f": {t['uncommissioned']:,}",
        "",
        tr("❌ پرداخت ناموفق (ردشده)", "❌ Failed payments (rejected)") + f": {t['rejected']:,}",
        tr("⏳ در انتظار تأیید", "⏳ Pending review") + f": {t['pending']:,}",
        tr("سفارش لغوشده", "Cancelled orders") + f": {t['cancelled']:,}  ·  "
            + tr("سفارش باز", "Open orders") + f": {t['open_orders']:,}",
    ]
    for currency in ("irt", "usdt"):
        lines.extend(["", f"<b>{unit(currency.upper())}</b> · "
            + tr("کل فروش", "Total sales") + f": <b>{number(t['sales_'+currency])}</b>",
            tr("از این مبلغ: تمدید", "Of which: renewals") + ": " + number(t["renewal_"+currency])
            + "  ·  " + tr("با اعتبار", "Credit") + ": " + number(t["credit_"+currency]),
            tr("پورسانت", "Commission") + ": " + number(t["commission_"+currency])
            + "  ·  " + tr("فروش پس از کسر پورسانت", "Sales less commission") + ": " + number(t["after_"+currency])])
    lines += ["", tr("فروش شامل همهٔ خریدهای موفق است، حتی پس از پایان سقف پورسانت.",
                     "Sales include all approvals, even beyond the commission cap.")]
    return "\n".join(lines)


def report_buttons(partner, period):
    prefix = f"affiliate:report:{partner}:"
    return keyboard([
        [(tr("امروز", "Today"), prefix+"today"), (tr("۷ روز", "7 days"), prefix+"7d"),
         (tr("۳۰ روز", "30 days"), prefix+"30d")],
        [(tr("کل دوره", "All time"), prefix+"all"), (tr("📅 بازهٔ دلخواه", "📅 Custom range"), prefix+"custom")],
        [(tr("📥 اکسل همین بازه", "📥 Excel for this period"), f"affiliate:xlsx:{partner}:{period}")],
        [(tr("🔙 بازگشت به بلاگر", "🔙 Back to affiliate"), f"affiliate:view:{partner}")],
    ])


async def show_report(message, actor, partner, selection, *, export=False):
    if not own_private_chat(message, actor):
        return
    params = {"actor_telegram_id": str(actor), "period": selection}
    if ":" in selection:
        start, end = selection.split(":")
        params.update(period="custom", start=start, end=end)
    path = f"{ROOT}/{partner}/performance"
    try:
        if not export:
            data = await _payment_request("GET", path + "?" + urlencode(params))
            if data['start']:
                selection = f"{data['start']}:{data['end']}"
            return await message.answer(report_text(data), parse_mode="HTML",
                                        reply_markup=report_buttons(partner, selection))
        params.update(output="xlsx", language="en" if ui_language.get() == "en" else "fa")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as session:
            async with session.get(BACKEND_URL + path, params=params, headers=_internal_headers(),
                                   allow_redirects=False) as response:
                if response.status != 200:
                    raise BackendAPIError(status_code=response.status, detail="report_error")
                content = await response.read()
        name = f"affiliate-{partner}-{selection.replace(':', '_')}.xlsx"
        await message.answer_document(BufferedInputFile(content, filename=name),
            caption=tr("گزارش عملکرد بلاگر؛ خلاصه و آمار روزانه", "Affiliate performance: summary and daily results"))
    except (BackendAPIError, aiohttp.ClientError, TimeoutError, TelegramAPIError) as exc:
        error = tr("گزارش آماده نشد. دوباره تلاش کنید.", "Could not load the report. Try again.")
        if isinstance(exc, BackendAPIError) and exc.status_code == 422:
            error = tr("تاریخ‌ها معتبر نیستند. تاریخ پایان نباید بعد از امروز باشد.",
                       "Invalid dates. The end cannot be in the future.")
        await message.answer(error, reply_markup=keyboard([
            [(tr("📅 انتخاب بازه", "📅 Select dates"), f"affiliate:report:{partner}:custom")],
            [(tr("بازگشت به بلاگر", "Back to affiliate"), f"affiliate:view:{partner}")]]))


@router.callback_query(F.data.regexp(
    r"^affiliate:(?:report|xlsx):[1-9][0-9]{0,9}:(?:today|7d|30d|all|custom|[0-9-]{10}:[0-9-]{10})$"))
async def report_action(callback: CallbackQuery, state: FSMContext):
    if not await allowed(callback):
        return
    await callback.answer()
    await state.clear()
    _, kind, partner, selection = callback.data.split(":", 3)
    if selection == "custom":
        await state.set_state(Form.report_dates)
        await state.set_data({"partner": int(partner)})
        return await callback.message.answer(
            tr("تاریخ شروع و پایان را به میلادی و با فاصله بفرستید. هر دو روز به وقت تهران حساب می‌شوند.",
               "Enter the start and end dates (Gregorian), separated by a space. Both days use Tehran time.")
            + "\n<code>2026-01-01 2026-01-31</code>", parse_mode="HTML",
            reply_markup=keyboard([[(tr("انصراف", "Cancel"), f"affiliate:view:{partner}")]]))
    await show_report(callback.message, callback.from_user.id, int(partner), selection, export=kind == "xlsx")


@router.message(Form.report_dates, SupportFormInput())
async def date_input(message: Message, state: FSMContext):
    if not await allowed(message):
        return
    try:
        start, end = digits(message.text).replace("/", "-").split()
        if not date(1970, 1, 1) <= date.fromisoformat(start) <= date.fromisoformat(end):
            raise ValueError
        selection = f"{date.fromisoformat(start)}:{date.fromisoformat(end)}"
    except ValueError:
        return await message.answer(tr("دو تاریخ میلادی معتبر به ترتیب بفرستید.",
                                       "Send two valid Gregorian dates in order.") + "\n2026-01-01 2026-01-31")
    data = await state.get_data()
    await state.clear()
    await show_report(message, message.from_user.id, data["partner"], selection)


@router.callback_query(F.data.startswith("affiliate:"))
async def navigate(callback: CallbackQuery, state: FSMContext, bot: Bot):
    if not await allowed(callback):
        return
    message = callback.message
    actor = callback.from_user.id
    action = callback.data.removeprefix("affiliate:")
    await callback.answer()
    try:
        if action == "new":
            await state.clear()
            return await prompt(message, state, {"active": True, "expected_version": 0}, Form.name)
        if re.fullmatch(r"list:[1-9][0-9]{0,8}", action):
            await state.clear()
            return await listing(message, actor, int(action.split(":")[1]))
        if action == "confirm" and await state.get_state() == Form.review.state:
            data = await state.get_data()
            partner = await commit(data, actor)
            await state.clear()
            await message.answer(tr("✅ ثبت شد.", "✅ Saved."))
            field = "view"
        elif re.fullmatch(r"(?:(?:view|toggle|rate|mode|name):[1-9]\d{0,9}|settle:[1-9]\d{0,9}:(?:IRT|USDT))", action):
            field, raw_id, *_ = action.split(":")
            partner = int(raw_id)
            await state.clear()
        else:
            return await message.answer(tr("این فرم منقضی شده است. /affiliates", "This form expired. /affiliates"))
        item = await _payment_request("GET", f"{ROOT}/{partner}?actor_telegram_id={actor}")
        if field == "view":
            return await detail(message, bot, item)
        data = {key: item[key] for key in ("id", "telegram_id", "name", "active", "rate_bps", "purchase_limit")}
        data["expected_version"] = item["version"]
        if field == "toggle":
            data["active"] = not data["active"]
        elif field == "settle":
            currency = action.split(":")[2]
            totals = item["totals"].get(currency)
            if not totals or Decimal(totals["due"]) <= 0:
                return await message.answer(tr("مانده‌ای برای تسویه نیست.", "Nothing outstanding."))
            data["settlement"] = {"currency": currency, "previous_paid": totals["paid"],
                                  "earned_to_date": totals["earned"]}
        else:
            return await prompt(message, state, data, {"name": Form.name, "rate": Form.rate, "mode": Form.mode}[field])
        await review(message, state, data)
    except BackendAPIError as exc:
        await state.clear()
        if exc.status_code == 409 and exc.detail == "duplicate":
            text = tr("این شناسه از قبل ثبت شده است.", "This Telegram ID is already registered.")
        elif exc.status_code == 409:
            text = tr("اطلاعات تغییر کرده است. قبل از تأیید دوباره بررسی کنید.",
                      "The data changed. Review the current values before confirming.")
        else:
            text = tr("وضعیت را دوباره از فهرست بررسی کنید.", "Reopen the list to check the current status.")
        await message.answer(text, reply_markup=keyboard([[(tr("فهرست بلاگرها", "Affiliates"), HOME)]]))
