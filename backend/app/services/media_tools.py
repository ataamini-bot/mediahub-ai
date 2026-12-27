"""Admission, ownership and retention for bounded external tool attempts."""
import asyncio
from datetime import datetime, timedelta, timezone
import re
from uuid import UUID

from sqlalchemy import func, or_, select, text, update

from app.models.media_tool import MediaToolRequest
from app.models.user import User, UserStatus
from app.services.managed_settings import ensure_public_operation, get_managed_setting
from app.services.media_tool_config import read_config, provider_configured
from app.services.media_tool_files import folder, input_file, remove_files, root
from app.services.instagram_access import InstagramRateLimited, check_download_access as check_instagram_access


class MediaToolError(RuntimeError):
    def __init__(self, code, status=409):
        super().__init__(code)
        self.code, self.status = code, status


async def owned(db, request_id, telegram_id, *, lock=False):
    query = select(MediaToolRequest).join(User, User.id == MediaToolRequest.user_id).where(
        MediaToolRequest.id == request_id, User.telegram_id == telegram_id, User.status == UserStatus.ACTIVE)
    if lock:
        query = query.with_for_update(of=MediaToolRequest).execution_options(populate_existing=True)
    row = await db.scalar(query)
    if row is None:
        raise MediaToolError("not_found", 404)
    return row


def present(row):
    return {"id": str(row.id), "kind": row.kind, "status": row.status, "result": row.result,
            "error_code": row.error_code, "files_removed": row.files_removed_at is not None,
            "download_job_id": row.download_job_id, "download_state": row.download_state,
            "delivery_state": row.delivery_state, "auto_mp3": bool((row.options or {}).get("auto_mp3"))}


def music_queue_capacity(shared_limit, music_limit):
    return min(music_limit, max(1, shared_limit // 2))


async def submit(db, data):
    await ensure_public_operation(db, "downloads")
    # One admission lock makes the global and per-user daily limits atomic,
    # including two different tools submitted concurrently by the same user.
    await db.execute(text("SELECT pg_advisory_xact_lock(764839225)"))
    user = await db.scalar(select(User).where(User.telegram_id == data.telegram_id))
    if user is None or user.status != UserStatus.ACTIVE:
        raise MediaToolError("access_denied", 403)
    existing = await db.get(MediaToolRequest, data.request_id)
    if data.kind != "music":
        raise MediaToolError("tool_disabled", 410)
    options = {}
    if data.kind == "music" and data.auto_mp3:
        options["auto_mp3"] = True
    if data.source_url is not None:
        from app.services.media_tool_links import normalize_music_link
        if data.kind != "music":
            raise MediaToolError("invalid_music_link", 422)
        try:
            options["source_url"] = normalize_music_link(data.source_url)
        except ValueError:
            raise MediaToolError("invalid_music_link", 422) from None
    if existing:
        if existing.user_id != user.id or existing.kind != data.kind or existing.options != options:
            raise MediaToolError("request_conflict")
        return existing, False
    config = await read_config(db, data.kind)
    if not config["enabled"] or not provider_configured(config):
        raise MediaToolError("tool_disabled", 503)
    cached_result = None
    cached_identity = None
    if options.get("source_url"):
        from app.services import music_link_cache
        def existing_result():
            cache_key = music_link_cache.key(options["source_url"], config["provider"], data.telegram_id)
            from app.services import music_recognition_cache
            return (music_link_cache.read(cache_key), music_recognition_cache.read(
                music_recognition_cache.link_key(options["source_url"], config["provider"], data.telegram_id)))
        cached_result, cached_identity = await asyncio.to_thread(existing_result)
        if not cached_result:
            try:
                await asyncio.to_thread(check_instagram_access, options["source_url"])
            except InstagramRateLimited as exc:
                raise MediaToolError(exc.code, 503) from None
    if not cached_result:
        from app.services.disk_guard import require_space, DiskPressure
        try:
            await asyncio.to_thread(require_space)
        except DiskPressure as exc:
            raise MediaToolError(exc.code, 503) from None
    if not cached_result and not cached_identity:
        from app.services.recognition_access import check
        from app.services.media_tool_providers import ToolError
        try:
            await asyncio.to_thread(check, config["provider"])
        except ToolError as exc:
            raise MediaToolError(exc.code, 503) from None
    from app.services.download_access import quota_day_start_utc, quota_window_start_utc
    timezone_name = await get_managed_setting(db, "quota.timezone")
    # -1 is an explicit opt-in for ShazamIO, not a bypass of personal quotas,
    # upstream cooldown or the shared/dedicated queue admission checks below.
    # Skip the growing global daily COUNT entirely in unlimited mode.
    if not (config["provider"] == "shazamio" and config["global_daily"] == -1):
        midnight = quota_day_start_utc(timezone_name=timezone_name)
        totals = await db.execute(select(func.count()).where(
            MediaToolRequest.kind == data.kind, MediaToolRequest.created_at >= midnight))
        if totals.scalar_one() >= config["global_daily"]:
            raise MediaToolError("tool_global_limit", 429)
    limit, period = await plan_tool_limit(db, user.telegram_id, data.kind, config)
    if limit == 0:
        raise MediaToolError("tool_plan_disabled", 403)
    window = quota_window_start_utc(period, timezone_name=timezone_name)
    personal = await db.scalar(select(func.count()).where(MediaToolRequest.kind == data.kind,
        MediaToolRequest.user_id == user.id, MediaToolRequest.created_at >= window))
    if limit != -1 and personal >= limit:
        if period == "weekly":
            raise MediaToolError("tool_weekly_limit", 429)
        raise MediaToolError("tool_daily_limit", 429)
    if await db.scalar(select(MediaToolRequest.id).where(MediaToolRequest.user_id == user.id,
            MediaToolRequest.status.in_(("pending", "processing"))).limit(1)):
        raise MediaToolError("tool_busy")
    if "source_url" not in options:
        try:
            input_file(data.telegram_id, data.request_id, data.kind)
        except ValueError:
            raise MediaToolError("input_expired", 422) from None
    from app.services.download_capacity import ensure_queue_space, DownloadQueueFull
    try:
        await ensure_queue_space(db)
    except DownloadQueueFull as exc:
        raise MediaToolError(exc.code, 503) from None
    # Reserve part of the shared admission capacity for ordinary downloads.
    # ensure_queue_space holds the existing shared transaction lock here.
    shared_limit = await get_managed_setting(db, "downloads.queue_limit")
    music_limit = await get_managed_setting(db, "downloads.music_queue_limit")
    pending = await db.scalar(select(func.count(MediaToolRequest.id)).where(
        MediaToolRequest.kind == "music", MediaToolRequest.status.in_(("pending", "processing"))))
    if int(pending or 0) >= music_queue_capacity(shared_limit, music_limit):
        raise MediaToolError("download_queue_full", 503)
    row = MediaToolRequest(id=data.request_id, user_id=user.id, kind=data.kind, options=options, status="pending")
    db.add(row)
    await db.commit()
    return row, True


async def plan_tool_limit(db, telegram_id, kind, config):
    from app.models.plan import Plan
    from app.services.download_access import DownloadAccessService, DownloadAccessError
    try:
        entitlement = await DownloadAccessService(db).get_entitlement(telegram_id)
    except DownloadAccessError:
        raise MediaToolError("tool_plan_unavailable", 503) from None
    plan = await db.get(Plan, entitlement.plan_id) if entitlement.plan_id else None
    configured = (plan.tool_limits or {}).get(kind) if plan else None
    if configured is None:
        return config["per_user_daily"], "daily"
    return configured["limit"], configured.get("period", "daily")


async def reconcile_restored_tools(db):
    # Restored inputs are intentionally absent from backups. In particular a
    # previously processing paid request must never be billed again.
    result = await db.execute(update(MediaToolRequest).where(MediaToolRequest.status.in_(
        ("pending", "processing", "completed"))).values(status="cancelled", error_code="restored_backup"))
    return result.rowcount


def publish_tool(request_id):
    from app.workers.tasks.media_tools import run_tool
    run_tool.apply_async(args=[str(request_id)], task_id=f"media-tools-{request_id}", retry=False)


def dispatch_pending_tools():
    """Recover an admission committed before a broker acknowledgement was saved.

    Re-publication after a lost ACK is safe because the Worker claims once.
    Never re-publish a processing/uncertain request after a worker interruption.
    """
    from app.db.worker_session import WorkerSessionLocal
    from app.services.job_recovery import broker_inventory, record
    inventory = broker_inventory()
    if inventory is None:
        return
    with WorkerSessionLocal() as db:
        rows = db.scalars(select(MediaToolRequest).where(MediaToolRequest.status == "pending",
            or_(MediaToolRequest.enqueued_at.is_(None), MediaToolRequest.enqueued_at <
                datetime.now(timezone.utc) - timedelta(minutes=2))).order_by(MediaToolRequest.created_at).limit(20)
            .with_for_update(skip_locked=True)).all()
        for row in rows:
            if str(row.id) in inventory["music"]:
                row.enqueued_at = datetime.now(timezone.utc)
                continue
            try:
                publish_tool(row.id)
            except Exception:
                break
            row.enqueued_at = datetime.now(timezone.utc)
            record("music_republished")
        db.commit()


def sweep_tools(db, *, now=None):
    now = now or datetime.now(timezone.utc)
    if not db.scalar(text("SELECT pg_try_advisory_xact_lock(764839226)")):
        return
    from app.services.job_recovery import execution_lock
    active = {f"{telegram_id}-{request_id.hex}" for request_id, telegram_id in db.execute(
        select(MediaToolRequest.id, User.telegram_id).join(User, User.id == MediaToolRequest.user_id)
        .where(MediaToolRequest.files_removed_at.is_(None))).all()}
    rows = db.execute(select(MediaToolRequest, User.telegram_id).join(User, User.id == MediaToolRequest.user_id)
        .where(MediaToolRequest.files_removed_at.is_(None)).with_for_update(of=MediaToolRequest, skip_locked=True)).all()
    for row, telegram_id in rows:
        if row.kind != "music":
            remove_files(telegram_id, row.id)
            row.status, row.error_code, row.files_removed_at = "cancelled", "tool_disabled", now
            continue
        # A long wait must not shorten the provider's actual processing window.
        stale = now - ((row.started_at or row.created_at) if row.status == "processing" else row.created_at) > timedelta(minutes=15)
        if row.status in {"pending", "processing"} and stale:
            with execution_lock("music", str(row.id), recovery=True) as acquired:
                if not acquired:
                    continue
                row.status = "uncertain" if row.started_at else "failed"
                row.error_code = "provider_uncertain" if row.started_at else "queue_expired"
                row.completed_at = now
                db.flush()
        if row.status in {"pending", "processing"}:
            active.add(folder(telegram_id, row.id).name)
            continue
        if (row.status in {"completed", "failed", "uncertain"} and (row.result or {}).get("preview")
                and row.delivery_state != "preview_sent" and now - row.created_at < timedelta(minutes=10)):
            active.add(folder(telegram_id, row.id).name)
            continue
        if (row.status == "completed" and not (row.result or {}).get("preview")
                and now - (row.completed_at or row.created_at) < timedelta(minutes=30)):
            active.add(folder(telegram_id, row.id).name)
            continue
        with execution_lock("music", str(row.id), recovery=True) as acquired:
            if not acquired:
                continue
            try:
                remove_files(telegram_id, row.id)
                row.files_removed_at = now
            except OSError:
                continue
    # Unconfirmed uploads are never queued; remove them after one hour.
    base = root()
    if base.is_dir() and not base.is_symlink():
        for path in base.iterdir():
            match = re.fullmatch(r"([1-9][0-9]*)-([a-f0-9]{32})", path.name)
            if match and not path.is_symlink() and path.name not in active:
                try:
                    if path.stat().st_mtime < (now - timedelta(hours=1)).timestamp():
                        remove_files(int(match[1]), UUID(match[2]))
                except (FileNotFoundError, OSError):
                    pass
