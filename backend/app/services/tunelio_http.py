"""Documented Tunelio API, no cookies, proxies, redirects or retrying requests."""
from contextlib import contextmanager
import http.client
import json
import math
from pathlib import Path
import re
import ssl
import subprocess
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from app.services.tunelio_config import Unavailable, ensure

HOST = "tunelio.dev"
QUALITIES = ("144p", "240p", "360p", "480p", "720p", "1080p")
MAX_BYTES = 1900 * 1024**2


def video_id(url):
    """Send only an exact video ID. Never forward a user query, share token or playlist."""
    if not isinstance(url, str) or len(url) > 2048 or re.search(r"[\s\\\x00-\x1f\x7f]", url):
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or parts.netloc.lower() not in {
                "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}:
            return None
        query = parse_qs(parts.query, keep_blank_values=True, max_num_fields=40)
        if set(query).intersection({"list", "index", "start_radio", "playlist"}):
            return None
        if parts.hostname == "youtu.be":
            value = parts.path.removeprefix("/").removesuffix("/")
        elif parts.path == "/watch":
            values = query.get("v", [])
            value = values[0] if len(values) == 1 else ""
        elif parts.path.startswith("/shorts/"):
            value = parts.path[8:].removesuffix("/")
        else:
            return None
        if parts.path != "/watch" and "v" in query:
            return None
        return value if re.fullmatch(r"[A-Za-z0-9_-]{11}", value) else None
    except ValueError:
        return None


def canonical(video):
    ensure(isinstance(video, str) and re.fullmatch(r"[A-Za-z0-9_-]{11}", video))
    return "https://www.youtube.com/watch?v=" + video


def tunnel(url):
    ensure(isinstance(url, str) and url.isascii() and len(url) <= 32768
           and not re.search(r"[\s\\#\x00-\x1f\x7f]", url))
    if url.startswith("/tunnel?"):
        url = "https://" + HOST + url
    try:
        parts = urlsplit(url)
        ensure(parts.scheme == "https" and parts.path in ("/tunnel", "/tunnel/") and parts.query
               and re.fullmatch(r"(?:[a-z0-9][a-z0-9-]{0,62}\.)*tunelio\.dev(?::443)?", parts.netloc.lower()))
        return parts.hostname, parts.path + "?" + parts.query
    except ValueError:
        raise Unavailable() from None


class Cooldown(Unavailable):
    def __init__(self, value):
        from email.utils import parsedate_to_datetime
        super().__init__()
        self.seconds = 60
        try:
            self.seconds = max(60, int(value) if value.isdecimal() else
                               math.ceil(parsedate_to_datetime(value).timestamp() - time.time()))
        except (ValueError, OverflowError, TypeError, OSError):
            pass


@contextmanager
def connection(host, path, key=None):
    headers = {"Accept-Encoding": "identity", "User-Agent": "MediaHub-YouTube/1.0"}
    if key is not None:
        ensure(key and host == HOST and path.partition("?")[0] in ("/info", "/create", "/credits"))
        headers.update(Authorization="Bearer " + key, Accept="application/json")
    # http.client never follows redirects and doesn't log request URLs.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    conn = http.client.HTTPSConnection(host, timeout=12 if key else 25, context=context)
    try:
        conn.request("GET", path, headers=headers)
        with conn.getresponse() as response:
            if response.status in (401, 402, 429) or response.status >= 500:
                raise Cooldown(response.getheader("Retry-After", ""))
            ensure(response.status == 200)
            yield response
    finally:
        conn.close()


def api(key, endpoint, **params):
    path = endpoint + ("?" + urlencode(params) if params else "")
    try:
        with connection(HOST, path, key) as response:
            raw = response.read(1048577)
            ensure(len(raw) <= 1048576)
            data = json.loads(raw)
            ensure(isinstance(data, dict) and data.get("status", "ok") == "ok")
            return data
    except Unavailable:
        raise
    except Exception:
        raise Unavailable() from None


def balance(key):
    data = api(key, "/credits")
    credits = data.get("credits")
    ensure(type(credits) is int and credits >= 0)
    return credits, data.get("plan") in ("pro", "ultra", "mega")


def size_ok(size, maximum):
    return size is None or (type(size) is int and 0 < size <= maximum)


def metadata(key, video):
    data = api(key, "/info", url=canonical(video))
    title = data.get("title")
    seconds = data.get("duration_seconds")
    ensure(isinstance(title, str) and title.strip() and type(seconds) in (int, float)
           and 0 < seconds <= 86400)
    ensure(not any(data.get(flag) for flag in ("is_live", "is_private", "is_unlisted", "age_restricted")))
    ensure(data.get("availability") in (None, "public"))
    ensure(isinstance(data.get("formats"), list))
    choices = {}
    for item in data["formats"]:
        if not isinstance(item, dict):
            continue
        label = item.get("quality")
        size = item.get("file_size")
        if type(size) is int and size == 0:
            size = None
        if label not in QUALITIES or not size_ok(size, MAX_BYTES):
            continue
        height = item.get("height") or int(label[:-1])
        width = item.get("width")
        if type(height) is not int or (width is not None and type(width) is not int):
            continue
        if height != int(label[:-1]) or (width is not None and not 0 < width <= 8192):
            continue
        choices[label] = {"size": size, "width": width}
    ensure(choices)
    return {"title": " ".join(title.split())[:300], "duration": seconds, "choices": choices}


def fetch(key, video, quality, path, maximum, progress):
    ensure(quality in QUALITIES)
    result = api(key, "/create", url=canonical(video), quality=quality)
    ensure(result.get("mode", "video") == "video" and result.get("quality", quality) == quality
           and size_ok(result.get("file_size") or None, maximum))
    host, target = tunnel(result.get("url"))
    # No bearer token, shared session, redirects or media URL in persisted state.
    with connection(host, target) as response:
        kind = response.getheader("Content-Type", "").partition(";")[0].strip().lower()
        ensure(kind in {"video/mp4", "application/octet-stream", "binary/octet-stream", ""})
        length = response.getheader("Content-Length")
        if length is not None:
            ensure(re.fullmatch(r"[0-9]{1,14}", length))
            length = int(length)
            ensure(size_ok(length, maximum))
        started = last = time.monotonic()
        size = 0
        with path.open("xb") as file:
            while chunk := response.read1(min(131072, maximum - size + 1)):
                size += len(chunk)
                now = time.monotonic()
                ensure(size <= maximum and now - started < 900)
                file.write(chunk)
                if now - last >= 0.75:
                    progress({"status": "downloading", "downloaded_bytes": size,
                              "total_bytes": length, "speed": size / max(now - started, 0.01)})
                    last = now
        ensure(size and (length is None or size == length))
        progress({"status": "downloading", "downloaded_bytes": size, "total_bytes": size})


def verify(path: Path, duration, quality):
    """Inspect actual MP4 packets before handing the file to the normal job pipeline."""
    result = subprocess.run([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mov", "-count_packets",
        "-show_entries", "stream=codec_type,codec_name,duration,nb_read_packets,nb_frames,height",
        "-of", "json", str(path),
    ], capture_output=True, timeout=60)
    ensure(result.returncode == 0 and not result.stderr.strip())
    valid = set()
    for track in json.loads(result.stdout).get("streams", []):
        kind = track.get("codec_type")
        if kind not in ("audio", "video") or not track.get("codec_name"):
            continue
        if kind == "video" and track.get("height") != int(quality[:-1]):
            continue
        packets = int(track.get("nb_read_packets", 0))
        frames = track.get("nb_frames")
        if packets < 1 or (frames not in (None, "N/A") and packets + 2 < int(frames)):
            continue
        if abs(float(track.get("duration", -10)) - duration) <= 3:
            valid.add(kind)
    ensure(valid == {"video", "audio"})
