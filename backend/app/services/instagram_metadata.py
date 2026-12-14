"""Short-lived public Instagram extraction handoff; metadata only, never media."""
import hashlib
import json
import math
import time
from urllib.parse import urljoin, urlsplit

import redis

PREFIX = "mediahub:instagram:metadata:v1:"
MAX_BYTES = 256 * 1024
MAX_ENTRIES = 128
INFO_FIELDS = ("id", "display_id", "title", "description", "duration", "timestamp", "upload_date",
               "uploader", "uploader_id", "channel", "channel_id", "availability", "view_count")
FORMAT_FIELDS = ("format_id", "format_note", "ext", "width", "height", "fps", "vcodec", "acodec",
                 "tbr", "vbr", "abr", "asr", "audio_channels", "filesize", "filesize_approx",
                 "quality", "preference", "source_preference", "language", "language_preference")
STORE = """
local clock = redis.call('TIME')
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
redis.call('ZADD', KEYS[2], tonumber(clock[1])*1000000+tonumber(clock[2]), KEYS[1])
local excess = redis.call('ZCARD', KEYS[2])-tonumber(ARGV[3])
if excess > 0 then
  for _, old in ipairs(redis.call('ZRANGE', KEYS[2], 0, excess-1)) do
    redis.call('DEL', old); redis.call('ZREM', KEYS[2], old)
  end
end
redis.call('EXPIRE', KEYS[2], 1200)
return 1
"""


def _key(url):
    from app.core.config import settings
    from app.services.download_capacity import public_source_key
    identity = public_source_key(url)
    if not identity or not identity.startswith("instagram:"):
        return None
    return PREFIX + hashlib.sha256((settings.telegram_bot_token + "|" + identity).encode()).hexdigest()


def _ttl():
    from app.services.source_capacity import configuration
    return max(0, min(600, int(configuration()["downloads.metadata_seconds"])))


def _storage():
    from app.services.source_capacity import storage
    return storage()


def _cdn(url):
    if not isinstance(url, str) or not 1 <= len(url) <= 16384 or any(ord(c) < 32 or c == "\\" for c in url):
        raise ValueError("Invalid media URL")
    p = urlsplit(url)
    host = (p.hostname or "").lower()
    if (p.scheme != "https" or p.port not in (None, 443) or p.username or p.password or p.fragment
            or not any(host == d or host.endswith("."+d) for d in ("cdninstagram.com", "fbcdn.net"))):
        raise ValueError("Unsupported media host")
    return url


def _scalars(data, fields):
    result = {}
    for key in fields:
        value = data.get(key)
        if value is None:
            continue
        if not isinstance(value, (str, int, float, bool)):
            raise ValueError("Unsupported metadata value")
        if isinstance(value, str) and len(value) > 20000:
            raise ValueError("Oversized metadata value")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("Non-finite metadata value")
        result[key] = value
    return result


def _headers(data):
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("Invalid headers")
    safe = {}
    allowed = {"user-agent", "referer", "origin", "accept", "accept-language"}
    for name, value in data.items():
        if not isinstance(name, str) or name.lower() in {"cookie", "authorization", "proxy-authorization"}:
            raise ValueError("Authenticated metadata cannot be shared")
        if name.lower() not in allowed:
            continue
        if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 32 for c in value):
            raise ValueError("Invalid header value")
        safe[name] = value
    return safe


def _format(data):
    if not isinstance(data, dict) or data.get("has_drm") or data.get("cookies"):
        raise ValueError("Unsupported format")
    protocol = data.get("protocol") or "https"
    if protocol not in {"https", "http", "http_dash_segments"}:
        raise ValueError("Unsupported transfer protocol")
    result = {**_scalars(data, FORMAT_FIELDS), "url": _cdn(data.get("url")), "protocol": protocol,
              "http_headers": _headers(data.get("http_headers"))}
    for key in ("manifest_url", "fragment_base_url"):
        if data.get(key):
            result[key] = _cdn(data[key])
    if "fragments" in data:
        fragments = data["fragments"]
        if not isinstance(fragments, list) or not 1 <= len(fragments) <= 512:
            raise ValueError("Unsupported fragments")
        result["fragments"] = []
        for fragment in fragments:
            if not isinstance(fragment, dict):
                raise ValueError("Invalid fragment")
            url = fragment.get("url")
            if not url:
                url = urljoin(result.get("fragment_base_url", ""), fragment.get("path", ""))
            result["fragments"].append({**_scalars(fragment, ("duration", "range")), "url": _cdn(url)})
    if protocol == "http_dash_segments" and not result.get("fragments"):
        raise ValueError("Missing DASH fragments")
    return result


def _entry(data, *, nested=False):
    if not isinstance(data, dict) or data.get("cookies") or data.get("has_drm"):
        raise ValueError("Unsupported extraction")
    if data.get("availability") not in (None, "public"):
        raise ValueError("Only public media can be shared")
    kind = data.get("_type", "video")
    if kind not in {"video", "playlist"} or (nested and kind != "video"):
        raise ValueError("Unresolved extraction cannot be shared")
    if not isinstance(data.get("id"), (str, int)):
        raise ValueError("Missing media identity")
    result = {**_scalars(data, INFO_FIELDS), "id": str(data["id"]), "_type": kind,
              "extractor": "Instagram", "extractor_key": "Instagram",
              "http_headers": _headers(data.get("http_headers"))}
    if data.get("__mediahub_provider") == "brightdata" and kind == "video":
        result["__mediahub_provider"] = "brightdata"
    if kind == "playlist":
        entries = data.get("entries")
        if not isinstance(entries, list) or not 1 <= len(entries) <= 40:
            raise ValueError("Unsupported album")
        result["entries"] = [_entry(e, nested=True) for e in entries]
        return result
    formats = data.get("formats")
    if formats:
        if not isinstance(formats, list) or len(formats) > 128:
            raise ValueError("Too many formats")
        result["formats"] = [_format(f) for f in formats]
    elif data.get("url"):
        result.update(_format(data))
    thumbnails = data.get("thumbnails") or []
    if not isinstance(thumbnails, list) or len(thumbnails) > 40:
        raise ValueError("Invalid thumbnails")
    result["thumbnails"] = [{**_scalars(t, ("width", "height", "preference", "id")), "url": _cdn(t["url"])}
                            for t in thumbnails if isinstance(t, dict) and t.get("url")]
    if data.get("thumbnail"):
        result["thumbnail"] = _cdn(data["thumbnail"])
    if not result.get("formats") and not result.get("url") and not result["thumbnails"]:
        raise ValueError("No reusable media")
    return result


def remember(url, raw):
    """Only called after anonymous raw extraction; no cache errors break download."""
    if isinstance(raw, dict) and raw.get("__mediahub_cached_instagram"):
        return False  # A metadata cache hit must never refresh signed-link lifetime.
    key = _key(url)
    if key is None:
        return False
    try:
        info = _entry(raw)
        ttl = _ttl()
        if not ttl:
            return False
        created = float(raw.get("__mediahub_origin_time", time.time())) if info.get("__mediahub_provider") else time.time()
        age = time.time() - created
        if not math.isfinite(age) or age < 0 or age >= ttl:
            return False
        encoded = json.dumps({"created": created, "info": info}, ensure_ascii=False, allow_nan=False)
        if len(encoded.encode()) > MAX_BYTES:
            return False
        with _storage() as client:
            client.eval(STORE, 2, key, PREFIX+"index", encoded, ttl, MAX_ENTRIES)
        return True
    except (redis.RedisError, OSError, ValueError, TypeError, KeyError, OverflowError):
        return False


def read(url):
    key = _key(url)
    if key is None:
        return None
    try:
        ttl = _ttl()
        if not ttl:
            return None
        with _storage() as client:
            encoded = client.get(key)
            remaining = client.ttl(key) if encoded else 0
        if not encoded or remaining <= 0 or len(encoded.encode()) > MAX_BYTES:
            return None
        value = json.loads(encoded)
        age = time.time() - float(value["created"])
        if not math.isfinite(age) or age < 0 or age >= ttl:
            return None
        result = _entry(value["info"])
        result["webpage_url"] = url
        return result
    except (redis.RedisError, OSError, ValueError, TypeError, KeyError, OverflowError):
        return None
