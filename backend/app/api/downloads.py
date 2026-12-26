import asyncio

import mimetypes
from pathlib import Path

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
)
from fastapi.responses import (
    FileResponse,
)
from sqlalchemy.ext.asyncio import (
    AsyncSession,
)
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from app.models.cover_request import CoverRequest
from app.models.user import User

from app.core.internal_auth import require_internal_api_key
from app.db.session import (
    get_db,
)
from app.schemas.download import (
    DownloadCreate,
    DownloadEntitlementResponse,
    DownloadResponse,
    MediaInfoResponse,
)
from app.services.download import (
    DownloadFormatError,
    DownloadService,
)
from app.services.download_access import (
    DownloadAccessError,
    DownloadAccessService,
)
from app.services.instagram_access import InstagramRateLimited
from app.services.source_capacity import SourceBusy, media_info as bounded_media_info
from app.models.download_job import (
    DownloadJob,
    DownloadJobStatus,
)
from app.services.media_spam import enforce as enforce_media_rate
from app.services.managed_settings import (
    PublicOperationDisabled,
    ensure_public_operation,
)


router = APIRouter(
    prefix="/downloads",
    tags=[
        "downloads",
    ],
    dependencies=[Depends(require_internal_api_key)],
)


class TelegramReceipt(BaseModel):
    file_id: str = Field(min_length=1, max_length=1024)
    file_kind: str = Field(pattern=r"^(document|audio)$")
    filename: str = Field(min_length=1, max_length=255)


@router.post("/{job_id}/claim-delivery")
async def claim_delivery(job_id: int, db: AsyncSession = Depends(get_db)):
    from app.services.download_capacity import claim_delivery as claim
    return await claim(db, job_id)


@router.post("/{job_id}/invalidate-cached-file")
async def invalidate_cached_file(job_id: int, db: AsyncSession = Depends(get_db)):
    from app.services.download_capacity import invalidate_cached_delivery
    await invalidate_cached_delivery(db, job_id)
    return {"ok": True}


class CoverOwner(BaseModel):
    telegram_id: int = Field(gt=0, le=2**63 - 1)


class CoverStart(CoverOwner):
    callback_id: str = Field(min_length=1, max_length=128)
    source_url: str = Field(min_length=8, max_length=2048, pattern=r"(?i)^https?://[^/\s]+")


@router.post("/cover-events")
async def start_cover(data: CoverStart, db: AsyncSession = Depends(get_db)):
    user_id = await db.scalar(select(User.id).where(User.telegram_id == data.telegram_id))
    if user_id is None:
        raise HTTPException(404, "Customer not found")
    request_id = await db.scalar(insert(CoverRequest).values(user_id=user_id, callback_id=data.callback_id,
        source_url=data.source_url).on_conflict_do_nothing(index_elements=["user_id", "callback_id"]).returning(CoverRequest.id))
    await db.commit()
    # On replay the original attempt owns delivery; never send the user's file twice.
    return {"id": request_id}


@router.post("/cover-events/{request_id}/delivered")
async def confirm_cover(request_id: int, data: CoverOwner, db: AsyncSession = Depends(get_db)):
    owner = select(User.id).where(User.telegram_id == data.telegram_id).scalar_subquery()
    found = await db.scalar(update(CoverRequest).where(CoverRequest.id == request_id, CoverRequest.user_id == owner)
        .values(delivered_at=func.coalesce(CoverRequest.delivered_at, func.now())).returning(CoverRequest.id))
    if found is None:
        raise HTTPException(404, "Cover request not found")
    await db.commit()
    return {"id": found}


# ============================================================
# Create download
# ============================================================

@router.post(
    "",
    response_model=DownloadResponse,
)
async def create_download(
    data: DownloadCreate,
    db: AsyncSession = Depends(
        get_db
    ),
):
    await enforce_media_rate("download", data.telegram_id)
    service = DownloadService(
        db
    )

    try:
        job = await service.create_job(
            source_url=data.source_url,
            telegram_id=data.telegram_id,
            format_id=data.format_id,
            quality=data.quality,
            media_type=data.media_type,
            output_format=data.output_format,
            playlist_index=data.playlist_index,
            estimated_size_bytes=data.estimated_size_bytes,
            **({"cache_only": True} if data.cache_only else {}),
        )
    except InstagramRateLimited as exc:
        raise HTTPException(status_code=503, detail=exc.detail(),
                            headers={"Retry-After": str(exc.retry_after)}) from exc
    except DownloadAccessError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.detail(),
        ) from exc
    except DownloadFormatError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return job


# ============================================================
# Confirm successful Telegram delivery
# ============================================================

@router.post(
    "/{job_id}/delivered",
    response_model=DownloadResponse,
)
async def mark_download_delivered(
    job_id: int,
    receipt: TelegramReceipt | None = None,
    db: AsyncSession = Depends(get_db),
):
    from app.services.download_capacity import confirm_delivery
    try:
        return await confirm_delivery(db, job_id, receipt)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


# ============================================================
# Media info
# ============================================================

@router.post("/{job_id}/release-files")
async def release_download_files(job_id: int, db: AsyncSession = Depends(get_db)):
    from app.services.media_files import release_files, TERMINAL
    job = await db.scalar(select(DownloadJob).where(DownloadJob.id == job_id).with_for_update())
    if job is None:
        return {"released": True}
    if job.status not in TERMINAL:
        raise HTTPException(409, "The download is still running")
    await db.run_sync(lambda session: release_files(session, job))
    await db.commit()
    return {"released": True}


@router.get(
    "/info",
    response_model=MediaInfoResponse,
)
async def get_media_info(
    url: str = Query(
        ...,
        min_length=5,
        max_length=2048,
    ),
    playlist_index: int | None = Query(
        default=None,
        ge=1,
    ),
    telegram_id: int | None = Query(default=None, gt=0),
    db: AsyncSession = Depends(get_db),
):
    await enforce_media_rate("metadata", telegram_id)
    try:

        await ensure_public_operation(db, "downloads")

        media_info = await asyncio.to_thread(
            bounded_media_info,
            source_url=url,
            playlist_index=playlist_index,
            telegram_id=telegram_id if isinstance(telegram_id, int) else None,
        )

        return media_info

    except InstagramRateLimited as exc:
        detail = exc.detail()
        if isinstance(telegram_id, int) and telegram_id > 0 and playlist_index is None:
            from app.services.download_capacity import cached_reel_choices
            choices = await cached_reel_choices(db, url)
            if choices:
                detail["cached_reels"] = choices
        raise HTTPException(status_code=503, detail=detail,
                            headers={"Retry-After": str(exc.retry_after)}) from exc

    except SourceBusy as exc:
        raise HTTPException(503, exc.detail(), headers={"Retry-After": "10"}) from exc

    except PublicOperationDisabled as exc:

        raise HTTPException(
            status_code=503,
            detail=exc.detail(),
        ) from exc

    except Exception as exc:

        if playlist_index is None and isinstance(telegram_id, int) and telegram_id > 0:
            from app.services.youtube_backup import eligible, offer
            if eligible(url, exc):
                ticket = await asyncio.to_thread(offer, url, exc, telegram_id=telegram_id)
                if ticket:
                    raise HTTPException(503, {"code": "youtube_backup_offered", "ticket": ticket}) from None

        raise HTTPException(
            status_code=400,
            detail=(
                "Failed to extract media information: "
                f"{str(exc)[:1000]}"
            ),
        )

# ============================================================
# Get download
# ============================================================

@router.get(
    "/entitlement/{telegram_id}",
    response_model=DownloadEntitlementResponse,
)
async def get_download_entitlement(
    telegram_id: int,
    db: AsyncSession = Depends(get_db),
) -> dict:
    try:
        entitlement = await DownloadAccessService(db).get_entitlement(telegram_id)
        return {
            "plan_id": entitlement.plan_id,
            "plan_name": entitlement.plan_name,
            "forced_join_required": entitlement.forced_join_required,
            "is_admin_bypass": entitlement.is_admin_bypass,
        }
    except DownloadAccessError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from exc

@router.get(
    "/{job_id}",
    response_model=DownloadResponse,
)
async def get_download(
    job_id: int,
    db: AsyncSession = Depends(
        get_db
    ),
    telegram_id: int | None = Query(default=None, gt=0),
):
    service = DownloadService(
        db
    )

    job = await service.repository.get_by_id(
        job_id
    )

    if job is not None and telegram_id is not None:
        owner_id = await db.scalar(select(User.id).where(User.telegram_id == telegram_id))
        if owner_id is None or job.user_id != owner_id:
            job = None

    if job is None:

        raise HTTPException(
            status_code=404,
            detail=(
                "Download job not found"
            ),
        )

    return await service.get_job(job_id)


# ============================================================
# Pause download
# ============================================================

@router.post(
    "/{job_id}/pause",
    response_model=DownloadResponse,
)
async def pause_download(
    job_id: int,
    db: AsyncSession = Depends(
        get_db
    ),
):
    service = DownloadService(
        db
    )

    try:

        return (
            await service.pause_job(
                job_id
            )
        )

    except LookupError as exc:

        raise HTTPException(
            status_code=404,
            detail=str(
                exc
            ),
        )

    except ValueError as exc:

        raise HTTPException(
            status_code=409,
            detail=str(
                exc
            ),
        )


# ============================================================
# Resume download
# ============================================================

@router.post(
    "/{job_id}/resume",
    response_model=DownloadResponse,
)
async def resume_download(
    job_id: int,
    db: AsyncSession = Depends(
        get_db
    ),
):
    service = DownloadService(
        db
    )

    try:

        return (
            await service.resume_job(
                job_id
            )
        )

    except LookupError as exc:

        raise HTTPException(
            status_code=404,
            detail=str(
                exc
            ),
        )

    except ValueError as exc:

        raise HTTPException(
            status_code=409,
            detail=str(
                exc
            ),
        )

    except DownloadAccessError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.detail(),
        ) from exc


# ============================================================
# Cancel download
# ============================================================

@router.post(
    "/{job_id}/cancel",
    response_model=DownloadResponse,
)
async def cancel_download(
    job_id: int,
    db: AsyncSession = Depends(
        get_db
    ),
):
    service = DownloadService(
        db
    )

    try:

        return (
            await service.cancel_job(
                job_id
            )
        )

    except LookupError as exc:

        raise HTTPException(
            status_code=404,
            detail=str(
                exc
            ),
        )

    except ValueError as exc:

        raise HTTPException(
            status_code=409,
            detail=str(
                exc
            ),
        )


# ============================================================
# Download file
# ============================================================

@router.get(
    "/{job_id}/file",
)
async def download_file(
    job_id: int,
    db: AsyncSession = Depends(
        get_db
    ),
):
    service = DownloadService(
        db
    )

    job = await service.get_job(
        job_id
    )

    if job is None:

        raise HTTPException(
            status_code=404,
            detail=(
                "Download job not found"
            ),
        )

    if (
        job.status
        != DownloadJobStatus.COMPLETED
    ):

        raise HTTPException(
            status_code=409,
            detail=(
                "Download is not completed yet"
            ),
        )

    if not job.file_path:

        raise HTTPException(
            status_code=404,
            detail=(
                "Downloaded file not found"
            ),
        )

    file_path = Path(
        job.file_path
    )

    suffix = (
        file_path.suffix
        .lower()
    )

    guessed_media_type = (
        mimetypes.guess_type(
            file_path.name
        )[0]
        or "application/octet-stream"
    )

    return FileResponse(
        path=job.file_path,
        filename=(
            f"download-{job.id}"
            f"{suffix}"
        ),
        media_type=(
            guessed_media_type
        ),
    )
