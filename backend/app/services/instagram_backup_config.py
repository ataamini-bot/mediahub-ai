"""Opt-in external source settings; tokens are encrypted and never returned."""
from datetime import datetime, timezone
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import func, select, update, text
from app.models.app_setting import ApplicationSetting
from app.models.source_request import SourceRequest
from app.services.application_settings import ApplicationSettingsService

PREFIX = "sources.brightdata."


class BackupConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool = False
    daily_limit: int = Field(default=30, ge=1, le=500)
    monthly_limit: int = Field(default=500, ge=1, le=5000)


class BackupChange(BackupConfig):
    actor_telegram_id: int = Field(gt=0)
    expected_version: int = Field(ge=0)
    token: SecretStr | None = None


def validate(key, value, sensitive, category):
    if category != "sources" or key not in {PREFIX + "config", PREFIX + "token"}:
        raise ValueError("Unknown source setting")
    if key.endswith("token"):
        if not sensitive or not isinstance(value, str) or len(value) > 512 or any(c.isspace() or ord(c) < 32 for c in value):
            raise ValueError("Source keys must be encrypted strings")
        return value
    if sensitive:
        raise ValueError("Invalid source configuration")
    return BackupConfig.model_validate(value).model_dump()


def worker_config(db):
    rows = db.scalars(select(ApplicationSetting).where(ApplicationSetting.key.in_(
        [PREFIX + "config", PREFIX + "token"]))).all()
    values = {row.key: ApplicationSettingsService.decrypt_value(row.encrypted_value)
              if row.is_sensitive and row.encrypted_value else row.value_json for row in rows}
    return {**BackupConfig.model_validate(values.get(PREFIX + "config") or {}).model_dump(),
            "token": values.get(PREFIX + "token") or ""}


async def public_config(db):
    service = ApplicationSettingsService(db)
    config = BackupConfig.model_validate(await service.get_value(PREFIX + "config", {})).model_dump()
    config["token_configured"] = bool(await service.get_value(PREFIX + "token", ""))
    row = await db.scalar(select(ApplicationSetting).where(ApplicationSetting.key == PREFIX + "config"))
    config["version"] = row.version if row else 0
    now = datetime.now(timezone.utc)
    month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for label, start in (("month_used", month), ("day_used", day)):
        config[label] = await db.scalar(select(func.count()).select_from(SourceRequest).where(
            SourceRequest.provider == "brightdata", SourceRequest.created_at >= start))
    return config


async def configure(db, payload, context):
    from app.services.instagram_backup import LOCK
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LOCK})
    row = await db.scalar(select(ApplicationSetting).where(ApplicationSetting.key == PREFIX + "config"))
    if payload.expected_version != (row.version if row else 0):
        raise ValueError("Configuration changed; reopen the panel")
    service = ApplicationSettingsService(db)
    token = payload.token.get_secret_value().strip() if payload.token is not None else None
    if token is not None:
        await service.set_value(key=PREFIX + "token", category="sources", value=token, is_sensitive=True,
            actor_user_id=context.user_id, actor_telegram_id=payload.actor_telegram_id)
    if payload.enabled and not await service.get_value(PREFIX + "token", ""):
        raise ValueError("Add the API key before enabling the backup")
    await service.set_value(key=PREFIX + "config", category="sources",
        value=payload.model_dump(exclude={"token", "actor_telegram_id", "expected_version"}), is_sensitive=False,
        actor_user_id=context.user_id, actor_telegram_id=payload.actor_telegram_id)
    return await public_config(db)


async def disable_after_restore(db):
    """A restored counter cannot know calls made after that backup was taken."""
    row = await db.scalar(select(ApplicationSetting).where(ApplicationSetting.key == PREFIX + "config").with_for_update())
    if row:
        row.value_json = {**(row.value_json or {}), "enabled": False}
        row.version += 1
    await db.execute(update(SourceRequest).values(status="restored", snapshot_id=None))

