# Public Instagram downloads

An upstream HTTP 429 means Instagram is rate limiting access. It can affect
different public posts before or after the quality menu appears. It does not identify
which request or user caused the restriction, and the duration is not guaranteed.

With the default direct-only configuration, the application stops at the first
429 observed by its Instagram yt-dlp session.
It does not run the normal metadata fallback or Celery retry loop for this error.
The same guard covers public video/photo extraction, worker downloads and the
Instagram link sample used by music recognition. YouTube and other sites retain
their existing profiles and retry behavior. No Instagram account cookies or
external proxy are introduced.

The cooldown is shared in Redis under `mediahub:instagram:cooldown`. A valid
`Retry-After` response header is respected; otherwise the application waits
15 minutes before allowing another attempt. Requests during the cooldown return
immediately and do not extend the deadline or contact Instagram. A further 429
starts another cooldown. This backoff reduces repeated requests; it cannot
remove an upstream block or promise that the next attempt will succeed.

Without an explicitly enabled backup, new downloads and music-link submissions
are rejected during a known cooldown
before creating a job or consuming an attempt. A request already admitted before
the upstream limit appears follows the existing failure/accounting rules.
Music samples are cleaned up on failure. File and voice recognition remain
available. The rate-limit message has editable Persian and English defaults in
the admin message catalogue.

Redis shares the deadline between containers and sample processes. During a
Redis outage, a process retains its last observed deadline locally; this fallback
cannot coordinate separate processes. Restoring Redis restores shared backoff.

## Reuse between quality selection and download

After a successful anonymous public-post lookup, the API keeps a small, validated
extraction snapshot in Redis. The Worker can pass this snapshot to its existing
yt-dlp format selector and downloader, avoiding a second request for the post.
Video quality, separate audio streams, supported DASH fragments and carousel
positions are preserved. Normal progress, size limits, cancellation, conversion
and delivery cleanup still apply. The snapshot contains metadata and temporary
CDN URLs, **never audio/video bytes**; it does not create an archive on the server.

The existing **Link metadata lifetime** setting controls this handoff: 120 seconds
by default, at most 600 seconds, and zero disables it. Reads do not refresh the
original expiry. Entries are bot/source scoped, limited to 256 KiB each and 128
entries in total. Only resolved anonymous public Instagram posts with reviewed
Instagram/Meta CDN URLs are admitted. Account cookies, stories, user uploads,
private media and unsupported extraction shapes are excluded. Expired, malformed,
unsupported or unavailable snapshots use the existing extraction path.

A warm snapshot does not bypass a known Instagram cooldown or CDN HTTP 429.
Signed URLs can expire independently of the cache, and Instagram can limit the
media transfer itself. This change removes redundant post extraction; it cannot
guarantee access or eliminate source restrictions. No forced re-extraction,
extra retry, cookie or proxy fallback is added.

## Read-only diagnosis

From `/opt/mediahub-ai`, print the remaining cooldown without requesting a post:

```bash
sudo docker compose exec -T backend python - <<'PY'
from app.services.instagram_access import remaining_seconds
print('INSTAGRAM_COOLDOWN_SECONDS=' + str(remaining_seconds()))
PY
```

Zero means the application permits an attempt, not that Instagram has lifted
the restriction. After the cooldown, test one public link on the operator's
server. Do not repeatedly probe posts during the cooldown, clear the Redis key
to force retries, or restart the stack to try to remove the restriction.

Safe logs show `Instagram metadata reused: download=True` when a download uses
the handoff. A newly observed rejected HTTP request logs
`Instagram request rejected: stage=metadata` or `stage=media`; the log does not
include source URLs, signed CDN URLs or response bodies. Historical
`instagram_rate_limited` job records alone do not identify which stage failed.

Automated tests use synthetic URLs and responses. They verify one-request
failure, cross-path backoff, expiry, response headers, worker cleanup and
localized messages. Synthetic API-to-Worker tests also run real yt-dlp and FFmpeg
with local fixture responses to verify quality/audio/album selection, one post
extraction, expiration and 429 cleanup. Real Redis tests verify bounded retention.
They do not establish live access from a production IP.
# Optional external fallback

An opt-in Bright Data adapter can resolve public Reels after a metadata HTTP 429.
It is disabled by default and requires an administrator's API key, explicit
activation, and daily/monthly caps. See [setup and limitations](INSTAGRAM_BACKUP.md).
Its complete transfer still needs acceptance on the deployment server.
