"""Read-only operational status: python -m app.services.music_capacity_status."""
import json
from sqlalchemy import func, select
from app.db.worker_session import WorkerSessionLocal
from app.models.media_tool import MediaToolRequest
from app.services.music_recognition_cache import stats
from app.services.music_delivery_metrics import collect as music_delivery_metrics
from app.services.music_download_backoff import youtube_music_backoff_active, COOLDOWN_SECONDS
from app.services.media_tool_config import read_worker_config
from app.services.media_tools import music_queue_capacity
from app.services.source_capacity import configuration, storage
from app.services.recognition_access import _keys, outage_key
from app.workers.launcher import available_memory_mib, guarded_music_processes


def status():
    config = configuration()
    memory = available_memory_mib()
    with WorkerSessionLocal() as db:
        tool = read_worker_config(db, "music")
        youtube_backoff = youtube_music_backoff_active(db)
        states = dict(db.execute(select(MediaToolRequest.status, func.count()).where(
            MediaToolRequest.kind == "music", MediaToolRequest.status.in_(("pending", "processing")))
            .group_by(MediaToolRequest.status)).all())
    with storage() as client:
        cooldown = max(0, client.ttl(_keys("shazamio")[1]))
        outages = {provider: max(0, client.ttl(outage_key(provider))) for provider in ("shazamio", "audd")}
    return {"queue": states, "cache_utc_today": stats(), "available_memory_mib": memory,
            "requested_music_workers": config["downloads.music_worker_processes"],
            "guarded_workers_if_started_now": guarded_music_processes(config["downloads.music_worker_processes"], memory, config["downloads.worker_processes"]),
            "recognition_interval_ms": config["downloads.recognition_interval_ms"], "shazam_cooldown_seconds": cooldown, "provider_outage_seconds": outages,
            "configured_music_queue_limit": config["downloads.music_queue_limit"],
            "effective_music_queue_limit": music_queue_capacity(config["downloads.queue_limit"], config["downloads.music_queue_limit"]),
            "configured_daily_limit": tool["global_daily"], "provider": tool["provider"],
            "music_delivery": music_delivery_metrics(), "youtube_music_cache_only": youtube_backoff, "youtube_music_backoff_window_seconds": COOLDOWN_SECONDS}


if __name__ == "__main__":
    print(json.dumps(status(), ensure_ascii=False))
