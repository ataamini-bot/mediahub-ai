import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.internal_auth import require_internal_api_key
from app.db.session import get_db
from app.services.admin_access import AdminAccessService, AdminAccessDenied
from app.services.instagram_backup_config import BackupChange, configure, public_config
from app.services.application_settings import SettingEncryptionError

router = APIRouter(prefix="/admin/instagram-backup", dependencies=[Depends(require_internal_api_key)])


def _shared_waits():
    """Only inspect the two shared timers. An unavailable store is not a zero."""
    import redis
    from app.services.source_capacity import storage
    from app.services.instagram_access import COOLDOWN_KEY
    from app.services.instagram_backup import MEDIA_COOLDOWN

    try:
        with storage() as cache:
            with cache.pipeline(transaction=False) as pipe:
                direct, media = pipe.ttl(COOLDOWN_KEY).ttl(MEDIA_COOLDOWN).execute()
        return {"direct": max(0, direct), "media": max(0, media)}
    except (redis.RedisError, OSError, ValueError):
        return None


async def _with_waits(config):
    return {**config, "shared_waits": await asyncio.to_thread(_shared_waits)}


@router.get("")
async def status(actor_telegram_id: int = Query(gt=0), db: AsyncSession = Depends(get_db)):
    try:
        await AdminAccessService(db).require_permission(actor_telegram_id, "settings.manage")
        return await _with_waits(await public_config(db))
    except AdminAccessDenied as exc:
        raise HTTPException(403, "Settings access required") from exc


@router.put("")
async def change(data: BackupChange, db: AsyncSession = Depends(get_db)):
    try:
        context = await AdminAccessService(db).require_permission(data.actor_telegram_id, "settings.manage")
        result = await configure(db, data, context)
        await db.commit()
        return await _with_waits(result)
    except AdminAccessDenied as exc:
        await db.rollback()
        raise HTTPException(403, "Settings access required") from exc
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(422, "Check the key and daily/monthly limits") from exc
    except SettingEncryptionError:
        await db.rollback()
        raise HTTPException(503, "Secure settings unavailable") from None

