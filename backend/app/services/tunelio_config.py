"""Opt-in YouTube video backup. All settings and debits share one short DB lock."""
import asyncio
from datetime import timedelta, timezone
import getpass
import hashlib
import hmac
import re
import sys
import warnings

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, func, select, text

from app.core.config import settings
from app.models.app_setting import ApplicationSetting
from app.models.source_request import SourceRequest as Request
from app.services.application_settings import ApplicationSettingsService as Settings

PREFIX = "sources.tunelio."
CONFIG, TOKEN = PREFIX + "config", PREFIX + "token"
INFO, CREATE = "tunelio_info", "tunelio_create"
INFO_COST, CREATE_COST = 6, 10
TOTAL = INFO_COST + CREATE_COST
LIFETIME = 600
LOCK = text("SELECT pg_advisory_xact_lock(817504227)")


class Unavailable(RuntimeError):
    def __init__(self):
        super().__init__("youtube_backup_unavailable")


def ensure(ok):
    if not ok:
        raise Unavailable()


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool = False
    daily: int = Field(default=32, ge=0, le=10_000_000)
    monthly: int = Field(default=64, ge=0, le=100_000_000)
    per_user: int = Field(default=16, ge=0, le=10_000_000)
    reserve: int = Field(default=4, ge=0, le=100_000_000)


def validate(key, value, sensitive, category):
    if category == "sources":
        if key == CONFIG and not sensitive:
            return Limits.model_validate(value).model_dump()
        if key == TOKEN and sensitive and isinstance(value, str) and re.fullmatch(r"[!-~]{0,512}", value):
            return value
    raise ValueError("Invalid YouTube backup setting")


def digest(value):
    return hmac.new(settings.telegram_bot_token.encode(), ("tunelio:" + value).encode(),
                    hashlib.sha256).hexdigest()


def read(rows):
    by_key = {row.key: row for row in rows}
    row = by_key.get(CONFIG)
    config = Limits.model_validate(row.value_json if row else {})
    key = by_key.get(TOKEN)
    secret = key.encrypted_value if key and key.is_sensitive else None
    return config, row.version if row else 0, secret


ROWS = select(ApplicationSetting).where(ApplicationSetting.key.in_([CONFIG, TOKEN]))


def runtime(db, version=None):
    config, current, secret = read(db.scalars(ROWS).all())
    ensure(config.enabled and secret and (version is None or current == version))
    return config, current, secret


def usage(now, actor=None, key_ref=None):
    """Count every attempt. Hold 10 extra credits while a menu is usable."""
    now = now.astimezone(timezone.utc)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month = day.replace(day=1)
    held = (Request.provider == INFO) & (Request.status == "held") & (
        Request.created_at > now - timedelta(seconds=LIFETIME))
    amount = case((Request.provider == CREATE, CREATE_COST),
                  (held, TOTAL), else_=INFO_COST)
    today = Request.created_at >= day
    return select(
        func.coalesce(func.sum(amount).filter(today), 0).label("daily"),
        func.coalesce(func.sum(amount).filter(Request.created_at >= month), 0).label("monthly"),
        func.coalesce(func.sum(amount).filter(today, Request.account_ref == actor), 0).label("per_user"),
        func.count().filter(held).label("holds"),
        func.min(Request.credits_after).filter(
            Request.snapshot_id == key_ref, Request.created_at > now - timedelta(seconds=120)
        ).label("ceiling"),
    ).where(Request.provider.in_([INFO, CREATE]),
            Request.created_at >= min(month, now - timedelta(seconds=LIFETIME)))


def room(config, spent, cost, *, monthly_cost=None):
    return (spent.daily + cost <= config.daily and spent.per_user + cost <= config.per_user
            and spent.monthly + (cost if monthly_cost is None else monthly_cost) <= config.monthly)


async def public_config(db):
    config, version, secret = read((await db.scalars(ROWS)).all())
    counts = (await db.execute(usage(await db.scalar(select(func.clock_timestamp()))))).one()
    return dict(**config.model_dump(), version=version, token_configured=bool(secret),
                daily_used=counts.daily, monthly_used=counts.monthly, pending=counts.holds)


async def configure(db, context, version, changes, *, new_key=None):
    """Setting a key always disables spending. Activation is a separate action."""
    await db.execute(LOCK)
    config, current, secret = read((await db.scalars(ROWS.execution_options(populate_existing=True))).all())
    if current != version:
        raise ValueError("Reopen the panel")
    values = Limits.model_validate({**config.model_dump(), **changes})
    service = Settings(db)
    who = dict(category="sources", actor_user_id=context.user_id, actor_telegram_id=context.telegram_id)
    if new_key is not None:
        values.enabled = False
        await service.set_value(key=TOKEN, value=new_key, is_sensitive=True, **who)
    if values.enabled:
        if not secret or min(values.daily, values.monthly, values.per_user) < TOTAL:
            raise ValueError("Key and limits required")
        if not config.enabled:
            if not context.is_superadmin:
                raise ValueError("Only a superadmin can enable the backup")
            ensure(validate(TOKEN, Settings.decrypt_value(secret), True, "sources"))
    await service.set_value(key=CONFIG, value=values.model_dump(), is_sensitive=False, **who)
    return await public_config(db)


async def disable_after_restore(db):
    row = await db.scalar(select(ApplicationSetting).where(ApplicationSetting.key == CONFIG).with_for_update())
    if row:
        row.value_json = {**(row.value_json or {}), "enabled": False}
        row.version += 1


async def local(action):
    from app.db.session import AsyncSessionLocal
    from app.services.admin_access import AdminAccessService
    async with AsyncSessionLocal() as db:
        state = await public_config(db)
        if action != "status":
            actor = await AdminAccessService(db).require_permission(settings.telegram_superadmin_id, "settings.manage")
            ensure(actor.is_superadmin)
            await db.rollback()
            key = None
            if action == "set-key":
                ensure(sys.stdin.isatty())
                with warnings.catch_warnings():
                    warnings.simplefilter("error", getpass.GetPassWarning)
                    key = getpass.getpass("Tunelio API key (hidden): ").strip()
                ensure(key)
                validate(TOKEN, key, True, "sources")
            state = await configure(db, actor, state["version"], {"enabled": False}, new_key=key)
            await db.commit()
        print("TUNELIO_ENABLED=" + str(state["enabled"]), "KEY_CONFIGURED=" + str(state["token_configured"]))
        print(f"DAILY={state['daily_used']}/{state['daily']} MONTHLY={state['monthly_used']}/{state['monthly']} "
              f"PER_USER={state['per_user']} RESERVE={state['reserve']} PENDING={state['pending']}")


if __name__ == "__main__":
    if sys.argv[1:] not in (["status"], ["set-key"], ["disable"]):
        sys.exit("Usage: python -m app.services.tunelio_config status|set-key|disable")
    try:
        asyncio.run(local(sys.argv[1]))
    except (Exception, KeyboardInterrupt):
        sys.exit("Configuration failed. Check the superadmin, encryption key and database.")
