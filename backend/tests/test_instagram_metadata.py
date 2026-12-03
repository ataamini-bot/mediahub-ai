"""Exercise the metadata-to-worker handoff without contacting Instagram."""
import copy
import io
import json
import os
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.error import HTTPError
from uuid import uuid4

import pytest
import redis
from yt_dlp import YoutubeDL
from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.networking.common import Response

from app.core.config import settings
from app.models.download_job import DownloadJobStatus
from app.services import instagram_access as guard, instagram_metadata as cache
from app.services.download import DownloadService, _get_instagram_raw_info
from app.workers.tasks import download as worker

URL = "https://www.instagram.com/reel/PublicTest/"
CDN = "https://media.cdninstagram.com/"


def video():
    return {"id": "synthetic", "title": "Public test video", "duration": 2,
            "http_headers": {"Referer": "https://www.instagram.com/"},
            "formats": [
                {"format_id": str(h), "url": CDN + str(h) + ".mp4", "ext": "mp4",
                 "width": h * 16 // 9, "height": h, "vcodec": "avc1", "acodec": "mp4a.40.2"}
                for h in (720, 1080)
            ] + [{"format_id": "audio", "url": CDN + "audio.m4a", "ext": "m4a",
                  "vcodec": "none", "acodec": "mp4a.40.2", "abr": 128}]}


@pytest.fixture
def memory(monkeypatch):
    state = SimpleNamespace(now=1000.0, cooldown=0, ttl=120, data={}, writes=0)

    class Store:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def eval(self, _script, _count, key, _index, value, ttl, _bound):
            state.data[key] = (value, state.now + ttl)
            state.writes += 1
        def get(self, key):
            value, until = state.data.get(key, (None, 0))
            return value if until > state.now else None
        def ttl(self, key):
            return int(state.data.get(key, (None, 0))[1] - state.now)

    monkeypatch.setattr(cache, "_storage", Store)
    monkeypatch.setattr(cache, "_ttl", lambda: state.ttl)
    monkeypatch.setattr(cache, "time", SimpleNamespace(time=lambda: state.now))
    monkeypatch.setattr(guard, "_local_until", 0)
    monkeypatch.setattr(guard, "time", SimpleNamespace(monotonic=lambda: state.now))
    monkeypatch.setattr(guard, "pace_instagram", lambda: None)
    def cooldown(seconds=None):
        if seconds:
            state.cooldown = max(state.cooldown, state.now + seconds)
        return max(0, int(state.cooldown - state.now))
    monkeypatch.setattr(guard, "_redis_operation", cooldown)
    return state


@pytest.fixture(scope="module")
def media_bytes(tmp_path_factory):
    folder = tmp_path_factory.mktemp("synthetic-instagram")
    result = {}
    for height in (720, 1080):
        path = folder / f"{height}.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
            f"color=size={height*16//9}x{height}:rate=1", "-f", "lavfi", "-i", "sine=sample_rate=44100",
            "-t", "2", "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p",
            "-c:a", "aac", str(path)], check=True)
        result[CDN + path.name] = path.read_bytes()
    audio = folder / "audio.m4a"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(folder / "720.mp4"),
                    "-vn", "-c:a", "copy", str(audio)], check=True)
    result[CDN + audio.name] = audio.read_bytes()
    for path in folder.iterdir():
        path.unlink()
    return result


@pytest.fixture
def runtime(memory, media_bytes, monkeypatch, tmp_path):
    state = SimpleNamespace(extractions=[], transfers=[], raw=video(), fail=False)
    class SyntheticIE(InfoExtractor):
        _VALID_URL = r"https://www\.instagram\.com/reel/(?P<id>PublicTest)/"
        def _real_extract(self, url):
            state.extractions.append(url)
            assert len(state.extractions) == 1, "Worker fetched the post again"
            return copy.deepcopy(state.raw)

    def opener(request):
        assert request.url in media_bytes
        state.transfers.append(request.url)
        if state.fail:
            raise HTTPError(request.url, 429, "Too Many Requests", {"Retry-After": "120"}, None)
        body = media_bytes[request.url]
        return Response(io.BytesIO(body), request.url, {"Content-Length": str(len(body))}, status=200)

    def factory(options):
        downloader = YoutubeDL({**options, "cachedir": False, "fixup": "never"}, auto_init=False)
        downloader.add_info_extractor(SyntheticIE())
        downloader.urlopen = opener
        return downloader

    monkeypatch.setattr(guard.yt_dlp, "YoutubeDL", factory)
    monkeypatch.setattr(worker, "DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(worker, "_check_job_control", lambda _id: None)
    monkeypatch.setattr(worker, "_update_download_stats", lambda **_values: None)
    monkeypatch.setattr(worker, "_set_processing", lambda _id, **_claim: True)
    monkeypatch.setattr(worker, "_get_job_status", lambda _id: DownloadJobStatus.PROCESSING)
    state.job = SimpleNamespace(status=DownloadJobStatus.PENDING, source_url=URL, format_id=None,
        quality="1080p", media_type="video", output_format=None, playlist_index=None,
        plan_limits_snapshot={"max_file_size_mb": 2})
    session = MagicMock()
    session.__enter__.return_value.execute.return_value.scalar_one_or_none.return_value = state.job
    monkeypatch.setattr(worker, "WorkerSessionLocal", lambda: session)
    state.completed, state.failed = MagicMock(), MagicMock()
    monkeypatch.setattr(worker, "_set_completed", state.completed)
    monkeypatch.setattr(worker, "_set_failed", state.failed)
    monkeypatch.setattr(worker.download_task, "retry", lambda **_kwargs: pytest.fail("Unexpected retry"))
    return state


@pytest.mark.parametrize("quality,format_id,kind,output,expected", [
    ("720p", None, "video", None, "720.mp4"),
    ("1080p", None, "video", None, "1080.mp4"),
    ("720p", "720", "video", None, "720.mp4"),
    (None, None, "audio", "mp3", "audio.m4a"),
])
def test_quality_menu_to_real_worker_reuses_extraction(runtime, memory, tmp_path, quality, format_id, kind, output, expected):
    menu = DownloadService.get_media_info(URL)
    assert len(menu["formats"]) >= 2 and memory.writes == 1
    assert not runtime.transfers  # Listing qualities did not download media.
    runtime.job.quality, runtime.job.format_id = quality, format_id
    runtime.job.media_type, runtime.job.output_format = kind, output
    assert worker.download_task.run(15) == "Download job 15 completed"
    assert runtime.extractions == [URL] and runtime.transfers == [CDN + expected]
    runtime.completed.assert_called_once()
    runtime.failed.assert_not_called()
    path = tmp_path / ("15.mp3" if output else "15.mp4")
    streams = worker._probe_media_file(path)["streams"]
    assert any(s["codec_type"] == "audio" for s in streams)
    if kind == "video":
        assert next(s["height"] for s in streams if s["codec_type"] == "video") == int(quality[:-1])
    else:
        assert len(streams) == 1 and int(streams[0]["bit_rate"]) == 320000
    assert list(tmp_path.iterdir()) == [path]
    assert memory.writes == 1  # Read-only reuse never slides the signed-link TTL.


def test_cdn_429_with_warm_metadata_stops_without_retry_and_cleans_files(runtime, memory, tmp_path, caplog):
    DownloadService.get_media_info(URL)
    runtime.fail = True
    (tmp_path / "15.mp4.part").write_bytes(b"partial")
    with pytest.raises(guard.InstagramRateLimited):
        worker.download_task.run(15)
    assert runtime.extractions == [URL] and len(runtime.transfers) == 1
    runtime.completed.assert_not_called()
    assert "instagram_rate_limited" in str(runtime.failed.call_args)
    assert guard.remaining_seconds() == 120
    assert "Instagram request rejected: stage=media" in caplog.text
    assert not list(tmp_path.iterdir())
    with pytest.raises(guard.InstagramRateLimited):
        _get_instagram_raw_info(URL)
    assert len(runtime.transfers) == 1 and memory.writes == 1


def test_album_selection_preserves_the_original_item(runtime, memory):
    photo = {"id": "photo", "thumbnails": [{"url": CDN + "photo.jpg", "width": 1080, "height": 1080}]}
    runtime.raw = {"_type": "playlist", "id": "album", "title": "Mixed test", "entries": [photo, video()]}
    menu = DownloadService.get_media_info(URL)
    assert len(menu["entries"]) == 2
    assert worker._extract_instagram_image(URL, 1)["url"] == CDN + "photo.jpg"
    runtime.job.playlist_index = 2
    assert worker.download_task.run(15) == "Download job 15 completed"
    assert runtime.extractions == [URL] and runtime.transfers == [CDN + "1080.mp4"]
    assert memory.writes == 1


def test_cached_dash_fragments_download_through_the_real_worker(runtime, media_bytes):
    body = media_bytes[CDN + "1080.mp4"]
    media_bytes[CDN + "dash/init.mp4"] = body[:64]
    media_bytes[CDN + "dash/part.mp4"] = body[64:]
    runtime.raw["formats"][1].update(protocol="http_dash_segments",
        fragment_base_url=CDN + "dash/", fragments=[{"path": "init.mp4"}, {"path": "part.mp4", "duration": 2}])
    DownloadService.get_media_info(URL)
    assert worker.download_task.run(15) == "Download job 15 completed"
    assert runtime.extractions == [URL]
    assert runtime.transfers == [CDN + "dash/init.mp4", CDN + "dash/part.mp4"]
    runtime.completed.assert_called_once()


def test_expiry_disabled_and_storage_failure_fall_back_without_replaying_cached_links(memory, monkeypatch):
    calls = []
    def extract(_self, url, **_kwargs):
        calls.append(url)
        return video()
    monkeypatch.setattr(YoutubeDL, "extract_info", extract)
    _get_instagram_raw_info(URL)
    memory.now += 60
    _get_instagram_raw_info(URL)
    assert calls == [URL] and memory.writes == 1
    memory.now += 61
    _get_instagram_raw_info(URL)
    assert calls == [URL, URL] and memory.writes == 2
    memory.ttl = 0
    _get_instagram_raw_info(URL)
    assert len(calls) == 3 and memory.writes == 2
    memory.ttl = 120
    monkeypatch.setattr(cache, "_storage", lambda: (_ for _ in ()).throw(redis.ConnectionError("test outage")))
    _get_instagram_raw_info(URL)
    assert len(calls) == 4


def test_snapshot_identity_is_scoped_to_bot_post_and_unknown_query(memory, monkeypatch):
    assert cache.remember(URL, video())
    assert cache.read(URL + "?igsh=test")
    assert cache.read(URL + "?unknown=value") is None
    assert cache.read(URL.replace("PublicTest", "OtherPost")) is None
    monkeypatch.setattr(settings, "telegram_bot_token", "987654321:other-test-token")
    assert cache.read(URL) is None


@pytest.mark.parametrize("change", [
    lambda r: r.update(_type="url", url=URL),
    lambda r: r.update(cookies="secret"),
    lambda r: r.update(availability="private"),
    lambda r: r["http_headers"].update(Cookie="secret"),
    lambda r: r["formats"][0].update(http_headers={"Authorization": "secret"}),
    lambda r: r["formats"][0].update(url="https://cdninstagram.com.evil.test/file.mp4"),
    lambda r: r["formats"][0].update(url="https://127.0.0.1/file.mp4"),
    lambda r: r["formats"][0].update(url="https://secret@media.cdninstagram.com/file.mp4"),
    lambda r: r["formats"][0].update(has_drm=True),
    lambda r: r["formats"][0].update(protocol="m3u8_native"),
    lambda r: r.update(duration=float("nan")),
])
def test_unshareable_metadata_is_never_reused(memory, change):
    raw = video()
    change(raw)
    assert not cache.remember(URL, raw)
    assert cache.read(URL) is None and memory.writes == 0


def test_no_user_upload_story_or_unbounded_payload_enters_cache(memory):
    for url in ("upload://file.mp4", "https://youtube.com/watch?v=example",
                "https://www.instagram.com/stories/example/12345/"):
        assert not cache.remember(url, video())
    raw = video()
    raw["formats"] *= 43
    assert not cache.remember(URL, raw)
    raw = video()
    raw["formats"] = [dict(raw["formats"][0], format_note="x" * 20000) for _ in range(20)]
    assert not cache.remember(URL, raw)
    assert memory.writes == 0


def test_dash_fragments_and_separate_audio_survive_handoff(memory):
    raw = video()
    raw["formats"] = [raw["formats"][1], raw["formats"][2]]
    raw["formats"][0].update(acodec="none", protocol="http_dash_segments",
        fragment_base_url=CDN + "dash/", fragments=[{"path": "init.mp4"}, {"path": "part.mp4", "duration": 2}])
    raw["unneeded_private_field"] = "not retained"
    assert cache.remember(URL, raw)
    with guard.media_downloader(URL, {"quiet": True, "format": worker._instagram_format_selector(1080)}) as ydl:
        result = ydl.extract_info(URL, download=False)
    streams = result["requested_formats"]
    assert [s["format_id"] for s in streams] == ["1080", "audio"]
    assert streams[0]["fragments"] == [{"url": CDN + "dash/init.mp4"}, {"url": CDN + "dash/part.mp4", "duration": 2}]
    assert "not retained" not in next(iter(memory.data.values()))[0]


def test_real_redis_bounds_and_read_only_expiry(monkeypatch):
    if os.getenv("RUN_REDIS_INTEGRATION") != "1":
        pytest.skip("Real Redis handoff test runs in CI")
    prefix = "mediahub:test-instagram-metadata:" + uuid4().hex + ":"
    monkeypatch.setattr(cache, "PREFIX", prefix)
    monkeypatch.setattr(cache, "_ttl", lambda: 120)
    with cache._storage() as client:
        try:
            for i in range(cache.MAX_ENTRIES + 2):
                assert cache.remember(URL.replace("PublicTest", f"TestPost{i}"), video())
            assert client.zcard(prefix + "index") == cache.MAX_ENTRIES
            keys = [k for k in client.scan_iter(prefix + "*") if k != prefix + "index"]
            assert len(keys) == cache.MAX_ENTRIES
            url = URL.replace("PublicTest", "ExpiryPost")
            assert cache.remember(url, video())
            key = cache._key(url)
            client.expire(key, 30)
            assert cache.read(url)
            assert 0 < client.ttl(key) <= 30
            payload = json.loads(client.get(key))
            payload["created"] -= 121
            client.set(key, json.dumps(payload), ex=30)
            assert cache.read(url) is None
        finally:
            keys = list(client.scan_iter(prefix + "*"))
            if keys:
                client.delete(*keys)
