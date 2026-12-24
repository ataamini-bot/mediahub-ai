"""Internal calls only. Credentials are set in the local backend console."""
import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.internal_auth import require_internal_api_key
from app.db.session import get_db
from app.services import tunelio_config as config, youtube_backup
from app.services.admin_access import AdminAccessDenied, AdminAccessService
from app.services.download_access import DownloadAccessError, DownloadAccessService

router = APIRouter(dependencies=[Depends(require_internal_api_key)])


class Edit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    actor_telegram_id: int = Field(gt=0, le=2**63 - 1)
    expected_version: int = Field(ge=0)
    field: str = Field(pattern=r"^(daily|monthly|per_user|reserve|enabled)$")
    value: int | bool


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    telegram_id: int = Field(gt=0, le=2**63 - 1)
    ticket: str = Field(pattern=r"^[a-f0-9]{32}$")


async def manager(db, actor):
    try:
        return await AdminAccessService(db).require_permission(actor, "settings.manage")
    except AdminAccessDenied:
        raise HTTPException(403, "Settings access required") from None


@router.get("/admin/youtube-backup")
async def status(actor_telegram_id: int = Query(gt=0, le=2**63 - 1), db: AsyncSession = Depends(get_db)):
    await manager(db, actor_telegram_id)
    return await config.public_config(db)


@router.put("/admin/youtube-backup")
async def change(data: Edit, db: AsyncSession = Depends(get_db)):
    context = await manager(db, data.actor_telegram_id)
    if data.field == "enabled" and data.value is True and not context.is_superadmin:
        raise HTTPException(403, "Superadmin required")
    try:
        result = await config.configure(db, context, data.expected_version, {data.field: data.value})
        await db.commit()
        return result
    except (ValueError, RuntimeError):
        await db.rollback()
        raise HTTPException(409, "Check the settings and reopen the panel") from None


@router.post("/downloads/youtube-backup/choices")
async def choices(data: Selection, db: AsyncSession = Depends(get_db)):
    try:
        entitlement = await DownloadAccessService(db).authorize_job(
            telegram_id=data.telegram_id, quality=None, estimated_size_bytes=None, media_type="video")
    except DownloadAccessError as exc:
        raise HTTPException(exc.status_code, exc.detail()) from None
    finally:
        await db.rollback()  # Release the user lock before any network call.
    try:
        return await asyncio.to_thread(youtube_backup.choices, data.ticket, entitlement)
    except config.Unavailable:
        raise HTTPException(503, {"code": "youtube_backup_unavailable"}) from None
