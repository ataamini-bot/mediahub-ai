"""Opt-in Bright Data Reels fallback. Reserve before POST; never retry a POST."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import time
from urllib.parse import urlsplit

import httpx
from sqlalchemy import func, select, text

from app.core.config import settings
from app.db.worker_session import WorkerSessionLocal
from app.models.source_request import SourceRequest
from app.services.instagram_access import InstagramRateLimited
from app.services.instagram_backup_config import worker_config
from app.services import instagram_credits as credits

API = "https://api.brightdata.com/datasets/v3"
DATASET = "gd_lyclm20il4r5helnj"
LOCK = 817504215
SNAPSHOT = re.compile(r"sd_[A-Za-z0-9_-]{1,90}\Z")
MEDIA_COOLDOWN = "mediahub:instagram:backup-media-cooldown"


class BackupError(InstagramRateLimited):
    def __init__(self, reason="unavailable"):
        self.code = "instagram_backup_" + reason
        super().__init__(30)


def canonical(url):
    try:
        parts = urlsplit(url)
        match = re.fullmatch(r"/reels?/([A-Za-z0-9_-]{5,80})/?", parts.path)
        if (parts.scheme not in {"http", "https"} or parts.hostname not in
                {"instagram.com", "www.instagram.com", "m.instagram.com"} or
                parts.port not in {None, 80, 443} or parts.username or parts.password or not match):
            return None
        return "https://www.instagram.com/reel/" + match[1] + "/"
    except (ValueError, TypeError):
        return None


def configured(url):
    if not canonical(url):
        return False
    try:
        with WorkerSessionLocal() as db:
            config = worker_config(db)
        return bool(config["enabled"] and config["accounts"])
    except Exception:
        return False  # Missing schema, key or database never enables spending.


def media_access(seconds=None):
    from app.services.source_capacity import storage
    try:
        with storage() as cache:
            if seconds:
                from app.services.instagram_access import _EXTEND_COOLDOWN
                cache.eval(_EXTEND_COOLDOWN, 1, MEDIA_COOLDOWN, seconds)
            if cache.ttl(MEDIA_COOLDOWN) > 0:
                raise BackupError()
    except BackupError:
        raise
    except Exception:
        raise BackupError() from None


def _source_key(url, token=None):
    # Recognize the old single-account hash while its snapshot may be active.
    scope = token if token is not None else "brightdata-pool-v1"
    return hashlib.sha256((settings.telegram_bot_token + "|" + scope + "|" + url).encode()).hexdigest()


def _inspect(db, url, config, now):
    if not config["enabled"] or not config["accounts"]:
        raise BackupError()
    tokens = config["accounts"].values()
    legacy = {_source_key(url, t): t for t in tokens}
    previous = db.scalar(select(SourceRequest).where(
        SourceRequest.provider == "brightdata",
        SourceRequest.source_key.in_([_source_key(url), *legacy]),
        SourceRequest.created_at >= now - timedelta(hours=1)
    ).order_by(SourceRequest.id.desc()).limit(1))
    if previous is not None:
        if previous.status not in {"starting", "pending", "ready"}:
            raise BackupError()
        if (previous.status != "ready" or not previous.first_result_at
                or (now - previous.first_result_at).total_seconds() < snapshot_ttl()):
            token = legacy.get(previous.source_key) if not previous.account_ref else next(
                (k for k in tokens if credits.account_ref(k) == previous.account_ref), None)
            if not token:
                raise BackupError()  # Key revoked. Never re-trigger or poll with another account.
            return previous.id, previous.snapshot_id, token, False
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for start, limit in ((day, config["daily_limit"]), (day.replace(day=1), config["monthly_limit"])):
        used = db.scalar(select(func.count()).select_from(SourceRequest).where(
            SourceRequest.provider == "brightdata", SourceRequest.created_at >= start))
        if used >= limit:
            raise BackupError("limit")
    return None


def _commit_choice(url, before, token, balance):
    # Serialize only database work. The vendor may be slow or unreachable.
    with WorkerSessionLocal() as db, db.begin():
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LOCK})
        current = worker_config(db)
        if current != before:
            raise BackupError()
        now = db.scalar(select(func.clock_timestamp()))
        existing = _inspect(db, url, current, now)
        if existing:
            return existing, None
        ref = credits.account_ref(token)
        month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        # Conservatively count all attempts, including uncertain requests. The
        # next month starts with a fresh provider read and a new local ceiling.
        cap = dict(db.execute(credits.ceilings(month)).all()).get(ref)
        left = balance.available(cap)
        if left is None or left <= credits.RESERVE:
            return None, left
        row = SourceRequest(provider="brightdata", source_key=_source_key(url), status="starting",
                            created_at=now, account_ref=ref, credits_after=left - 1)
        db.add(row)
        db.flush()
        return (row.id, None, token, True), left - 1


def reserve(url):
    """Select a funded account before (and never after) a new trigger."""
    with WorkerSessionLocal() as db:
        config = worker_config(db)
        existing = _inspect(db, url, config, db.scalar(select(func.clock_timestamp())))
        if existing:
            return existing
    missing = False
    for slot, token in config["accounts"].items():
        balance = credits.preflight(token)
        if balance.left is None:
            missing = True
            credits.warn(slot, balance.status)
            continue
        if balance.left <= credits.RESERVE:
            credits.warn(slot, "stop")
            continue
        result, remaining = _commit_choice(url, config, token, balance)
        if remaining is not None and remaining <= credits.LOW:
            credits.warn(slot, "stop" if remaining <= credits.RESERVE else "low")
        if result is not None:
            return result
    raise BackupError("unavailable" if missing else "limit")


def snapshot_ttl():
    from app.services.instagram_metadata import _ttl
    # Disabling Redis metadata retention must not disable download or bill again
    # immediately. Only the vendor snapshot ID is retained in this case.
    return _ttl() or 120


def record(request_id, **values):
    with WorkerSessionLocal() as db, db.begin():
        row = db.get(SourceRequest, request_id, with_for_update=True)
        if row is None or row.status == "restored":
            raise BackupError()
        if "first_result_at" in values and row.first_result_at is not None:
            values.pop("first_result_at")
        for key, value in values.items():
            setattr(row, key, value)
        return row.first_result_at


def client():
    return httpx.Client(timeout=httpx.Timeout(8, connect=4), follow_redirects=False, trust_env=False)


def request_json(http, method, path, token, **kwargs):
    # A separate client/request for the CDN never receives this header.
    deadline = time.monotonic() + 10
    with http.stream(method, API + path, headers={"Authorization": "Bearer " + token}, **kwargs) as response:
        if response.status_code not in (200, 201, 202):
            raise BackupError()
        data = bytearray()
        for chunk in response.iter_bytes(16384):
            data.extend(chunk)
            if len(data) > 1024 * 1024 or time.monotonic() >= deadline:
                raise BackupError()
        return json.loads(data)


def metadata(url):
    """One direct-Reel lookup. Pending responses reuse the persisted snapshot."""
    url = canonical(url)
    if url is None:
        raise BackupError()
    media_access()
    request_id, snapshot, token, fresh = reserve(url)
    try:
        with client() as http:
            if fresh:
                response = request_json(http, "POST", "/trigger", token,
                    params={"dataset_id": DATASET, "format": "json"}, json=[{"url": url}])
                snapshot = response.get("snapshot_id") if isinstance(response, dict) else None
                if not isinstance(snapshot, str) or not SNAPSHOT.fullmatch(snapshot):
                    raise BackupError()
                record(request_id, snapshot_id=snapshot, status="pending")
            if not snapshot:
                raise BackupError("pending")  # The first POST is still running or its outcome is unknown.
            if not SNAPSHOT.fullmatch(snapshot):
                raise BackupError()
            deadline = time.monotonic() + 20
            while True:
                progress = request_json(http, "GET", "/progress/" + snapshot, token)
                status = progress.get("status") if isinstance(progress, dict) else None
                if status == "ready":
                    break
                if status not in {"running", "pending", "starting", "collecting"}:
                    record(request_id, status="failed")
                    raise BackupError()
                if time.monotonic() >= deadline:
                    raise BackupError("pending")
                time.sleep(2)
            rows = request_json(http, "GET", "/snapshot/" + snapshot, token, params={"format": "json"})
        try:
            info = convert(rows, url)
        except Exception:
            record(request_id, status="failed")
            raise BackupError() from None
        created = record(request_id, status="ready", first_result_at=datetime.now(timezone.utc))
        # A re-read of a snapshot must not extend signed-link lifetime.
        info["__mediahub_origin_time"] = created.timestamp()
        from app.services.instagram_metadata import remember
        if time.time() - created.timestamp() >= snapshot_ttl():
            raise BackupError()
        remember(url, info)
        return info
    except BackupError:
        raise
    except Exception:
        # Never log upstream bodies, signed URLs, Authorization, or raw HTTP exceptions.
        raise BackupError() from None


def convert(rows, url):
    from app.services.instagram_metadata import _cdn, _entry
    from app.services.instagram_mp4 import dimensions
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise BackupError()
    row = rows[0]
    if canonical(row.get("url")) != url or row.get("error") or row.get("is_private"):
        raise BackupError()
    shortcode = url.rstrip("/").rsplit("/", 1)[-1]
    if row.get("shortcode") not in (None, shortcode):
        raise BackupError()
    media_url = _cdn(row.get("video_url"))
    # Determine the actual quality from bounded MP4 headers, not advertised labels.
    width, height, duration = dimensions(media_url)
    info = {"id": shortcode, "title": str(row.get("description") or "Instagram Reel")[:300],
        "description": str(row.get("description") or "")[:20000], "duration": duration,
        "availability": "public", "__mediahub_provider": "brightdata",
        "formats": [{"format_id": "backup-original", "url": media_url, "ext": "mp4",
            "protocol": "https", "vcodec": "unknown", "acodec": "unknown", "width": width, "height": height}]}
    if row.get("thumbnail"):
        try:
            info["thumbnail"] = _cdn(row["thumbnail"])
        except ValueError:
            pass
    return _entry(info)
