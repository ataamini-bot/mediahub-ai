"""Private, explicitly configured Bright Data accounts. Never return credentials."""
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import func, select, update, text

from app.models.app_setting import ApplicationSetting
from app.models.source_request import SourceRequest
from app.services.application_settings import ApplicationSettingsService

PREFIX = "sources.brightdata."
SLOTS = (1, 2, 3, 4, 5)
KEYS = {n: PREFIX + ("token" if n == 1 else f"token{n}") for n in SLOTS}
SETTINGS = [PREFIX+"config", PREFIX+"order", *KEYS.values()]


class BackupConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool = False
    daily_limit: int = Field(default=30, ge=1, le=500)
    monthly_limit: int = Field(default=500, ge=1, le=5000)


class BackupChange(BackupConfig):
    actor_telegram_id: int = Field(gt=0)
    expected_version: int = Field(ge=0)
    slot: int = Field(default=1, ge=1, le=len(SLOTS))
    promote: bool = False
    token: SecretStr | None = None


def validate(key, value, sensitive, category):
    if category != "sources" or key not in SETTINGS:
        raise ValueError("Unknown source setting")
    if key in KEYS.values():
        if (not sensitive or not isinstance(value, str) or len(value) > 512
                or any(not 33 <= ord(c) <= 126 for c in value)):
            raise ValueError("Source keys must be encrypted strings")
        return value
    if sensitive:
        raise ValueError("Invalid source configuration")
    if key == PREFIX+"order":
        if (not isinstance(value, list) or not all(type(v) is int for v in value)
                or sorted(value) != list(SLOTS)):
            raise ValueError("Invalid priority order")
        return value
    return BackupConfig.model_validate(value).model_dump()


def _settings():
    return select(ApplicationSetting).where(ApplicationSetting.key.in_(SETTINGS))


def _decode(rows):
    data = {row.key: row for row in rows}
    row = data.get(PREFIX+"config")
    config = BackupConfig.model_validate(row.value_json if row else {}).model_dump()
    order = data.get(PREFIX+"order")
    slots = validate(order.key, order.value_json, False, "sources") if order else SLOTS
    accounts = {}
    for slot in slots:
        setting = data.get(KEYS[slot])
        if setting and setting.is_sensitive and setting.encrypted_value:
            token = ApplicationSettingsService.decrypt_value(setting.encrypted_value)
            if token:
                accounts[slot] = validate(setting.key, token, True, "sources")
    return dict(config, version=row.version if row else 0, accounts=accounts)


def worker_config(db):
    return _decode(db.scalars(_settings()).all())


async def read_config(db):
    return _decode((await db.scalars(_settings())).all())


async def public_config(db):
    config = await read_config(db)
    accounts = config.pop("accounts")
    config["token_configured"] = bool(accounts)
    config["slots"] = list(accounts)
    config["max_slots"] = len(SLOTS)
    now = datetime.now(timezone.utc)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for label, start in (("month_used", day.replace(day=1)), ("day_used", day)):
        config[label] = await db.scalar(select(func.count()).select_from(SourceRequest).where(
            SourceRequest.provider == "brightdata", SourceRequest.created_at >= start))
    return config


async def configure(db, payload, context):
    from app.services.instagram_backup import LOCK
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LOCK})
    before = await read_config(db)
    if payload.expected_version != before["version"]:
        raise ValueError("Configuration changed; reopen the panel")
    service = ApplicationSettingsService(db)
    accounts = before["accounts"]
    actor = dict(category="sources", actor_user_id=context.user_id,
                 actor_telegram_id=payload.actor_telegram_id)
    slot = payload.slot
    if payload.promote and (slot not in accounts or payload.token is not None):
        raise ValueError("Choose an existing account")
    if payload.token is not None:
        token = payload.token.get_secret_value().strip()
        if token and any(token == key for n, key in accounts.items() if n != slot):
            raise ValueError("Already configured")
        if token:
            accounts[slot] = token
        else:
            accounts.pop(slot, None)
        await service.set_value(key=KEYS[slot], value=token, is_sensitive=True, **actor)
    if payload.enabled and not accounts:
        raise ValueError("Add the API key before enabling the backup")
    if payload.promote or payload.token is not None:
        # Keep numbered slots stable and append new accounts at the end.
        order = list(accounts) + [n for n in SLOTS if n not in accounts]
        if payload.promote:
            order.remove(slot)
            order.insert(0, slot)
        await service.set_value(key=PREFIX+"order", value=order, is_sensitive=False, **actor)
    await service.set_value(key=PREFIX+"config", is_sensitive=False, **actor,
                            value=payload.model_dump(include=set(BackupConfig.model_fields)))
    return await public_config(db)


async def disable_after_restore(db):
    """A restored counter cannot know calls made after that backup was taken."""
    row = await db.scalar(select(ApplicationSetting).where(ApplicationSetting.key == PREFIX + "config").with_for_update())
    if row:
        row.value_json = {**(row.value_json or {}), "enabled": False}
        row.version += 1
    await db.execute(update(SourceRequest).values(status="restored", snapshot_id=None))
