"""User-selected YouTube video backup. No provider traffic when disabled."""
from datetime import timedelta, timezone
import json
import logging
import re
import secrets
import shutil

from sqlalchemy import func, select

from app.db.worker_session import WorkerSessionLocal
from app.models.user import User, UserStatus
from app.services import tunelio_http as http
from app.services.source_capacity import storage
from app.services.tunelio_config import (
    CREATE, CREATE_COST, INFO, INFO_COST, LIFETIME, LOCK, TOTAL, Request, Settings,
    Unavailable, digest, ensure, room, runtime, usage,
)

log = logging.getLogger(__name__)
PREFIX = "mediahub:yt-backup:v1:"
FORMAT = "ytbackup:"
TICKET = re.compile(r"[a-f0-9]{32}")
DENIED = re.compile(
    r"private|unlisted|members?[- ]only|join this channel|subscription|purchase|premium|paid content|"
    r"age.restrict|confirm your age|mature|underage|consent|copyright|drm|region|country|geo.block|"
    r"not available in|deleted|removed|video unavailable|live stream|premiere|restricted mode|"
    r"requires authentication|login required|password|unsupported url|invalid url|403 forbidden|"
    r"age.verif|verify your age|members only|paywall|payment required|not public|access denied", re.I)
TRANSIENT = re.compile(
    r"temporar|timeout|timed out|connection (reset|refused|aborted)|network is unreachable|"
    r"http error (?:429|5\d\d)|no (?:video )?formats|requested format is not available|"
    r"unable to extract|player response|extractor error|signature extraction failed", re.I)


def eligible(source_url, problem):
    if not http.video_id(source_url):
        return False
    message = " ".join(str(problem).lower().replace("’", "'").split())
    if DENIED.search(message):
        return False
    # A provider-wide failure on an anonymous extractor is not evidence that
    # a video is public. Offer a separate user-authorized public API only.
    if "sign in" in message or "log in" in message:
        return bool(re.search(r"sign in to confirm you(?:'re| are) not a bot", message))
    return bool(TRANSIENT.search(message) or isinstance(problem, (TimeoutError, ConnectionError)))


def account(user_id):
    return digest(f"customer:{user_id}")


def offer(url, error, *, telegram_id=None, user_id=None):
    """Offer a short-lived, owner-bound button without sending any data upstream."""
    if not eligible(url, error) or not (telegram_id or user_id):
        return None
    try:
        with WorkerSessionLocal() as db:
            config, version, _ = runtime(db)
            who = User.id == user_id if user_id else User.telegram_id == telegram_id
            owner = db.scalar(select(User.id).where(who, User.status == UserStatus.ACTIVE))
            ensure(owner)
            actor = account(owner)
            video = http.video_id(url)
            now = db.scalar(select(func.clock_timestamp()))
            spent = db.execute(usage(now, actor)).one()
        with storage() as cache:
            ensure(not cache.exists(PREFIX + "cooldown"))
            index = PREFIX + "offer:" + digest(f"{version}:{actor}:{video}")
            current = cache.get(index)
            if current and cache.exists(PREFIX + current):
                return current
            ensure(room(config, spent, TOTAL))
            ticket = secrets.token_hex(16)
            # NX also coalesces simultaneous submissions of a short and long URL.
            if not cache.set(index, ticket, ex=LIFETIME, nx=True):
                return None
            cache.set(PREFIX + ticket, json.dumps(dict(actor=actor, video=video, version=version)),
                      ex=LIFETIME)
            return ticket
    except Exception:
        return None


def read_offer(cache, ticket, user_id):
    ensure(user_id and isinstance(ticket, str) and TICKET.fullmatch(ticket))
    raw = cache.get(PREFIX + ticket)
    ensure(raw)
    item = json.loads(raw)
    ensure(item["actor"] == account(user_id))
    return item


def _cooldown(cache, delay):
    cache.eval("""
if redis.call('TTL', KEYS[1]) < tonumber(ARGV[1]) then
  redis.call('SET', KEYS[1], '1', 'EX', ARGV[1])
end
return 1
""", 1, PREFIX + "cooldown", delay)


def _preflight(cache, key):
    """Pace a trial across API and worker. Each operation also checks the free balance."""
    ensure(not cache.exists(PREFIX + "cooldown"))
    label = PREFIX + digest("plan:" + key)
    if not cache.exists(label):
        count = cache.eval("""
local n = redis.call('INCR', KEYS[1])
if n == 1 then redis.call('EXPIRE', KEYS[1], 65) end
return n
""", 1, PREFIX + "trial")
        ensure(count <= 7)
    credits, paid = http.balance(key)
    if paid:
        cache.set(label, 1, ex=60)
    else:
        cache.delete(label)
    return credits


def reserve(cache, ticket, item, stage):
    """Serialize only the short ledger transaction, never an upstream call."""
    actor, version = item["actor"], item["version"]
    lookup = digest("ticket:" + ticket)
    with WorkerSessionLocal() as db:
        _, _, secret = runtime(db, version)
    key = Settings.decrypt_value(secret)
    ensure(isinstance(key, str) and key)
    key_ref = digest("account:" + key)
    remaining = _preflight(cache, key)
    with WorkerSessionLocal.begin() as db:
        db.execute(LOCK)
        config, _, current = runtime(db, version)
        ensure(current == secret)
        now = db.scalar(select(func.clock_timestamp()))
        spent = db.execute(usage(now, actor, key_ref)).one()
        if spent.ceiling is not None:
            remaining = min(remaining, spent.ceiling)
        previous = db.scalar(select(Request).where(Request.provider == INFO, Request.source_key == lookup))
        if stage == INFO:
            ensure(previous is None and room(config, spent, TOTAL))
            ensure(remaining >= config.reserve + spent.holds * CREATE_COST + TOTAL)
            cost, state = INFO_COST, "held"
        else:
            ensure(stage == CREATE and previous and previous.status == "held"
                   and previous.account_ref == actor and previous.snapshot_id == key_ref
                   and previous.created_at > now - timedelta(seconds=LIFETIME))
            # A menu opened yesterday does not reserve today's budget.
            opened = previous.created_at.astimezone(timezone.utc).date()
            today = now.astimezone(timezone.utc).date()
            ensure(room(config, spent, 0 if opened == today else CREATE_COST,
                        monthly_cost=0 if opened.replace(day=1) == today.replace(day=1) else CREATE_COST))
            ensure(remaining >= config.reserve + max(1, spent.holds) * CREATE_COST)
            previous.status = "claimed"
            cost, state = CREATE_COST, "started"
        db.add(Request(provider=stage, source_key=lookup, account_ref=actor,
                       snapshot_id=key_ref, credits_after=remaining - cost, status=state, created_at=now))
    return key


def _lookup(cache, ticket, item):
    if "media" not in item:
        ensure(cache.set(PREFIX + "lookup:" + ticket, "1", nx=True, ex=LIFETIME))
        key = reserve(cache, ticket, item, INFO)
        item["media"] = http.metadata(key, item["video"])
        # The offer expires on its original deadline. Do not revive an expired menu.
        ensure(cache.set(PREFIX + ticket, json.dumps(item), xx=True, keepttl=True))
    else:
        with WorkerSessionLocal() as db:
            runtime(db, item["version"])
    return item["media"]


def choices(ticket, entitlement):
    try:
        with storage() as cache:
            item = read_offer(cache, ticket, entitlement.user_id)
            try:
                media = _lookup(cache, ticket, item)
            except http.Cooldown as exc:
                _cooldown(cache, exc.seconds)
                raise
            maximum = min(http.MAX_BYTES, (entitlement.max_file_size_mb or 1900) * 1024**2)
            options = [{"height": int(label[:-1]), "size": row["size"]}
                       for label, row in media["choices"].items()
                       if http.size_ok(row["size"], maximum)
                       and (not entitlement.max_quality or int(label[:-1]) <= entitlement.max_quality)]
            ensure(options)
            return {"source_url": http.canonical(item["video"]), "title": media["title"],
                    "duration": media["duration"], "qualities": sorted(options, key=lambda x: -x["height"])}
    except Exception:
        log.info("YouTube backup menu unavailable")
        raise Unavailable() from None


def download(*, job_id, user_id, url, format_id, quality, directory, maximum, progress, check):
    """One claimed menu buys at most one link, even across double taps and Celery retries."""
    temp = directory / f"{job_id}.tunelio.part"
    final = directory / f"{job_id}.mp4"
    try:
        with storage() as cache:
            ticket = format_id.removeprefix(FORMAT)
            item = read_offer(cache, ticket, user_id)
            ensure(url == http.canonical(item["video"]) and quality in http.QUALITIES)
            media = item["media"]
            option = media["choices"][quality]
            maximum = min(maximum, http.MAX_BYTES)
            ensure(http.size_ok(option["size"], maximum))
            ensure(shutil.disk_usage(directory).free > (option["size"] or maximum) + 128 * 1024**2)
            check()
            try:
                key = reserve(cache, ticket, item, CREATE)
                cache.delete(PREFIX + ticket)
                check()
                http.fetch(key, item["video"], quality, temp, maximum, progress)
            except http.Cooldown as exc:
                _cooldown(cache, exc.seconds)
                raise
        check()
        http.verify(temp, media["duration"], quality)
        temp.replace(final)
        return final
    except Exception:
        # A control interruption is classified by the worker from current job state.
        raise Unavailable() from None
    finally:
        temp.unlink(missing_ok=True)
