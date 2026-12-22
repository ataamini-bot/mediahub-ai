"""Read the account's free tier; never fall back to paid usage on an error."""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import time

import httpx
from sqlalchemy import func, select

from app.core.config import settings
from app.models.source_request import SourceRequest

CREDITS_URL = "https://api.brightdata.com/trials/free_tier"
RESERVE = 5
LOW = 100


def account_ref(token):
    return hmac.new(settings.telegram_bot_token.encode(), b"brightdata:" + token.encode(),
                    hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class Balance:
    status: str
    left: int | None = None
    included: int | None = None

    def available(self, ceiling):
        if self.left is None:
            return None
        return min(self.left, ceiling) if ceiling is not None else self.left


def read_balance(token):
    """Fixed origin, no redirects/proxies, no upstream headers/body in errors."""
    try:
        deadline = time.monotonic() + 4
        with httpx.Client(timeout=2, follow_redirects=False, trust_env=False) as client:
            with client.stream("GET", CREDITS_URL, headers={
                "Authorization": "Bearer " + token, "Accept-Encoding": "identity"
            }) as response:
                if response.status_code in (401, 403):
                    return Balance("permission")
                if response.status_code != 200:
                    return Balance("unavailable")
                raw = bytearray()
                for chunk in response.iter_bytes(1024):
                    if len(raw) + len(chunk) > 4096 or time.monotonic() > deadline:
                        return Balance("unavailable")
                    raw.extend(chunk)
        body = json.loads(raw)
        if not isinstance(body, dict):
            return Balance("unavailable")
        if body.get("is_enabled") is False:
            return Balance("disabled")
        included, used, left = (body.get(k + "_credits") for k in ("included", "used", "left"))
        if (body.get("is_enabled") is not True
                or any(type(n) is not int or not 0 <= n < 2**31 for n in (included, used, left))
                or not included or left > included or abs(included - used - left) > 1):
            return Balance("unavailable")
        return Balance("ok", left, included)
    except (httpx.HTTPError, httpx.StreamError, ValueError, OSError, RecursionError):
        return Balance("unavailable")


def preflight(token):
    """Briefly cache denials only. Never authorize spending from Redis."""
    from app.services.source_capacity import storage
    from redis import RedisError

    month = datetime.now(timezone.utc).strftime("%Y%m")
    key = f"mediahub:ig-credit-backoff:{month}:{account_ref(token)}"
    try:
        with storage() as cache:
            hold = cache.get(key)
        if hold == "stop":
            return Balance("ok", 0)
        if hold in ("permission", "disabled", "unavailable"):
            return Balance(hold)
    except (OSError, ValueError, RedisError):
        pass
    balance = read_balance(token)
    if balance.left is None or balance.left <= RESERVE:
        reason = "stop" if balance.left is not None else balance.status
        try:
            with storage() as cache:
                cache.set(key, reason, ex=300 if reason == "stop" else 30)
        except (OSError, ValueError, RedisError):
            pass
    return balance


def ceilings(month):
    """The last known credit ceiling survives parallel requests and billing lag."""
    return select(SourceRequest.account_ref, func.min(SourceRequest.credits_after)).where(
        SourceRequest.provider == "brightdata", SourceRequest.created_at >= month,
        SourceRequest.account_ref.is_not(None)).group_by(SourceRequest.account_ref)


# Only allow-listed, non-sensitive events go to the monitoring process. A
# Telegram outage never delays a trigger or changes the reservation decision.
_PREFIX = "mediahub:ig-credits:v1:"
_ALERTS = {
    "low": "اعتبار رایگان رو به پایان است.",
    "stop": "اعتبار قابل استفاده کافی نیست؛ این حساب فعلاً کنار گذاشته شد.",
    "permission": "کلید یا مجوز خواندن اعتبار را بررسی کنید.",
    "disabled": "سهمیهٔ رایگان فعال نیست.",
    "unavailable": "بررسی اعتبار موقتاً ممکن نیست.",
}


def warn(slot, status):
    from app.services.source_capacity import storage
    try:
        with storage() as cache:
            cache.set(_PREFIX + str(slot), status, ex=600)
    except Exception:
        pass


def flush_alerts(routes):
    from app.services.admin_notifications import send_admin_notification
    from app.services.instagram_backup_config import SLOTS
    from app.services.source_capacity import storage

    chat = routes.get("chat_id")
    topic = (routes.get("topics") or {}).get("monitoring")
    if (not routes.get("enabled") or type(chat) is not int or chat >= 0
            or type(topic) is not int or topic <= 0):
        return
    with storage() as cache, cache.pipeline() as pipe:
        for slot in SLOTS:
            pipe.getdel(_PREFIX + str(slot))
        alerts = pipe.execute()
    lines = [f"حساب {slot}: {_ALERTS[status]}" for slot, status in zip(SLOTS, alerts)
             if status in _ALERTS]
    if lines:
        message = "\n".join(["⚠️ اعتبار پشتیبان اینستاگرام", *lines,
                             "بررسی حساب‌ها: /igbackup در چت خصوصی ربات"])
        send_admin_notification("monitoring", message, dedup_seconds=21600, routes_override=routes)
