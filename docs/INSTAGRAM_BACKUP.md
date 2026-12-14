# Optional Instagram Reels backup

Bright Data can resolve a public Reel when direct anonymous Instagram metadata
receives HTTP 429 or the shared Instagram cooldown is active. It is **disabled by
default**. This integration is a candidate until a real account and a complete
download have been tested on the deployment server. Application health checks
do not test vendor access, account credits, signed media links, or latency.

## Configure in the bot

1. Create your own account at [Bright Data](https://brightdata.com/products/web-scraper/instagram/reels).
   Check its current free allowance and Instagram Reels scraper availability.
   For no-cost use, do not add a paid balance, enable automatic recharge, or
   purchase a plan. The bot's request cap cannot enforce a vendor billing plan.
2. Obtain an API token in that account. Do not send it to support, paste it into
   terminal logs, or commit it to Git.
3. In a private chat, send `/igbackup` or open **Admin → Settings → Instagram backup**.
   Both require `settings.manage`. The command exits the current form after a
   successful read. It does not enable the provider or contact either service.
4. Set the API key. The bot deletes the incoming secret message when possible;
   the application stores the key encrypted with `DATA_ENCRYPTION_KEY`, never
   displays it, and does not include it in audit details. Telegram deletion is
   best effort, so this is not a guarantee of erasure from Telegram clients.
5. Start with a low daily cap (for example 5) and monthly cap (for example 30),
   then explicitly enable the backup. Defaults are 30/day and 500/month; maximums
   are 500/day and 5,000/month. Limits and counters use **UTC**.
6. Submit one public Reel while direct access is limited. Check the displayed
   quality, receive the entire file, and check its playback before increasing
   caps. The status panel shows request usage, not remaining vendor credit.

The Persian panel is **مدیریت → تنظیمات → پشتیبان اینستاگرام**. Panel copy and the
three new source error messages are editable through the existing text editor.
Only public individual `/reel/` and `/reels/` links are supported by this adapter.
It does not add Stories, private posts, albums, account cookies, or Instagram
sessions. Direct downloads and music recognition samples use the same fallback.

## When a Reel is rate limited

- The panel displays the direct and backup-media pauses separately, in seconds.
  These are shared Redis timers. An unavailable timer is not reported as zero.
  Zero is not proof of upstream availability. The public message suggests trying
  again in about an hour, independently of the internal throttle. No retry is
  scheduled. The English and Persian copy can be edited in the bot.
- On a direct rate limit or unavailable/exhausted backup, the bot reports the
  technical code and stage to the configured supergroup **Monitoring** topic.
  A direct wait or worker job number is included when available, never the
  submitted URL, raw error or Telegram user. A pending backup is not a failure.
  Notifications must be enabled and the group and topic set. There is no
  fallback to General or a private chat. A shared Redis slot limits reports
  to one attempt per 15 minutes per reason and stage. Alerts are best effort
  and never block the customer response.
- When a single Reel metadata lookup is throttled and public reuse is enabled,
  the bot can offer previously delivered Telegram documents for the same
  source identity and bot. The picker covers the standard 144p–4K video
  qualities (original and compatible MP4). It never lists files still being
  prepared, Telegram identifiers, local paths or another user's details.
- A selection belongs to one user and message. Normal membership, plan, size
  and quota checks apply. The selected reference is checked again inside
  admission. If it has expired or reuse was disabled, the button cannot
  enqueue a downloader, wait for a pending job or trigger a provider lookup.
  This fallback does not retain media or extend the reference lifetime.
- For a new Reel without a reusable file or configured backup, wait for the
  pause to expire and retry once. Do not clear the shared pause or loop retries.

## Request accounting and recovery

- PostgreSQL reservations happen before any trigger POST. A transaction lock
  enforces one global budget across API processes, workers, and restarts.
- Matching requests share the same snapshot. Polling does not trigger another
  job. Failed and uncertain trigger attempts still count against application
  caps; automatic network retries of trigger POSTs are prohibited.
- A lookup polls for about 20 seconds, with bounded HTTP timeouts. If still
  pending, the user is asked to resubmit after about 30 seconds; that submission
  resumes the same snapshot. An uncertain trigger with no snapshot is held for
  one hour before a new attempt may be reserved. This prevents immediate repeats
  but cannot provide vendor-level exactly-once billing.
- Ready results reuse the existing short metadata TTL (normally 120 seconds).
  Reading an old snapshot does not extend its signed-link lifetime. An expired
  result can require a new counted lookup.
  With Redis metadata retention disabled, the vendor snapshot ID remains reusable
  for 120 seconds; signed links are fetched again without another trigger POST.
- Rotating the API key does not reset daily/monthly usage. Restoring a database
  backup **disables this provider and invalidates saved snapshots** because a
  backup cannot know vendor calls made after it was created. Review account
  credit and usage before re-enabling it.
- Credits may be shared across Bright Data products, other installations and
  manual jobs. A request can have a different billable cost from one app counter.
  Vendor billing settings remain authoritative.

## Media handling and limits

The adapter verifies the returned post identity, accepts only HTTPS Instagram /
Facebook CDN media URLs, and sends the API bearer token only to the fixed Bright
Data API host. Quality comes from actual MP4 headers, not a guessed label. The
header probe follows at most three validated redirects per range, reads at most
2 MiB in total, has a time budget, and stores no file. An unsupported container,
missing byte-range support, unavailable media, or unexpected result is rejected.
Only the rendition actually supplied by the provider is shown; the adapter
cannot promise every quality.

Short-lived signed media metadata is held in the existing bounded Redis cache.
Durable reservations contain hashed source identities, snapshot IDs and status,
not media files or signed CDN URLs. Normal download files and recognition samples
continue through existing delivery/cancellation cleanup. A CDN HTTP 429 also
pauses backup media access; changing metadata sources cannot guarantee that the
CDN will serve the file. A successful vendor metadata response alone is not a
successful download.

## API contract and validation

Uses the documented asynchronous Reels dataset `gd_lyclm20il4r5helnj`:
`POST /datasets/v3/trigger`, `GET /datasets/v3/progress/{snapshot_id}`, and
`GET /datasets/v3/snapshot/{snapshot_id}?format=json`. Input is one canonical
public Reel URL. HTTP response bodies and secrets are never included in the
adapter's errors. Tests use synthetic responses and generated MP4s, not billable
vendor calls or messages to real Telegram users.

References:
- [Bright Data Instagram Reels](https://brightdata.com/products/web-scraper/instagram/reels)
- [Official API reference](https://github.com/brightdata/skills/blob/main/skills/scrape/references/web-scraper-api.md)
- [Official Reels sample fields](https://github.com/luminati-io/Instagram-Reels-dataset-samples)
