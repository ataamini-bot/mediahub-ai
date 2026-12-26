from dataclasses import dataclass
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.application_settings import (
    ApplicationSettingsService,
    SettingValidationError,
)


SettingKind = Literal[
    "boolean",
    "integer",
    "timezone",
    "string_map",
    "style_map",
    "home_layout",
]


@dataclass(frozen=True, slots=True)
class ManagedSetting:
    key: str
    category: str
    kind: SettingKind
    default: Any
    label_fa: str
    description_fa: str
    minimum: int | None = None
    maximum: int | None = None
    allowed_keys: frozenset[str] | None = None
    value_max_length: int | None = None


CONTENT_KEYS = frozenset(
    {
        "welcome_title",
        "welcome_instruction",
        "tutorial",
        "faq",
        "support_intro",
        "support_prompt",
        "support_sent",
        "forced_join",
        "membership_verified",
    }
)
BUTTON_KEYS = frozenset(
    {
        "buy",
        "subscription",
        "language",
        "support",
        "convert",
    "music",
        "tutorial",
        "faq",
        "admin",
        "check_membership",
        "back_home",
    }
)
BUTTON_STYLES = frozenset({"default", "primary", "success", "danger"})
HOME_MENU_BUTTON_KEYS = (
    "buy",
    "subscription",
    "support",
    "language",
    "convert",
    "music",
    "tutorial",
    "faq",
    "admin",
)
HOME_MENU_BUTTON_KEY_SET = frozenset(HOME_MENU_BUTTON_KEYS)
DEFAULT_HOME_LAYOUT = {
    "columns": 2,
    "order": list(HOME_MENU_BUTTON_KEYS),
}


MANAGED_SETTINGS: dict[str, ManagedSetting] = {
    "bot.maintenance_mode": ManagedSetting(
        key="bot.maintenance_mode",
        category="bot",
        kind="boolean",
        default=False,
        label_fa="حالت تعمیرات",
        description_fa="جلوگیری موقت از شروع دانلود و خرید جدید",
    ),
    "downloads.public_reuse": ManagedSetting(key="downloads.public_reuse", category="downloads", kind="boolean",
        default=True, minimum=None, maximum=None, label_fa='استفاده دوباره از فایل عمومی', description_fa='ارسال خروجی عمومی یکسان از تلگرام بدون دانلود دوباره'),
    "downloads.reuse_minutes": ManagedSetting(key="downloads.reuse_minutes", category="downloads", kind="integer",
        default=60, minimum=1, maximum=1440, label_fa='عمر شناسه فایل عمومی (دقیقه)', description_fa='پس از این زمان منبع دوباره دریافت می\u200cشود'),
    "downloads.queue_limit": ManagedSetting(key="downloads.queue_limit", category="downloads", kind="integer",
        default=200, minimum=5, maximum=50000, label_fa='ظرفیت صف دانلود', description_fa='سقف مجموع درخواست\u200cهای در صف، در حال پردازش و متوقف'),
    "downloads.metadata_parallel": ManagedSetting(key="downloads.metadata_parallel", category="downloads", kind="integer",
        default=4, minimum=1, maximum=32, label_fa='بررسی هم\u200cزمان لینک\u200cها', description_fa='سقف بررسی اطلاعات لینک در کل سرویس\u200cها'),
    "downloads.metadata_seconds": ManagedSetting(key="downloads.metadata_seconds", category="downloads", kind="integer",
        default=120, minimum=0, maximum=600, label_fa='عمر اطلاعات لینک (ثانیه)', description_fa='ذخیره کوتاه\u200cمدت اطلاعات پست عمومی؛ صفر یعنی غیرفعال'),
    "downloads.instagram_interval_ms": ManagedSetting(key="downloads.instagram_interval_ms", category="downloads", kind="integer",
        default=1000, minimum=250, maximum=10000, label_fa='فاصله درخواست اینستاگرام (میلی\u200cثانیه)', description_fa='حداقل فاصله درخواست\u200cهای اطلاعات به اینستاگرام؛ تضمین رفع محدودیت نیست'),
    "downloads.worker_processes": ManagedSetting(key="downloads.worker_processes", category="downloads", kind="integer",
        default=2, minimum=1, maximum=16, label_fa='پردازشگر دانلود', description_fa='تعداد پردازشگرها؛ اعمال پس از راه\u200cاندازی مجدد سرویس Worker'),
    "downloads.spam_metadata_per_minute": ManagedSetting(key="downloads.spam_metadata_per_minute", category="downloads", kind="integer",
        default=20, minimum=0, maximum=120, label_fa="حد بررسی لینک در دقیقه", description_fa="سقف فنی برای هر کاربر؛ صفر یعنی غیرفعال (مستقل از سهمیه پلن)"),
    "downloads.spam_download_per_minute": ManagedSetting(key="downloads.spam_download_per_minute", category="downloads", kind="integer",
        default=12, minimum=0, maximum=120, label_fa="حد درخواست دانلود در دقیقه", description_fa="سقف فنی برای هر کاربر؛ صفر یعنی غیرفعال (مستقل از سهمیه پلن)"),
    "downloads.spam_music_per_minute": ManagedSetting(key="downloads.spam_music_per_minute", category="downloads", kind="integer",
        default=8, minimum=0, maximum=120, label_fa="حد درخواست موزیک‌یاب در دقیقه", description_fa="سقف فنی برای هر کاربر؛ صفر یعنی غیرفعال (مستقل از سهمیه پلن)"),
    "downloads.music_worker_processes": ManagedSetting(key="downloads.music_worker_processes", category="downloads", kind="integer",
        default=1, minimum=1, maximum=24, label_fa="پردازشگر موزیک‌یاب", description_fa="تعداد پردازشگر موزیک‌یاب؛ اعمال پس از راه‌اندازی مجدد Worker و کنترل حافظه"),
    "downloads.music_queue_limit": ManagedSetting(key="downloads.music_queue_limit", category="downloads", kind="integer",
        default=40, minimum=1, maximum=5000, label_fa="ظرفیت صف موزیک‌یاب", description_fa="سقف درخواست‌های فعال موزیک‌یاب؛ حداکثر نصف صف مشترک"),
    "downloads.music_public_cache_seconds": ManagedSetting(key="downloads.music_public_cache_seconds", category="downloads", kind="integer",
        default=86400, minimum=0, maximum=86400, label_fa="عمر کش تشخیص عمومی آهنگ", description_fa="زمان نگهداری اطلاعات تشخیص لینک عمومی (ثانیه)؛ صفر یعنی غیرفعال"),
    "downloads.music_cache_entries": ManagedSetting(key="downloads.music_cache_entries", category="downloads", kind="integer",
        default=10000, minimum=128, maximum=50000, label_fa="ظرفیت کش تشخیص آهنگ", description_fa="حداکثر تعداد رکوردهای اطلاعات تشخیص؛ بدون ذخیره فایل"),
    "downloads.recognition_interval_ms": ManagedSetting(key="downloads.recognition_interval_ms", category="downloads", kind="integer",
        default=1000, minimum=250, maximum=10000, label_fa="فاصله درخواست تشخیص آهنگ (میلی‌ثانیه)",
        description_fa="حداقل فاصله تماس با سرویس تشخیص؛ زمان انتظار اعلام‌شدهٔ سرویس نیز رعایت می‌شود"),
    "downloads.enabled": ManagedSetting(
        key="downloads.enabled",
        category="downloads",
        kind="boolean",
        default=True,
        label_fa="دانلود برای کاربران",
        description_fa="اجازه بررسی لینک و ایجاد دانلود جدید",
    ),
    "payments.enabled": ManagedSetting(
        key="payments.enabled",
        category="payments",
        kind="boolean",
        default=True,
        label_fa="خرید اشتراک",
        description_fa="اجازه شروع خرید و ارسال رسید جدید",
    ),
    "payments.receipt_max_size_mb": ManagedSetting(
        key="payments.receipt_max_size_mb",
        category="payments",
        kind="integer",
        default=10,
        minimum=1,
        maximum=50,
        label_fa="حداکثر حجم رسید",
        description_fa="حداکثر حجم تصویر یا PDF رسید به مگابایت",
    ),
    "quota.timezone": ManagedSetting(
        key="quota.timezone",
        category="quota",
        kind="timezone",
        default="Asia/Tehran",
        label_fa="منطقه زمانی سهمیه",
        description_fa="مرز نیمه‌شب برای بازنشانی سهمیه روزانه",
    ),
    "bot.content.fa": ManagedSetting(
        key="bot.content.fa",
        category="bot_content",
        kind="string_map",
        default={},
        label_fa="متن‌های فارسی کاربران",
        description_fa="متن صفحه شروع، آموزش، سوالات متداول و پشتیبانی",
        allowed_keys=CONTENT_KEYS,
        value_max_length=3900,
    ),
    "bot.content.en": ManagedSetting(
        key="bot.content.en",
        category="bot_content",
        kind="string_map",
        default={},
        label_fa="متن‌های انگلیسی کاربران",
        description_fa="English start, help, FAQ and support text",
        allowed_keys=CONTENT_KEYS,
        value_max_length=3900,
    ),
    "bot.buttons.fa": ManagedSetting(
        key="bot.buttons.fa",
        category="bot_buttons",
        kind="string_map",
        default={},
        label_fa="عنوان فارسی دکمه‌ها",
        description_fa="عنوان همه دکمه‌های اصلی کاربران",
        allowed_keys=BUTTON_KEYS,
        value_max_length=64,
    ),
    "bot.buttons.en": ManagedSetting(
        key="bot.buttons.en",
        category="bot_buttons",
        kind="string_map",
        default={},
        label_fa="عنوان انگلیسی دکمه‌ها",
        description_fa="English labels for every main user button",
        allowed_keys=BUTTON_KEYS,
        value_max_length=64,
    ),
    "bot.button_styles.fa": ManagedSetting(
        key="bot.button_styles.fa",
        category="bot_buttons",
        kind="style_map",
        default={},
        label_fa="رنگ دکمه‌های فارسی",
        description_fa="رنگ دکمه‌های اصلی بر اساس سبک‌های رسمی تلگرام",
        allowed_keys=BUTTON_KEYS,
    ),
    "bot.button_styles.en": ManagedSetting(
        key="bot.button_styles.en",
        category="bot_buttons",
        kind="style_map",
        default={},
        label_fa="رنگ دکمه‌های انگلیسی",
        description_fa="Telegram styles for English built-in buttons",
        allowed_keys=BUTTON_KEYS,
    ),
    "bot.home_layout.fa": ManagedSetting(
        key="bot.home_layout.fa",
        category="bot_buttons",
        kind="home_layout",
        default=DEFAULT_HOME_LAYOUT,
        label_fa="چیدمان منوی فارسی",
        description_fa="ترتیب دکمه‌های اصلی و تعداد دکمه در هر ردیف",
    ),
    "bot.home_layout.en": ManagedSetting(
        key="bot.home_layout.en",
        category="bot_buttons",
        kind="home_layout",
        default=DEFAULT_HOME_LAYOUT,
        label_fa="چیدمان منوی انگلیسی",
        description_fa="Order and row size for English main-menu buttons",
    ),
}


MUSIC_CAPACITY_KEYS = frozenset({
    "downloads.spam_metadata_per_minute",
    "downloads.spam_download_per_minute",
    "downloads.spam_music_per_minute",

    "downloads.music_worker_processes", "downloads.music_queue_limit",
    "downloads.music_public_cache_seconds", "downloads.music_cache_entries",
    "downloads.recognition_interval_ms",
})

from app.tool_texts import TOOL_TEXTS, validate_tool_text
for _language in ("fa", "en"):
    _key = f"bot.tool_texts.{_language}"
    MANAGED_SETTINGS[_key] = ManagedSetting(key=_key, category="bot_content", kind="string_map",
        default={}, label_fa=f"متن‌های آهنگ و عکس ({_language})", description_fa="پیام‌ها و دکمه‌های آهنگ و عکس",
        allowed_keys=frozenset(TOOL_TEXTS))


def validate_managed_setting(key: str, value: Any) -> Any:
    definition = MANAGED_SETTINGS.get(key)
    if definition is None:
        return value

    if definition.kind == "boolean":
        if not isinstance(value, bool):
            raise SettingValidationError("Setting value must be boolean")
        return value

    if definition.kind == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise SettingValidationError("Setting value must be an integer")
        if definition.minimum is not None and value < definition.minimum:
            raise SettingValidationError("Setting value is below minimum")
        if definition.maximum is not None and value > definition.maximum:
            raise SettingValidationError("Setting value is above maximum")
        return value

    if definition.kind == "timezone":
        normalized = str(value or "").strip()
        try:
            ZoneInfo(normalized)
        except ZoneInfoNotFoundError as exc:
            raise SettingValidationError("Unknown IANA timezone") from exc
        return normalized

    if definition.kind == "string_map":
        if not isinstance(value, dict):
            raise SettingValidationError("Setting value must be an object")
        allowed_keys = definition.allowed_keys or frozenset()
        if not set(value).issubset(allowed_keys):
            raise SettingValidationError("Setting contains an unknown text key")
        maximum = definition.value_max_length or 3900
        normalized: dict[str, str] = {}
        for raw_key, raw_value in value.items():
            if not isinstance(raw_value, str):
                raise SettingValidationError("Text setting values must be strings")
            rendered = raw_value.strip()
            if not rendered:
                raise SettingValidationError("Text setting values cannot be blank")
            if len(rendered) > maximum:
                raise SettingValidationError("Text setting value is too long")
            if key.startswith("bot.tool_texts."):
                try:
                    rendered = validate_tool_text(raw_key, rendered)
                except ValueError as exc:
                    raise SettingValidationError(str(exc)) from None
            normalized[str(raw_key)] = rendered
        return normalized

    if definition.kind == "style_map":
        if not isinstance(value, dict):
            raise SettingValidationError("Button styles must be an object")
        allowed_keys = definition.allowed_keys or frozenset()
        if not set(value).issubset(allowed_keys):
            raise SettingValidationError("Setting contains an unknown button key")
        normalized: dict[str, str] = {}
        for raw_key, raw_value in value.items():
            style = str(raw_value or "").strip().lower()
            if style not in BUTTON_STYLES:
                raise SettingValidationError("Unsupported Telegram button style")
            normalized[str(raw_key)] = style
        return normalized

    if definition.kind == "home_layout":
        if not isinstance(value, dict):
            raise SettingValidationError("Home menu layout must be an object")
        columns = value.get("columns")
        if isinstance(columns, bool) or not isinstance(columns, int) or columns not in {1, 2, 3}:
            raise SettingValidationError("Home menu columns must be 1, 2, or 3")
        order = value.get("order")
        if not isinstance(order, list) or any(not isinstance(key, str) for key in order):
            raise SettingValidationError("Home menu order must be a list of button keys")
        if len(order) != len(HOME_MENU_BUTTON_KEYS) or set(order) != HOME_MENU_BUTTON_KEY_SET:
            raise SettingValidationError("Home menu order must contain each built-in button exactly once")
        return {"columns": columns, "order": list(order)}

    raise SettingValidationError("Unsupported managed setting type")


async def get_managed_setting(
    session: AsyncSession,
    key: str,
) -> Any:
    definition = MANAGED_SETTINGS[key]
    value = await ApplicationSettingsService(session).get_value(
        key,
        definition.default,
    )
    try:
        return validate_managed_setting(key, value)
    except SettingValidationError:
        return definition.default


async def get_receipt_max_size_mb(session: AsyncSession) -> int:
    value = await get_managed_setting(
        session,
        "payments.receipt_max_size_mb",
    )
    return int(value)


class PublicOperationDisabled(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)

    def detail(self) -> dict[str, str]:
        return {"code": self.code, "message": str(self)}


async def ensure_public_operation(
    session: AsyncSession,
    operation: Literal["downloads", "payments"],
) -> None:
    if await get_managed_setting(session, "bot.maintenance_mode"):
        raise PublicOperationDisabled(
            "maintenance_mode",
            "The bot is temporarily in maintenance mode",
        )

    enabled_key = f"{operation}.enabled"
    if not await get_managed_setting(session, enabled_key):
        raise PublicOperationDisabled(
            f"{operation}_disabled",
            f"New {operation} are temporarily disabled",
        )
