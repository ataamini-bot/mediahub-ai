from app.localization import tr as _tr, localized_collection as _localized_collection
import html
from dataclasses import dataclass
from typing import Literal


SettingKind = Literal["boolean", "integer", "timezone"]


@dataclass(frozen=True, slots=True)
class RuntimeSettingDefinition:
    key: str
    category: str
    label: str
    description: str
    kind: SettingKind
    minimum: int | None = None
    maximum: int | None = None

    def __getattribute__(self, name):
        value = object.__getattribute__(self, name)
        return _tr(value) if name in {"label", "description"} else value


RUNTIME_SETTINGS: tuple[RuntimeSettingDefinition, ...] = (
    RuntimeSettingDefinition(key="downloads.public_reuse", category="downloads", kind="boolean",
        minimum=None, maximum=None, label='استفاده دوباره از فایل عمومی', description='ارسال خروجی عمومی یکسان از تلگرام بدون دانلود دوباره'),
    RuntimeSettingDefinition(key="downloads.reuse_minutes", category="downloads", kind="integer",
        minimum=1, maximum=1440, label='عمر شناسه فایل عمومی (دقیقه)', description='پس از این زمان منبع دوباره دریافت می\u200cشود'),
    RuntimeSettingDefinition(key="downloads.queue_limit", category="downloads", kind="integer",
        minimum=5, maximum=50000, label='ظرفیت صف دانلود', description='سقف مجموع درخواست\u200cهای در صف، در حال پردازش و متوقف'),
    RuntimeSettingDefinition(key="downloads.metadata_parallel", category="downloads", kind="integer",
        minimum=1, maximum=32, label='بررسی هم\u200cزمان لینک\u200cها', description='سقف بررسی اطلاعات لینک در کل سرویس\u200cها'),
    RuntimeSettingDefinition(key="downloads.metadata_seconds", category="downloads", kind="integer",
        minimum=0, maximum=600, label='عمر اطلاعات لینک (ثانیه)', description='ذخیره کوتاه\u200cمدت اطلاعات پست عمومی؛ صفر یعنی غیرفعال'),
    RuntimeSettingDefinition(key="downloads.instagram_interval_ms", category="downloads", kind="integer",
        minimum=250, maximum=10000, label='فاصله درخواست اینستاگرام (میلی\u200cثانیه)', description='حداقل فاصله درخواست\u200cهای اطلاعات به اینستاگرام؛ تضمین رفع محدودیت نیست'),
    RuntimeSettingDefinition(key="downloads.worker_processes", category="downloads", kind="integer",
        minimum=1, maximum=16, label='پردازشگر دانلود', description='تعداد پردازشگرها؛ اعمال پس از راه\u200cاندازی مجدد سرویس Worker'),
    RuntimeSettingDefinition(key="downloads.spam_metadata_per_minute", category="downloads", kind="integer", minimum=0, maximum=120,
        label="حد بررسی لینک در دقیقه", description="سقف فنی برای هر کاربر؛ صفر یعنی غیرفعال (مستقل از سهمیه پلن)"),
    RuntimeSettingDefinition(key="downloads.spam_download_per_minute", category="downloads", kind="integer", minimum=0, maximum=120,
        label="حد درخواست دانلود در دقیقه", description="سقف فنی برای هر کاربر؛ صفر یعنی غیرفعال (مستقل از سهمیه پلن)"),
    RuntimeSettingDefinition(key="downloads.spam_music_per_minute", category="downloads", kind="integer", minimum=0, maximum=120,
        label="حد درخواست موزیک‌یاب در دقیقه", description="سقف فنی برای هر کاربر؛ صفر یعنی غیرفعال (مستقل از سهمیه پلن)"),
    RuntimeSettingDefinition(key="downloads.music_worker_processes", category="downloads", kind="integer", minimum=1, maximum=24,
        label="پردازشگر موزیک‌یاب", description="تعداد پردازشگر موزیک‌یاب؛ اعمال پس از راه‌اندازی مجدد Worker و کنترل حافظه"),
    RuntimeSettingDefinition(key="downloads.music_queue_limit", category="downloads", kind="integer", minimum=1, maximum=5000,
        label="ظرفیت صف موزیک‌یاب", description="سقف درخواست‌های فعال موزیک‌یاب؛ حداکثر نصف صف مشترک"),
    RuntimeSettingDefinition(key="downloads.music_public_cache_seconds", category="downloads", kind="integer", minimum=0, maximum=86400,
        label="عمر کش تشخیص عمومی آهنگ", description="زمان نگهداری اطلاعات تشخیص لینک عمومی (ثانیه)؛ صفر یعنی غیرفعال"),
    RuntimeSettingDefinition(key="downloads.music_cache_entries", category="downloads", kind="integer", minimum=128, maximum=50000,
        label="ظرفیت کش تشخیص آهنگ", description="حداکثر تعداد رکوردهای اطلاعات تشخیص؛ بدون ذخیره فایل"),
    RuntimeSettingDefinition(key="downloads.recognition_interval_ms", category="downloads", kind="integer", minimum=250, maximum=10000,
        label="فاصله درخواست تشخیص آهنگ (میلی‌ثانیه)", description="حداقل فاصله تماس با سرویس تشخیص؛ زمان انتظار اعلام‌شدهٔ سرویس نیز رعایت می‌شود"),
    RuntimeSettingDefinition(
        key="bot.maintenance_mode",
        category="bot",
        label="حالت تعمیرات",
        description="توقف موقت شروع دانلود و خرید جدید",
        kind="boolean",
    ),
    RuntimeSettingDefinition(
        key="downloads.enabled",
        category="downloads",
        label="دانلود برای کاربران",
        description="اجازه بررسی لینک و ساخت دانلود جدید",
        kind="boolean",
    ),
    RuntimeSettingDefinition(
        key="payments.enabled",
        category="payments",
        label="خرید اشتراک",
        description="اجازه شروع خرید و ثبت رسید جدید",
        kind="boolean",
    ),
    RuntimeSettingDefinition(
        key="payments.receipt_max_size_mb",
        category="payments",
        label="حداکثر حجم رسید",
        description="حداکثر حجم تصویر یا PDF رسید به مگابایت",
        kind="integer",
        minimum=1,
        maximum=50,
    ),
    RuntimeSettingDefinition(
        key="quota.timezone",
        category="quota",
        label="منطقه زمانی سهمیه",
        description="مرز نیمه‌شب برای بازنشانی سهمیه روزانه",
        kind="timezone",
    ),
)


RUNTIME_SETTINGS_BY_KEY = {
    definition.key: definition for definition in RUNTIME_SETTINGS
}


def setting_value_text(definition: RuntimeSettingDefinition, value: object) -> str:
    if definition.kind == "boolean":
        return _tr("فعال ✅") if bool(value) else _tr("غیرفعال ⛔️")
    if definition.kind == "integer":
        try:
            return f"{int(value)}" + (_tr(" مگابایت") if definition.key == "payments.receipt_max_size_mb" else "")
        except (TypeError, ValueError):
            return _tr("نامعتبر ⚠️")
    return str(value or "—")


def runtime_settings_text(rows: list[dict]) -> str:
    rows_by_key = {str(row.get("key")): row for row in rows}
    lines = [
        _tr("⚙️ <b>تنظیمات ربات</b>"),
        "",
        _tr("تغییرها بدون ویرایش فایل سرور اعمال می‌شوند؛ تعداد پردازشگر پس از راه‌اندازی مجدد Worker تغییر می‌کند."),
        "",
    ]

    for definition in RUNTIME_SETTINGS:
        row = rows_by_key.get(definition.key)
        if row is None:
            rendered = _tr("ثبت نشده ⚠️")
        else:
            rendered = setting_value_text(definition, row.get("value"))
        lines.append(
            f"• <b>{html.escape(definition.label)}:</b> "
            f"<code>{html.escape(rendered)}</code>"
        )

    return "\n".join(lines)


# Resolve static labels using the language of the current update.
RUNTIME_SETTINGS = _localized_collection(RUNTIME_SETTINGS)
