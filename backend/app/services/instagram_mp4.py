"""Read bounded MP4 metadata ranges; no media file is kept on disk."""
import re
import struct
import time
from urllib.parse import urljoin
import httpx

from app.services.instagram_metadata import _cdn


def client():
    return httpx.Client(timeout=httpx.Timeout(4, connect=3), follow_redirects=False, trust_env=False)


def atoms(data):
    offset = 0
    while offset + 8 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, offset)
        header = 8
        if size == 1:
            if offset + 16 > len(data):
                raise ValueError("Invalid MP4")
            size, header = struct.unpack_from(">Q", data, offset + 8)[0], 16
        if size < header or offset + size > len(data):
            raise ValueError("Invalid MP4")
        yield kind, data[offset + header:offset + size]
        offset += size


def parse_moov(data):
    width = height = 0
    duration = None
    for kind, body in atoms(data):
        if kind == b"mvhd" and len(body) >= 32:
            version = body[0]
            if version == 0:
                scale, length = struct.unpack_from(">II", body, 12)
            elif version == 1:
                scale, length = struct.unpack_from(">IQ", body, 20)
            else:
                continue
            if scale:
                duration = length / scale
        if kind == b"trak":
            for name, track in atoms(body):
                if name == b"tkhd" and len(track) in (84, 96):
                    w, h = struct.unpack_from(">II", track, len(track) - 8)
                    w, h = w >> 16, h >> 16
                    if w and h:
                        if width or not 16 <= w <= 16384 or not 16 <= h <= 16384:
                            raise ValueError("Unsupported MP4 tracks")
                        width, height = w, h
    if not width or not height or duration is None or not 0 < duration <= 86400:
        raise ValueError("Missing video dimensions")
    return width, height, duration


def dimensions(url):
    """Jump over mdat with Range. Read at most 2 MiB, even if Range is ignored."""
    deadline, used, total = time.monotonic() + 12, 0, None
    with client() as http:
        def part(start, length):
            nonlocal used, total, url
            if time.monotonic() >= deadline or used + length > 2 * 1024 * 1024:
                raise ValueError("MP4 probe limit")
            for _ in range(3):
                with http.stream("GET", _cdn(url), headers={"Range": f"bytes={start}-{start+length-1}"}) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        url = _cdn(urljoin(url, response.headers.get("location", "")))
                        continue
                    if response.status_code != 206:
                        if response.status_code == 429:
                            from app.services.instagram_backup import media_access
                            media_access(900)
                        raise ValueError("MP4 range unavailable")
                    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("content-range", ""))
                    if not match or int(match[1]) != start or int(match[2]) != start + length - 1:
                        raise ValueError("Invalid MP4 range")
                    size = int(match[3])
                    if not 16 <= size <= 2 * 1024**3 or (total is not None and total != size):
                        raise ValueError("Invalid MP4 size")
                    total = size
                    data = bytearray()
                    for chunk in response.iter_bytes(8192):
                        if time.monotonic() >= deadline:
                            raise ValueError("MP4 probe timeout")
                        data.extend(chunk)
                        if len(data) > length:
                            raise ValueError("MP4 response too large")
                    if len(data) != length:
                        raise ValueError("Truncated MP4 range")
                    used += length
                    return bytes(data)
            raise ValueError("MP4 redirect limit")

        offset = 0
        for _ in range(16):
            head = part(offset, 16)
            size, kind = struct.unpack_from(">I4s", head)
            header = 8
            if size == 1:
                size, header = struct.unpack_from(">Q", head, 8)[0], 16
            if size < header or offset + size > total:
                raise ValueError("Invalid MP4 atom")
            if kind == b"moov":
                return parse_moov(part(offset + header, size - header))
            offset += size
    raise ValueError("Missing MP4 metadata")
