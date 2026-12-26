#!/usr/bin/env python3
"""Offline music capacity model + optional actual Redis metadata cache stress.

Never contacts Telegram, Shazam, social networks, or a production database.
This is not an end-to-end benchmark or a guarantee of upstream capacity.
"""
import argparse
from contextlib import nullcontext
import heapq
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit
from uuid import uuid4


def simulate(count, workers, hours, hit_percent, hit_seconds, queue=40):
    # Open-loop arrivals and a finite queue, one Shazam sample per miss,
    # no upstream failures/429; 5 s shared pacing with a 15 s wait ceiling.
    available = [0.0] * workers
    inflight, latencies = [], []
    completed = queue_rejected = pacing_rejected = calls = peak = 0
    next_provider = 0.0
    for i in range(count):
        arrival = i * (hours * 3600 / count)
        while inflight and inflight[0] <= arrival:
            heapq.heappop(inflight)
        if len(inflight) >= queue:
            queue_rejected += 1
            continue
        start = max(arrival, heapq.heappop(available))
        if (i * 73 % 100) < hit_percent:
            end = start + hit_seconds
            completed += 1
            latencies.append(end - arrival)
        else:
            first = start + 8.5
            provider = max(first, next_provider)
            if provider - first >= 15:
                end = first + 15
                pacing_rejected += 1
            else:
                next_provider = provider + 5
                calls += 1
                end = start + 20.85 + (provider - first)
                completed += 1
                latencies.append(end - arrival)
        heapq.heappush(available, end)
        heapq.heappush(inflight, end)
        peak = max(peak, len(inflight))
    latencies.sort()
    return {"workers": workers, "hours": hours, "assumed_hit_pct": hit_percent,
            "hit_service_s": hit_seconds, "arrivals": count, "completed_after_drain": completed,
            "queue_rejected": queue_rejected, "pacing_rejected": pacing_rejected, "mock_provider_calls": calls,
            "peak_active": peak, "p95_s": round(latencies[int(0.95 * (len(latencies)-1))], 2) if latencies else None,
            "drain_after_arrivals_s": round(max(0, max(available)-hours*3600), 2)}


def redis_stress(url, count, unique):
    addr = urlsplit(url)
    if addr.scheme != "redis" or addr.hostname not in {"127.0.0.1", "::1", "localhost"} or addr.port in (None, 6379) or addr.username or addr.password:
        raise ValueError("Use a disposable loopback Redis instance on a non-default port")
    # Do not consume any production settings or credentials.
    os.environ.update(APP_ENV="test", SECRET_KEY="synthetic", JWT_SECRET_KEY="synthetic",
        POSTGRES_DB="unused", POSTGRES_USER="unused", POSTGRES_PASSWORD="unused",
        DATABASE_URL="postgresql+asyncpg://unused:unused@127.0.0.1:1/unused", REDIS_URL=url,
        TELEGRAM_BOT_TOKEN="123456:synthetic-test",)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
    import redis
    from app.services import music_recognition_cache as cache
    prefix = "mediahub:bench-music:" + uuid4().hex + ":"
    cache.PREFIX = prefix
    cache.configuration = lambda: {"downloads.metadata_seconds": 120,
        "downloads.music_public_cache_seconds": 86400, "downloads.music_cache_entries": max(128, min(unique, 50000))}
    cache.public_verified = lambda _: True  # only synthetic URLs below
    hits = provider = 0
    with redis.Redis.from_url(url, decode_responses=True, socket_timeout=5) as client:
        assert client.ping()
        baseline = client.info("memory")["used_memory"]
        cache.storage = lambda: nullcontext(client)  # reuse test connection; not production timing
        start = time.monotonic()
        try:
            for i in range(count):
                identity = i % unique
                key = cache.link_key(f"https://instagram.com/reel/Synthetic{identity:08d}/", "shazamio", i+1)
                value = cache.read(key)
                if value is None:
                    provider += 1
                    value = {"title": f"Synthetic track {identity}", "artist": "Synthetic artist"}
                    cache.save(key, value)
                else:
                    hits += 1
                assert value["title"] == f"Synthetic track {identity}"
            elapsed = time.monotonic() - start
            entries = client.zcard(prefix + "index")
            assert entries <= max(128, min(unique, 50000))
            assert hits + provider == count
            if unique <= 50000:
                assert provider == min(unique, count)
            return {"synthetic_requests": count, "unique": unique, "cache_hits": hits, "mock_provider_calls": provider,
                    "entries": entries, "elapsed_s": round(elapsed, 2),
                    "redis_memory_delta_bytes": client.info("memory")["used_memory"]-baseline,
                    "external_requests": 0, "production_db_requests": 0}
        finally:
            keys = list(client.scan_iter(prefix + "*"))
            for i in range(0, len(keys), 500):
                client.delete(*keys[i:i+500])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--redis-url", help="Disposable local Redis URL, not port 6379")
    parser.add_argument("--count", type=int, default=50000)
    parser.add_argument("--unique", type=int, default=10000)
    args = parser.parse_args()
    if not (1 <= args.unique <= args.count <= 100000):
        parser.error("Require 1 <= unique <= count <= 100000")
    if args.redis_url:
        print(json.dumps({"redis_stress": redis_stress(args.redis_url, args.count, args.unique)}, ensure_ascii=False))
    for hours in (24, 8):
        for workers in (1, 16, 24):
            for hit, service in ((0, 0), (80, 19.75), (80, 0.1)):
                print(json.dumps({"simulation": simulate(args.count, workers, hours, hit, service)}))


if __name__ == "__main__":
    main()
