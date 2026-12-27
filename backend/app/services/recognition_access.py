"""Coordinate recognition calls and isolate temporary upstream failures."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import logging
import math
import time

import redis

from app.services.source_capacity import configuration, storage

PREFIX = "mediahub:recognition:v1:"
logger = logging.getLogger(__name__)


def _keys(provider):
    if provider not in {"shazamio", "audd"}:
        raise ValueError("Unsupported recognition provider")
    return PREFIX + provider + ":next", PREFIX + provider + ":cooldown"


def outage_key(provider):
    _keys(provider)  # validate provider
    return PREFIX + provider + ":outage"


def _busy(provider, reason, seconds=0):
    from app.services.media_tool_providers import ToolError
    codes = {"cooldown": "provider_rate_limited", "pacing_timeout": "provider_queue_busy",
             "coordination_unavailable": "provider_coordination_unavailable",
             "outage": "provider_temporarily_unavailable"}
    logger.warning("Recognition access blocked: provider=%s, reason=%s, wait_seconds=%s",
                   provider, reason, max(0, int(seconds)))
    return ToolError(codes[reason])


def check(provider):
    _, cooldown = _keys(provider)
    try:
        with storage() as client:
            remaining = client.ttl(cooldown)
            if remaining >= 0:
                raise _busy(provider, "cooldown", max(1, remaining))
            remaining = client.ttl(outage_key(provider))
            if remaining >= 0:
                raise _busy(provider, "outage", max(1, remaining))
    except (redis.RedisError, OSError):
        raise _busy(provider, "coordination_unavailable") from None


def before_request(provider):
    keys = _keys(provider)
    interval = configuration()["downloads.recognition_interval_ms"]
    deadline = time.monotonic() + 15
    try:
        with storage() as client:
            while time.monotonic() < deadline:
                wait = int(client.eval("""
local ttl = redis.call('TTL', KEYS[2])
if ttl >= 0 then return -math.max(1,ttl) end
local outage = redis.call('TTL', KEYS[3])
if outage >= 0 then return -2147483648-math.max(1,outage) end
local clock = redis.call('TIME')
local now = tonumber(clock[1])*1000 + math.floor(tonumber(clock[2])/1000)
local next = tonumber(redis.call('GET', KEYS[1]) or '0')
if next > now then return next-now end
redis.call('SET', KEYS[1], now+tonumber(ARGV[1]), 'PX', ARGV[1])
return 0
""", 3, *keys, outage_key(provider), interval))
                if wait < -2147483648:
                    raise _busy(provider, "outage", -wait-2147483648)
                if wait < 0:
                    raise _busy(provider, "cooldown", -wait)
                if wait == 0:
                    return
                time.sleep(min(wait / 1000, 0.5))
    except (redis.RedisError, OSError):
        raise _busy(provider, "coordination_unavailable") from None
    raise _busy(provider, "pacing_timeout")


def _retry_after(headers, default):
    value = str(headers.get("Retry-After", headers.get("retry-after", ""))).strip()
    seconds = default
    try:
        if value.isdigit():
            parsed = int(value)
        else:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            parsed = math.ceil((date - datetime.now(timezone.utc)).total_seconds())
        if 0 < parsed <= 2**31 - 1:
            seconds = parsed
    except (ValueError, TypeError, OverflowError):
        pass
    return seconds


def _extend(key, seconds):
    try:
        with storage() as client:
            client.eval("""
local ttl = redis.call('TTL', KEYS[1])
if ttl < tonumber(ARGV[1]) then redis.call('SET', KEYS[1], '1', 'EX', ARGV[1]) end
return 1
""", 1, key, seconds)
    except (redis.RedisError, OSError):
        pass  # New calls still fail closed if Redis coordination is unavailable.


def record_limit(provider, headers):
    seconds = _retry_after(headers, 60)
    _extend(_keys(provider)[1], seconds)
    logger.warning("Recognition provider rate limited: provider=%s, cooldown_seconds=%s", provider, seconds)


def record_outage(provider, reason, headers=None):
    """Stop only this provider; never retry the failed call or clear a 429."""
    defaults = {"transport": 60, "server": 60, "auth": 300}
    if reason not in defaults:
        raise ValueError("Unsupported outage reason")
    seconds = max(defaults[reason], _retry_after(headers or {}, defaults[reason]))
    _extend(outage_key(provider), seconds)
    logger.warning("Recognition provider unavailable: provider=%s, reason=%s, cooldown_seconds=%s",
                   provider, reason, seconds)
