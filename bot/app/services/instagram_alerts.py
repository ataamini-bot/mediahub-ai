"""Separate public Instagram maintenance copy from bounded operator alerts."""
import asyncio
import logging
import re
from time import monotonic
from urllib.parse import urlsplit

from app.services.topic_delivery import notification_routes

logger = logging.getLogger(__name__)

REASONS = {
    "instagram_rate_limited": "محدودیت موقت اینستاگرام (HTTP 429 یا مکث پس از آن)",
    "instagram_backup_limit": "سقف درخواست‌های پشتیبان تکمیل شده است.",
    "instagram_backup_unavailable": "دریافت از پشتیبان ممکن نشد.",
}
STAGES = {
    "metadata": "دریافت اطلاعات پیش از انتخاب کیفیت",
    "admission": "ثبت درخواست دانلود",
    "worker": "دریافت فایل در Worker",
    "music": "دریافت نمونه برای تشخیص آهنگ",
}
PENDING = "instagram_backup_pending"


def instagram_code(error, source_url=None):
    """Match typed API failures, persisted worker codes and legacy IG 429s only."""
    detail = getattr(error, "detail", error)
    if isinstance(detail, dict):
        detail = detail.get("code")
    code = str(detail or "").strip()
    if code in REASONS or code == PENDING:
        return code
    if not re.search(r"\bHTTP(?: Error)?\s+429\b|\b429:\s*Too Many Requests\b", code, re.I):
        return None
    try:
        host = (urlsplit(str(source_url or "")).hostname or "").lower()
    except ValueError:
        return None
    if host == "instagram.com" or host.endswith(".instagram.com") or "[instagram]" in code.lower():
        return "instagram_rate_limited"
    return None


class InstagramAlerts:
    """One in-flight task per reason/stage and a shared Redis window across restarts."""
    def __init__(self):
        self.bot = self.redis = None
        self.tasks = {}
        self.next_try = {}

    def bind(self, bot, redis):
        self.bot, self.redis = bot, redis

    def report(self, code, stage, *, retry_after=None, job_id=None):
        if self.bot is None or code not in REASONS or stage not in STAGES:
            return
        key = (code, stage)
        if key in self.tasks or self.next_try.get(key, 0) > monotonic():
            return
        self.tasks[key] = asyncio.create_task(self._notify(key, retry_after, job_id))

    async def _notify(self, key, retry_after, job_id):
        code, stage = key
        cooldown = 60
        try:
            async with asyncio.timeout(10):
                routes = await notification_routes()
                chat = routes.get("chat_id")
                topic = (routes.get("topics") or {}).get("monitoring")
                if not routes.get("enabled"):
                    return
                if type(chat) is not int or chat >= 0 or type(topic) is not int or topic <= 0:
                    logger.warning("Instagram alert skipped: monitoring group or topic missing")
                    return
                slot = f"mediahub:ig-alert:{self.bot.id}:{chat}:{topic}:{code}:{stage}"
                if not await self.redis.set(slot, "1", nx=True, ex=900):
                    return
                # No raw exception, upstream response, user identity or signed URL.
                lines = ["⚠️ گزارش اینستاگرام", REASONS[code], f"کد: {code}",
                         f"مرحله: {STAGES[stage]} ({stage})"]
                if code == "instagram_rate_limited" and type(retry_after) is int and retry_after > 0:
                    lines.append(f"مکث اعلام‌شده: {retry_after} ثانیه")
                if type(job_id) is int and job_id > 0:
                    lines.append(f"شمارهٔ دانلود: {job_id}")
                lines.append("بررسی وضعیت پشتیبان: /igbackup در گفت‌وگوی خصوصی ربات")
                await self.bot.send_message(chat_id=chat, message_thread_id=topic,
                                            text="\n".join(lines), parse_mode=None)
                cooldown = 900
        except Exception as exc:
            logger.warning("Instagram monitoring alert failed: %s", type(exc).__name__)
        finally:
            self.next_try[key] = monotonic() + cooldown
            self.tasks.pop(key, None)

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
        self.next_try.clear()
        self.bot = self.redis = None


alerts = InstagramAlerts()
