"""Distributed, short-lived per-user admission limits, independent of plan quotas."""
import asyncio
from datetime import datetime, timezone
import hashlib
import hmac
import logging
import time
from uuid import uuid4

import redis
from fastapi import HTTPException

from app.core.config import settings
from app.services.source_capacity import configuration, storage

PREFIX = "mediahub:media-spam:v1:"
SCOPES = ("metadata", "download", "music")
logger = logging.getLogger(__name__)
_last_warning = None

# Redis clock and one atomic operation across every API process. Denials do
# not prolong the user's window; only successful admissions occupy slots.
SCRIPT = """
local clock = redis.call('TIME')
local now = tonumber(clock[1])*1000 + math.floor(tonumber(clock[2])/1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now-60000)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then
    local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
    redis.call('HINCRBY', KEYS[2], ARGV[3], 1)
    redis.call('EXPIRE', KEYS[2], 259200)
    return math.max(1, math.ceil((tonumber(oldest[2])+60000-now)/1000))
end
redis.call('ZADD', KEYS[1], now, ARGV[2])
redis.call('PEXPIRE', KEYS[1], 61000)
return 0
"""


def _key(scope, telegram_id):
    digest = hmac.new(settings.telegram_bot_token.encode(), str(telegram_id).encode(), hashlib.sha256).hexdigest()
    return PREFIX + scope + ":" + digest


def _stats_key():
    return PREFIX + "blocked:" + datetime.now(timezone.utc).date().isoformat()


def retry_after(scope, telegram_id):
    global _last_warning
    if scope not in SCOPES:
        raise ValueError("Unsupported media admission scope")
    # Legacy internal metadata calls without a Telegram identity remain valid.
    if not isinstance(telegram_id, int) or telegram_id <= 0:
        return 0
    limit = configuration()["downloads.spam_" + scope + "_per_minute"]
    if limit == 0:
        return 0
    try:
        with storage() as client:
            return int(client.eval(SCRIPT, 2, _key(scope, telegram_id), _stats_key(),
                                   limit, uuid4().hex, scope))
    except (redis.RedisError, OSError):
        # Keep normal service behavior on a coordination outage; existing
        # queue limits and upstream rate-limit checks still apply independently.
        now = time.monotonic()
        if _last_warning is None or now - _last_warning >= 60:
            _last_warning = now
            logger.warning("Media anti-spam coordination unavailable")
        return 0


async def enforce(scope, telegram_id):
    wait = await asyncio.to_thread(retry_after, scope, telegram_id)
    if wait:
        raise HTTPException(429, {"code": "media_rate_limited", "retry_after": wait},
                            headers={"Retry-After": str(wait)})


def stats():
    """Aggregate denied attempts only, with no user identifiers."""
    try:
        with storage() as client:
            values = client.hgetall(_stats_key())
        return {scope: int(values.get(scope, 0)) for scope in SCOPES}
    except (redis.RedisError, OSError, ValueError):
        return {"available": False}
