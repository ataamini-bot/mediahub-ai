"""Bounded recognition metadata only; never audio, candidate URLs or Telegram IDs."""
import hashlib
import hmac
import json
import logging
import math
import os
import re
import stat
from datetime import datetime, timezone

import redis

from app.core.config import settings
from app.services.download_capacity import source_identity
from app.services.source_capacity import configuration, public_verified, storage

PREFIX = "mediahub:music-identity:v1:"
logger = logging.getLogger(__name__)
MAX_BYTES = 2048
MAX_INPUT_BYTES = 25 * 1024**2


def _key(identity, scope, provider):
    # Scope includes the requesting user for uploads and unverified links.
    raw = json.dumps([provider, scope, identity], separators=(",", ":")).encode()
    return hmac.new(settings.telegram_bot_token.encode(), raw, hashlib.sha256).hexdigest()


def link_key(url, provider, telegram_id):
    identity = source_identity(url) if url else None
    if not identity or provider != "shazamio" or not configuration()["downloads.metadata_seconds"]:
        return None
    public = bool(public_verified(url))
    if public and not configuration()["downloads.music_public_cache_seconds"]:
        return None
    return _key(identity, "public" if public else f"user:{telegram_id}", provider), public


def upload_key(path, provider, telegram_id):
    if provider != "shazamio" or not configuration()["downloads.metadata_seconds"]:
        return None
    try:
        digest = hashlib.sha256()
        size = 0
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_INPUT_BYTES:
                return None
            while chunk := stream.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_INPUT_BYTES:
                    return None
                digest.update(chunk)
            if size != info.st_size:
                return None
        return _key("upload:" + digest.hexdigest(), f"user:{telegram_id}", provider), False
    except OSError:
        return None


def _metadata(value):
    if not isinstance(value, dict):
        return None
    fields = {}
    for key in ("title", "artist", "album"):
        item = value.get(key, "")
        if not isinstance(item, str) or len(item) > 200:
            return None
        fields[key] = item
    if not fields["title"].strip() or not fields["artist"].strip():
        return None
    duration = value.get("duration")
    fields["duration"] = duration if isinstance(duration, (float, int)) and not isinstance(duration, bool) and math.isfinite(duration) and 1 <= duration <= 3600 else None
    if value.get("recognition_provider") == "shazamio" and re.fullmatch(r"[0-9]{1,20}", str(value.get("recognition_key", ""))):
        fields.update(recognition_provider="shazamio", recognition_key=str(value["recognition_key"]))
    return fields


def read(key):
    if not key:
        return None
    try:
        with storage() as client:
            raw = client.get(PREFIX + key[0])
            return _metadata(json.loads(raw)) if raw and len(raw.encode()) <= MAX_BYTES else None
    except (redis.RedisError, OSError, ValueError):
        return None


# Expire entries and cap cardinality atomically, shared by every worker. TTL
# scores make expired index entries removable without scanning the keyspace.
STORE = """
local tm = redis.call('TIME')
local now = tonumber(tm[1])
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
redis.call('ZADD', KEYS[2], now+tonumber(ARGV[2]), KEYS[1])
local extra = redis.call('ZCARD', KEYS[2])-tonumber(ARGV[3])
while extra > 0 do
  local victims = redis.call('ZRANGE', KEYS[2], 0, math.min(extra,500)-1)
  for _, old in ipairs(victims) do
    redis.call('DEL', old); redis.call('ZREM', KEYS[2], old)
  end
  extra = extra-#victims
end
redis.call('EXPIRE', KEYS[2], 86460)
return 1
"""


def save(key, value):
    if not key:
        return
    metadata = _metadata(value)
    if not metadata:
        return
    raw = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
    if len(raw.encode()) > MAX_BYTES:
        return
    config = configuration()
    ttl = config["downloads.music_public_cache_seconds"] if key[1] else min(120, config["downloads.metadata_seconds"])
    if not ttl:
        return
    try:
        with storage() as client:
            client.eval(STORE, 2, PREFIX + key[0], PREFIX + "index", raw, ttl,
                        config["downloads.music_cache_entries"])
    except (redis.RedisError, OSError):
        logger.warning("Music recognition metadata cache unavailable")


def record(event):
    """Best-effort anonymous daily operational counters, not billing metrics."""
    if event not in {"link_hit", "identity_hit", "recognition_attempt"}:
        return
    name = PREFIX + "stats:" + datetime.now(timezone.utc).strftime("%Y%m%d")
    try:
        with storage() as client:
            with client.pipeline(transaction=True) as pipe:
                pipe.hincrby(name, event, 1)
                pipe.expire(name, 3 * 86400)
                pipe.execute()
    except (redis.RedisError, OSError):
        pass


def stats():
    name = PREFIX + "stats:" + datetime.now(timezone.utc).strftime("%Y%m%d")
    try:
        with storage() as client:
            now = int(client.time()[0])
            return {"entries": client.zcount(PREFIX + "index", f"({now}", "+inf"),
                    **{k: int(v) for k, v in client.hgetall(name).items()}}
    except (redis.RedisError, OSError, ValueError):
        return {"available": False}
