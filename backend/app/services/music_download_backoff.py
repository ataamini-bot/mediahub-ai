"""Music-only backoff after an observed YouTube verification challenge.

No probing, provider retries, or changes to the ordinary downloader. A recent
persisted failure is sufficient to restrict new music jobs to existing cache.
"""
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

COOLDOWN_SECONDS = 900
YOUTUBE_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com",
                 "music.youtube.com", "youtu.be", "www.youtu.be")


def is_youtube_source(url):
    try:
        value = urlsplit(url)
        return (value.scheme in {"http", "https"} and value.hostname in YOUTUBE_HOSTS
                and value.username is None and value.password is None and value.port is None)
    except (TypeError, ValueError):
        return False


def recent_challenge(now=None):
    """Return parameterized SQL (shared by async admission and sync status)."""
    now = now or datetime.now(timezone.utc)
    params = {"cutoff": now - timedelta(seconds=COOLDOWN_SECONDS),
              "request_cutoff": now - timedelta(hours=24)}
    prefixes = [f"{scheme}://{host}/%" for scheme in ("https", "http") for host in YOUTUBE_HOSTS]
    params.update({f"host_{i}": prefix for i, prefix in enumerate(prefixes)})
    hosts = " OR ".join(f"lower(d.source_url) LIKE :host_{i}" for i in range(len(prefixes)))
    query = f"""
        SELECT 1
        FROM media_tool_requests m
        JOIN download_jobs d ON m.download_job_id = d.id
        WHERE m.kind = 'music'
          AND m.created_at >= :request_cutoff
          AND d.updated_at >= :cutoff
          AND CAST(d.status AS TEXT) = 'FAILED'
          AND ({hosts})
          AND (lower(coalesce(d.error_message, '')) LIKE '%youtube_human_check%'
               OR lower(coalesce(d.error_message, '')) LIKE '%sign in to confirm you%not a bot%')
        LIMIT 1
    """
    return query, params


async def cache_only_for_music(db, url):
    if not is_youtube_source(url):
        return False
    from sqlalchemy import text
    query, params = recent_challenge()
    return (await db.execute(text(query), params)).scalar() is not None


def youtube_music_backoff_active(db):
    from sqlalchemy import text
    query, params = recent_challenge()
    return db.execute(text(query), params).scalar() is not None
