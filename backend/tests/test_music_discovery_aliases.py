"""Synthetic translated titles and number spellings; no live provider calls."""
import io
import time
import wave
from urllib.parse import unquote_plus

import httpx
import pytest

from app.services import media_tool_providers as providers, media_tool_shazam as shazam
from app.services import music_identity as identity, music_source_cache as cache
from app.services import music_sources as sources, musicfa, recognition_access
from app.services.music_source_catalog import BY_KEY
from .test_musicfa import mp3
from .test_music_sources import page_url, media_url

TRACK = {"title": "Original Song (My Translated Song Name)", "artist": "Three Band",
         "duration": None, "recognition_provider": "shazamio", "recognition_key": "12345"}
SOURCE_TRACK = {"title": "Original Song", "artist": "3Band"}
SITE = BY_KEY["rozmusic"]


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(cache, "_remote", lambda operation: None)
    monkeypatch.setattr(recognition_access, "check", lambda provider: None)
    monkeypatch.setattr(sources, "SOURCES", [SITE])
    cache._local.clear()
    yield
    cache._local.clear()


def search_body(site=SITE, track=SOURCE_TRACK):
    return f'<article><h2><a href="{page_url(site)}">{track["artist"]} {track["title"]}</a></h2></article>'


def test_discovery_is_recording_scoped_and_does_not_rewrite_identity():
    assert identity.discovery_track(TRACK) == {**TRACK, "title": "Original Song"}
    assert identity.discovery_track(TRACK, numeric_artist=True) == {
        **TRACK, "title": "Original Song", "artist": "3 Band"}
    for changed in ({"recognition_provider": "audd"}, {"recognition_key": None}):
        track = {**TRACK, **changed}
        assert identity.discovery_track(track, numeric_artist=True) == track
    assert identity.numeric_band_artist("Third Band") == "Third Band"
    assert identity.numeric_band_artist("Three Days") == "Three Days"
    assert TRACK["artist"] == "Three Band" and "(" in TRACK["title"]


@pytest.mark.parametrize("title", ["Original Song (Part Two of Three)", "Original Song (Version 2 Extended)",
    "Song (My Translated Song Name)", "Original Song (Unknown Version)", "Original Song (Chapter One Again)"])
def test_structured_or_short_unknown_suffixes_are_not_discarded(title):
    assert identity.subtitle_discovery_title(title) == title


def test_number_spacing_matches_only_the_discovery_variant():
    body = search_body()
    assert sources.search_pages(SITE, TRACK, body) == []
    assert sources.search_pages(SITE, TRACK, body, numeric_artist=True) == [page_url(SITE)]
    discovery = identity.discovery_track(TRACK, numeric_artist=True)
    for artist in ("3 Band", "3Band", "۳Band"):
        media = media_url(SITE, {**SOURCE_TRACK, "artist": artist})
        assert sources._file_identity(SITE, media, discovery)
        assert not sources._file_identity(SITE, media, TRACK)


@pytest.mark.parametrize("first,expected", [("empty", 2), ("found", 1), (403, 1), (429, 1)])
def test_numeric_search_is_one_bounded_fallback_after_an_empty_result(monkeypatch, first, expected):
    calls = []
    def handle(request):
        calls.append(request)
        if len(calls) == 1:
            if isinstance(first, int):
                return httpx.Response(first)
            body = search_body(track={**SOURCE_TRACK, "artist": TRACK["artist"]}) if first == "found" else "<html>No matches</html>"
        else:
            assert "3 Band Original Song" in unquote_plus(str(request.url))
            body = search_body()
        return httpx.Response(200, text=body, headers={"Content-Type": "text/html"})
    monkeypatch.setattr(musicfa, "_client", lambda: httpx.Client(transport=httpx.MockTransport(handle)))
    result = sources._search(SITE, TRACK, time.monotonic()+5, lambda: None)
    assert len(calls) == expected
    assert list(result) == ([] if isinstance(first, int) else [page_url(SITE)])
    if isinstance(first, int):
        assert not result.available and cache.read(["cooldown:"+SITE.key])


def catalogues(monkeypatch, mp3, sites):
    calls = []
    def handle(request):
        calls.append(request)
        assert "cookie" not in request.headers and "authorization" not in request.headers
        site = next(s for s in sites if request.url.host in (s.host, *s.media_hosts))
        if request.url.host == site.host:
            if str(request.url) == page_url(site):
                body = f'<article><a href="{media_url(site, SOURCE_TRACK)}">Download 320</a></article>'
            elif "Three Band" in unquote_plus(str(request.url)):
                body = "<html>No matches</html>"
            else:
                assert "3 Band Original Song" in unquote_plus(str(request.url))
                body = search_body(site)
            return httpx.Response(200, text=body, headers={"Content-Type": "text/html"})
        assert str(request.url) == media_url(site, SOURCE_TRACK)
        start, end = map(int, request.headers["range"].removeprefix("bytes=").split("-"))
        assert end - start + 1 == musicfa.PROBE_LIMIT
        chunk = mp3[start:end+1]
        return httpx.Response(206, content=chunk, headers={"Content-Type": "audio/mpeg",
            "Content-Range": f"bytes {start}-{start+len(chunk)-1}/{len(mp3)}"})
    monkeypatch.setattr(musicfa, "_client", lambda: httpx.Client(transport=httpx.MockTransport(handle)))
    return calls


@pytest.mark.parametrize("response", ["same_key", "wrong_key", "no_match", "provider_rate_limited"])
def test_real_audio_probe_needs_same_recording_key_and_removes_samples(mp3, monkeypatch, tmp_path, response):
    calls = catalogues(monkeypatch, mp3, [SITE])
    fingerprints = []
    async def recognize(content):
        with wave.open(io.BytesIO(content)) as audio:
            assert audio.getframerate() == 16000 and audio.getnchannels() == 1
            assert 8*16000 <= audio.getnframes() <= 12*16000
        fingerprints.append(True)
        if response == "provider_rate_limited":
            raise providers.ToolError(response)
        if response == "no_match":
            return {"matches": []}
        return {"matches": [{"id": "match"}], "track": {"title": TRACK["title"], "subtitle": TRACK["artist"],
            "key": "12345" if response == "same_key" else "67890"}}
    monkeypatch.setattr(shazam, "recognize_sample", recognize)
    monkeypatch.setattr(musicfa.tempfile, "tempdir", str(tmp_path))
    track = dict(TRACK)
    result = sources.find_tracks(track)
    assert len(fingerprints) == 1 and not list(tmp_path.iterdir())
    assert track == TRACK  # Discovery aliases never change displayed attribution.
    ranges = [r.headers["range"] for r in calls if r.url.host in SITE.media_hosts]
    assert len(ranges) == 2 and ranges[0].startswith("bytes=0-") and not ranges[1].startswith("bytes=0-")
    if response != "same_key":
        assert result == []
        return
    assert len(result) == 1 and result[0]["verified_recording_key"] == TRACK["recognition_key"]
    assert result[0]["title"] == TRACK["title"] and result[0]["channel"] == TRACK["artist"]
    assert result[0]["identity_match"] == "audio"
    assert providers.automatic_song_candidate(track, result) == 0
    count = len(calls)
    assert sources.find_tracks(dict(TRACK)) == result
    assert len(calls) == count and len(fingerprints) == 1


@pytest.mark.parametrize("busy", [False, True])
def test_shared_verification_budget_and_stop_after_service_error(mp3, monkeypatch, busy):
    sites = [SITE, BY_KEY["upmusics"], BY_KEY["musicviral"]]
    catalogues(monkeypatch, mp3, sites)
    fingerprints = []
    async def recognize(content):
        fingerprints.append(True)
        if busy:
            raise providers.ToolError("provider_rate_limited")
        return {"matches": []}
    monkeypatch.setattr(shazam, "recognize_sample", recognize)
    assert sources.find_tracks(TRACK, sources=sites) == []
    assert len(fingerprints) == (1 if busy else 2)
