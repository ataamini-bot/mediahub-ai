import asyncio
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.internal_auth import require_internal_api_key
from app.db.session import get_db
from app.services.media_spam import enforce as enforce_media_rate
from app.services.managed_settings import PublicOperationDisabled
from app.services.media_tool_config import read_config, public_config
from app.services.media_tool_files import folder, remove_files
from app.services.media_tools import MediaToolError, owned, present, submit

router = APIRouter(prefix="/media-tools", tags=["media-tools"], dependencies=[Depends(require_internal_api_key)])


class ToolSubmit(BaseModel):
    telegram_id: int = Field(gt=0, le=2**63-1)
    request_id: UUID
    kind: Literal["music"]
    auto_mp3: bool = False
    source_url: str | None = Field(default=None, max_length=2048)


class ToolOwner(BaseModel):
    telegram_id: int = Field(gt=0, le=2**63-1)


class SongDownload(ToolOwner):
    candidate: int = Field(ge=0, le=2)
    output_format: Literal["mp3", "m4a", "wav", "aac", "flac", "ogg", "opus"]
    automatic: bool = False
    retry_failed_job_id: int | None = Field(default=None, gt=0)


def failure(exc):
    return HTTPException(exc.status, {"code": exc.code})


@router.get("/configuration/{kind}")
async def configuration(kind: Literal["music"], db: AsyncSession = Depends(get_db)):
    return public_config(await read_config(db, kind))




@router.post("")
async def start(data: ToolSubmit, db: AsyncSession = Depends(get_db)):
    await enforce_media_rate("music", data.telegram_id)
    try:
        row, created = await submit(db, data)
    except MediaToolError as exc:
        raise failure(exc) from exc
    except PublicOperationDisabled as exc:
        raise HTTPException(503, {"code": exc.code}) from exc
    if created and row.status == "pending":
        # Queue confirmation can be lost. Re-submitting the same identity is
        # safe: the Worker can claim it once only, including duplicate tasks.
        from app.services.media_tools import publish_tool
        try:
            await asyncio.to_thread(publish_tool, row.id)
            row.enqueued_at = datetime.now(timezone.utc)
            await db.commit()
        except Exception:
            pass
    return present(row)


@router.get("/{request_id}")
async def status(request_id: UUID, telegram_id: int = Query(gt=0), db: AsyncSession = Depends(get_db)):
    try:
        return present(await owned(db, request_id, telegram_id))
    except MediaToolError as exc:
        raise failure(exc) from exc


@router.post("/{request_id}/cancel")
async def cancel(request_id: UUID, data: ToolOwner, db: AsyncSession = Depends(get_db)):
    try:
        row = await owned(db, request_id, data.telegram_id, lock=True)
    except MediaToolError as exc:
        raise failure(exc) from exc
    previous = row.status
    row.status = "cancelled"
    await db.commit()
    # An in-flight provider may already be charged. Let that Worker finish
    # and delete its files, without delivering a cancelled result.
    if previous != "processing":
        remove_files(data.telegram_id, request_id)
    return present(row)


@router.post("/{request_id}/release")
async def release(request_id: UUID, data: ToolOwner, db: AsyncSession = Depends(get_db)):
    try:
        row = await owned(db, request_id, data.telegram_id, lock=True)
    except MediaToolError as exc:
        raise failure(exc) from exc
    if row.status in {"pending", "processing"}:
        raise HTTPException(409, {"code": "tool_busy"})
    remove_files(data.telegram_id, request_id)
    row.files_removed_at = datetime.now(timezone.utc)
    row.delivery_state = "delivered"
    await db.commit()
    return {"released": True}


@router.post("/{request_id}/claim-preview")
async def claim_preview(request_id: UUID, data: ToolOwner, db: AsyncSession = Depends(get_db)):
    from app.services.media_tool_preview import MAX_PREVIEW_BYTES
    try:
        row = await owned(db, request_id, data.telegram_id, lock=True)
    except MediaToolError as exc:
        raise failure(exc) from exc
    if row.kind != "music" or row.status not in {"processing", "completed", "failed", "uncertain"} or row.delivery_state:
        return {"claimed": False}
    preview = (row.result or {}).get("preview")
    path = folder(data.telegram_id, request_id) / "preview.mp4"
    if not preview or (not preview.get("telegram_file_id") and (path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size < MAX_PREVIEW_BYTES)):
        return {"claimed": False}
    # Commit before Telegram receives bytes. An uncertain send is not repeated.
    row.delivery_state = "preview_sending"
    await db.commit()
    return {"claimed": True, "preview": preview}


class PreviewRelease(ToolOwner):
    file_id: str | None = Field(default=None, min_length=1, max_length=1024)


@router.post("/{request_id}/release-preview")
async def release_preview(request_id: UUID, data: PreviewRelease, db: AsyncSession = Depends(get_db)):
    try:
        row = await owned(db, request_id, data.telegram_id, lock=True)
    except MediaToolError as exc:
        raise failure(exc) from exc
    if row.delivery_state not in {"preview_sending", "preview_sent"}:
        return {"released": False}
    (folder(data.telegram_id, request_id) / "preview.mp4").unlink(missing_ok=True)
    row.delivery_state = "preview_sent"
    if row.status not in {"pending", "processing"}:
        remove_files(data.telegram_id, request_id)
        row.files_removed_at = datetime.now(timezone.utc)
    if getattr(data, "file_id", None):
        import asyncio
        from app.services.music_link_cache import save_preview
        await asyncio.to_thread(save_preview, row.link_cache_key, (row.result or {}).get("preview"), data.file_id)
    await db.commit()
    return {"released": True}




@router.post("/{request_id}/download")
async def download_song(request_id: UUID, data: SongDownload, db: AsyncSession = Depends(get_db)):
    from app.models.download_job import DownloadJob, DownloadJobStatus
    from app.schemas.download import DownloadResponse
    from app.services.download import DownloadService, DownloadFormatError
    from app.services.download_access import DownloadAccessError
    from app.services.download_capacity import CachedOutputExpired
    from app.services.music_download_backoff import cache_only_for_music
    try:
        row = await owned(db, request_id, data.telegram_id, lock=True)
    except MediaToolError as exc:
        raise failure(exc) from exc
    if row.kind != "music" or row.status != "completed":
        raise HTTPException(409, {"code": "music_not_ready"})
    if data.automatic and (not (row.options or {}).get("auto_mp3") or data.output_format != "mp3"
            or (row.result or {}).get("automatic_candidate") != data.candidate):
        raise HTTPException(409, {"code": "music_selection_required"})
    selection_key = f"{data.candidate}:{data.output_format}"
    selection = (row.downloads or {}).get(selection_key) or {}
    previous_selection = dict(selection)
    if selection.get("job_id"):
        job = await db.get(DownloadJob, selection["job_id"])
        if not job:
            raise HTTPException(409, {"code": "not_found"})
        if data.retry_failed_job_id != job.id:
            # A duplicate click carries the old failed ID and reuses its
            # replacement; it cannot create a second download.
            return DownloadResponse.model_validate(job)
        if (data.automatic or job.status != DownloadJobStatus.FAILED or job.delivered_at
                or selection.get("delivery_state")):
            raise HTTPException(409, {"code": "music_not_ready"})
    if selection.get("state") == "starting":
        raise HTTPException(409, {"code": "download_start_uncertain"})
    candidates = (row.result or {}).get("candidates") or []
    if data.candidate >= len(candidates):
        raise HTTPException(422, {"code": "invalid_candidate"})
    url = candidates[data.candidate]["url"]
    cache_only = await cache_only_for_music(db, url)
    await enforce_media_rate("download", data.telegram_id)
    row.download_state = "starting"
    row.downloads = {**(row.downloads or {}), selection_key: {"state": "starting"}}
    await db.commit()
    try:
        # Only a source from the server's full-song candidates can reach the
        # ordinary audio downloader. An uploaded clip can never reach here.
        job = await DownloadService(db).create_job(source_url=url, telegram_id=data.telegram_id,
                    media_type="audio", output_format=data.output_format,
                    delivery_kind="audio" if data.output_format in {"mp3", "m4a"} else "document",
                    **({"cache_only": True} if cache_only else {}))
    except (DownloadAccessError, DownloadFormatError) as exc:
        await db.rollback()
        row = await owned(db, request_id, data.telegram_id, lock=True)
        row.download_state = "rejected"
        row.downloads = {**(row.downloads or {}), selection_key: previous_selection or {"state": "rejected"}}
        await db.commit()
        if cache_only and isinstance(exc, CachedOutputExpired):
            # Keep the recognized identity and previous selection. The new
            # uncommitted job has been rolled back; no worker was dispatched.
            raise HTTPException(503, {"code": "youtube_human_check"}) from exc
        if isinstance(exc, DownloadAccessError):
            raise HTTPException(exc.status_code, exc.detail()) from exc
        raise HTTPException(422, {"code": "unsupported_format"}) from exc
    # An unknown crash between create_job and this commit is deliberately not
    # retried. It cannot create another charged/quota-consuming download.
    row = await owned(db, request_id, data.telegram_id, lock=True)
    row.download_job_id, row.download_state = job.id, "created"
    row.downloads = {**(row.downloads or {}), selection_key: {"state": "created", "job_id": job.id}}
    await db.commit()
    return DownloadResponse.model_validate(job)


@router.post("/{request_id}/claim-song-delivery")
async def claim_song_delivery(request_id: UUID, data: SongDownload, db: AsyncSession = Depends(get_db)):
    from app.models.download_job import DownloadJob, DownloadJobStatus
    try:
        row = await owned(db, request_id, data.telegram_id, lock=True)
    except MediaToolError as exc:
        raise failure(exc) from exc
    if row.kind != "music" or row.status != "completed":
        return {"claimed": False, "reason": "music_not_ready"}
    key = f"{data.candidate}:{data.output_format}"
    selection = (row.downloads or {}).get(key) or {}
    job = await db.get(DownloadJob, selection["job_id"]) if selection.get("job_id") else None
    if not job or job.user_id != row.user_id or job.status != DownloadJobStatus.COMPLETED:
        return {"claimed": False, "reason": "music_not_ready"}
    if job.delivered_at:
        return {"claimed": False, "reason": "already_delivered"}
    if selection.get("delivery_state"):
        return {"claimed": False, "reason": "delivery_started"}
    if not job.telegram_file_id and (job.files_removed_at or not job.file_path):
        return {"claimed": False, "reason": "input_expired"}
    # Persist before Telegram receives bytes. Concurrent pollers, repeat clicks
    # and bot restarts must not deliver the same source/format twice.
    row.downloads = {**(row.downloads or {}), key: {**selection, "delivery_state": "sending"}}
    await db.commit()
    return {"claimed": True}
