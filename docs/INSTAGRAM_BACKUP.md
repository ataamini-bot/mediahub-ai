# Optional Instagram Reels backup

Bright Data can resolve a public Reel when direct anonymous Instagram metadata
receives HTTP 429 or the shared Instagram cooldown is active. It is **disabled by
default**. This integration is a candidate until a real account and a complete
download have been tested on the deployment server. Application health checks
do not test vendor access, account credits, signed media links, or latency.

## Configure in the bot

1. Use only independently authorized accounts with access to the
   [Bright Data public Reels scraper](https://brightdata.com/products/web-scraper/instagram/reels).
   Check the provider's terms for your use case. Multiple keys on one account
   share its allowance and must not be used as independent sources.
2. Use a key that can start Reels jobs and read free credits (`billing.read`).
   A billing-only key is not enough. Never paste secrets into support, shell
   history, logs or Git. Read-access errors cause that account to be skipped.
3. In the bot's private chat, send `/igbackup` or open **Admin → Settings →
   Instagram backup**. Both require `settings.manage`. Viewing settings never
   makes a vendor call. The original key remains account 1 after the upgrade.
4. Save the first key. Under **Manage accounts**, add up to five accounts
   total. Select an account to move it to first place, replace its key, or
   confirm its removal. New slots start at the end of the list. Saving a key
   does not switch on a disabled backup. When enabled, changes take effect
   immediately. Removing the last account switches it off. Keys are encrypted
   with `DATA_ENCRYPTION_KEY`, never displayed or stored in audit records or
   conversational state. Telegram deletion of the key message is best effort.
5. Press **Check account credits** to query free balances. This is a read-only
   check, not a scraper test. Verify available credit, then set low test caps
   (e.g. 5/day and 30/month) and explicitly enable. UTC caps across **all**
   accounts default to 30/day and 500/month (max 500/day, 5,000/month).
6. Submit a public Reel once while direct access is limited. Check the displayed
   quality, receive the entire file and verify playback before increasing caps.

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

## Account selection and balance checks

- **مدیریت حساب‌ها** changes account order; **بررسی اعتبار حساب‌ها** queries
  [free tier balances](https://docs.brightdata.com/api-reference/account-management-api/Get_free_tier_credits).
  The bot reports the provider's remaining credits separately from the
  conservative allowance excluding five reserved credits. Both are credit
  counts, not guaranteed downloads. The local daily/monthly caps still apply.
- Before a fresh trigger, read the free tier for each account in priority
  order until one qualifies. Only denials are cached: five minutes for low
  credit, 30 seconds for an unavailable check. The next UTC month bypasses
  these pauses. The manual balance button always performs a fresh read. A disabled free tier, bad key, unreadable balance,
  or insufficient credit excludes that account. The same key cannot be added
  twice. The API does not identify accounts sharing a balance. Only register
  one key per independent account. No automatic account creation or recharge.
- A per-key monthly ceiling decreases with each new reservation, even when
  upstream billing lags. This conservative limit resets at the UTC month
  boundary. A previously skipped account becomes eligible automatically when
  the fresh balance and local budget permit it. The provider reports rounded
  credits. External usage, account changes, concurrent consumption elsewhere,
  or a different provider billing unit can still incur charges:
  [billing behavior](https://docs.brightdata.com/general/account/billing-and-pricing/free-tier).
  Do not rely on an empty prepaid wallet as a spending cap.
- On actual backup use, low (100 or fewer) or unusable credit reports are
  queued briefly for the Monitoring topic. Alerts are best effort and identical
  reports are suppressed for six hours. No keys or links are included.
- Polls stay with the original key, even after reordering accounts. Removing
  or replacing a key while a request is pending can make it unavailable.
  The bot does not retry POSTs on another account. Returning to an older
  application removes the credit checks: switch off backup before rollback.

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
