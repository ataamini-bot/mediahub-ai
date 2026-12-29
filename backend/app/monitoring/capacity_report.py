"""Read-only admission/queue monitoring, independent of media and provider calls."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import time

from sqlalchemy import and_, func, or_, select, text

from app.db.worker_session import WorkerSessionLocal
from app.models.download_job import DownloadJob, DownloadJobStatus as D
from app.models.media_tool import MediaToolRequest
from app.services.download_capacity import ACTIVE
from app.services.media_tools import music_queue_capacity
from app.services.music_recognition_cache import stats
from app.services.music_delivery_metrics import collect as music_delivery_metrics
from app.services.media_spam import stats as spam_stats
from app.services.disk_guard import status as disk_status, MIB
from app.services.job_recovery import stats as recovery_stats
from app.services.recognition_access import _keys, outage_key
from app.services.source_capacity import configuration, storage
from app.services.admin_notifications import send_admin_notification
from app.monitoring.resources import queue_depths
from app.workers.download_autoscale import read_snapshot as download_pool_status

SAMPLE_SECONDS = 60
RETRY_SECONDS = 300
REPORT_WINDOW_MINUTES = 60


def _age(now, value):
    return max(0, round((now-value).total_seconds())) if value else 0


def _cohort(db, model, failed, completed, now, alert_minutes, extra=()):
    """Counts of requests CREATED in the rolling windows, not delivery totals."""
    recent = now - timedelta(minutes=REPORT_WINDOW_MINUTES)
    alert = now - timedelta(minutes=alert_minutes)
    start = min(recent, alert)
    rows = db.execute(select(
        func.count().filter(model.created_at >= recent),
        func.count().filter(model.created_at >= recent, model.status == completed),
        func.count().filter(model.created_at >= recent, model.status.in_(failed)),
        func.count().filter(model.created_at >= alert, model.status == completed),
        func.count().filter(model.created_at >= alert, model.status.in_(failed)),
    ).where(model.created_at >= start, *extra)).one()
    total, success, failures, alert_success, alert_fail = map(int, rows)
    samples = alert_success + alert_fail
    return {"submitted": total, "completed": success, "failed": failures,
            "error_samples": samples, "error_percent": round(100*alert_fail/samples, 1) if samples else 0}


def collect_capacity(thresholds):
    now = datetime.now(timezone.utc)
    cfg = configuration()
    with WorkerSessionLocal() as db:
        # Never let a historic-table scan stall the existing monitor.
        db.execute(text("SET LOCAL statement_timeout = '2000ms'"))
        # Include legacy active media-tool rows in the shared admission count.
        music_only = MediaToolRequest.kind == "music"
        shared_media_active, music_active, music_pending, oldest_music = db.execute(select(
            func.count(), func.count().filter(music_only),
            func.count().filter(music_only, MediaToolRequest.status == "pending"),
            func.min(MediaToolRequest.created_at).filter(music_only, MediaToolRequest.status == "pending"),
        ).where(MediaToolRequest.status.in_(("pending", "processing")))).one()
        download_active, download_pending, oldest_download = db.execute(select(
            func.count(), func.count().filter(DownloadJob.status == D.PENDING),
            func.min(DownloadJob.created_at).filter(DownloadJob.status == D.PENDING),
        ).where(or_(DownloadJob.status.in_(ACTIVE),
            and_(DownloadJob.status == D.COMPLETED, DownloadJob.delivered_at.is_(None),
                 DownloadJob.files_removed_at.is_(None))))).one()
        music = _cohort(db, MediaToolRequest, ("failed", "uncertain"), "completed", now,
                        thresholds["download_error_window_minutes"], (MediaToolRequest.kind == "music",))
        downloads = _cohort(db, DownloadJob, (D.FAILED,), D.COMPLETED, now, thresholds["download_error_window_minutes"])
        # Stable error categories only; no source URLs, tokens, user IDs or raw errors.
        since = now-timedelta(minutes=REPORT_WINDOW_MINUTES)
        interrupted = db.scalar(select(func.count()).where(DownloadJob.status == D.FAILED, DownloadJob.error_message == "worker_interrupted", DownloadJob.updated_at >= since))
        errors = dict(db.execute(select(MediaToolRequest.error_code, func.count()).where(
            MediaToolRequest.kind == "music", MediaToolRequest.created_at >= since,
            MediaToolRequest.error_code.in_(("provider_rate_limited", "provider_queue_busy", "provider_temporarily_unavailable",
                                            "link_unavailable", "link_source_verification", "link_source_denied",
                                            "link_source_rate_limited", "link_source_no_audio", "link_source_missing",
                                            "music_sample_silent", "music_not_found", "tool_failed", "provider_uncertain", "queue_expired"))
        ).group_by(MediaToolRequest.error_code)).all())
    music.update(active=int(music_active), pending=int(music_pending), oldest_wait_seconds=_age(now, oldest_music),
                 limit=music_queue_capacity(cfg["downloads.queue_limit"], cfg["downloads.music_queue_limit"]))
    downloads.update(active=int(download_active), pending=int(download_pending), oldest_wait_seconds=_age(now, oldest_download))
    with storage() as client:
        cooldown = max(0, client.ttl(_keys("shazamio")[1]))
        outages = {provider: max(0, client.ttl(outage_key(provider))) for provider in ("shazamio", "audd")}
    return {"observed_at": now.isoformat(), "window_minutes": REPORT_WINDOW_MINUTES,
            "music": music, "downloads": downloads, "music_delivery": music_delivery_metrics(), "music_errors": errors, "interrupted_downloads": int(interrupted or 0), "recovery_utc_today": recovery_stats(),
            "shared_active": int(shared_media_active+download_active), "shared_limit": cfg["downloads.queue_limit"],
            "broker": queue_depths(), "cache_utc_today": stats(), "anti_spam_utc_today": spam_stats(), "disk_guard": disk_status(), "download_pool": download_pool_status(), "shazam_cooldown_seconds": cooldown, "provider_outage_seconds": outages}


def checks(capacity, thresholds):
    m, d = capacity["music"], capacity["downloads"]
    limit = thresholds["capacity_queue_percent"]
    wait = thresholds["capacity_wait_seconds"]
    outages = capacity.get("provider_outage_seconds", {})
    return {
        "recognition_outage": (any(v > 0 for v in outages.values()), "اختلال سرویس تشخیص: " + " | ".join(f"{p}: {v} ثانیه" for p, v in outages.items())),
        "music_queue": (100*m["active"] >= limit*m["limit"], f"صف موزیک‌یاب: {m['active']}/{m['limit']}"),
        "shared_queue": (100*capacity["shared_active"] >= limit*capacity["shared_limit"],
                         f"صف مشترک: {capacity['shared_active']}/{capacity['shared_limit']}"),
        "music_wait": (m["oldest_wait_seconds"] >= wait, f"قدیمی‌ترین انتظار موزیک‌یاب: {m['oldest_wait_seconds']} ثانیه"),
        "download_wait": (d["oldest_wait_seconds"] >= wait, f"قدیمی‌ترین انتظار دانلود: {d['oldest_wait_seconds']} ثانیه"),
        "music_errors": (m["error_samples"] >= 5 and m["error_percent"] >= thresholds["capacity_music_error_percent"],
                         f"خطای موزیک‌یاب: {m['error_percent']}٪ از {m['error_samples']} نتیجه در بازه {thresholds['download_error_window_minutes']} دقیقه"),
        "shazam": (capacity["shazam_cooldown_seconds"] > 0, f"توقف موقت Shazam: {capacity['shazam_cooldown_seconds']} ثانیه"),
    }


def format_report(states, metrics, capacity):
    lines = ["📊 MediaHub AI — گزارش ظرفیت و سلامت", "",
             "سرویس‌ها: " + " | ".join(f"{name} {'✅' if ok else '❌'}" for name, ok in sorted(states.items()))]
    for name in ("cpu", "ram", "disk"):
        value = (metrics.get(name) or {}).get("value")
        lines.append(f"{name.upper()}: {value}٪" if isinstance(value, (int, float)) else f"{name.upper()}: نامشخص")
    if capacity is None:
        return "\n".join(lines + ["", "اطلاعات ظرفیت در دسترس نیست؛ PostgreSQL و Redis بررسی شوند."])
    lines += ["", f"درخواست‌های ثبت‌شده در {capacity['window_minutes']} دقیقه اخیر (وضعیت فعلی):"]
    for key, label in (("music", "🎵 موزیک‌یاب"), ("downloads", "⬇️ دانلود")):
        row = capacity[key]
        lines += [f"{label}: ثبت {row['submitted']} | موفق {row['completed']} | ناموفق {row['failed']}",
                  f"فعال {row['active']} | منتظر {row['pending']} | قدیمی‌ترین انتظار {row['oldest_wait_seconds']} ثانیه"]
    cache = capacity["cache_utc_today"]
    lines += ["", f"صف مشترک: {capacity['shared_active']}/{capacity['shared_limit']}",
              f"صف موزیک‌یاب: {capacity['music']['active']}/{capacity['music']['limit']}",
              "Redis/Celery: " + " | ".join(f"{k}: {v}" for k,v in capacity["broker"].items()),
              f"توقف موقت Shazam: {capacity['shazam_cooldown_seconds']} ثانیه"]
    outages = capacity.get("provider_outage_seconds")
    if outages is not None:
        lines.append("توقف حفاظتی تشخیص: " + " | ".join(f"{p}: {v} ثانیه" for p, v in outages.items()))
    if cache.get("available") is False:
        lines.append("کش: نامشخص")
    else:
        lines.append(f"کش (UTC امروز): رکورد {cache.get('entries',0)} | تشخیص {cache.get('recognition_attempt',0)} | hit {cache.get('identity_hit',0)+cache.get('link_hit',0)}")
    disk = capacity.get("disk_guard")
    if disk is not None:
        if disk.get("available"):
            lines.append(f"فضای آزاد دیسک: {disk['free_bytes']//MIB} MiB | ذخیره حفاظتی: {disk['reserve_bytes']//MIB} MiB | پذیرش فایل جدید: {'فعال' if disk['accepting'] else 'متوقف'}")
        else:
            lines.append("محافظ دیسک: وضعیت نامشخص؛ پذیرش متوقف")
    pool = capacity.get("download_pool")
    if pool is not None:
        if pool.get("available"):
            lines.append(f"پردازشگر دانلود: {pool['current']}/{pool['maximum']} | RAM آزاد: {pool['available_memory_mib']} MiB | وضعیت: {pool['reason']}")
        else:
            lines.append("پردازشگر دانلود: وضعیت Autoscale نامشخص")
    spam = capacity.get("anti_spam_utc_today")
    if spam is not None:
        if spam.get("available") is False:
            lines.append("ضداسپم: نامشخص")
        else:
            lines.append(f"ضداسپم (UTC امروز؛ درخواست ردشده): لینک {spam.get('metadata',0)} | دانلود {spam.get('download',0)} | موزیک {spam.get('music',0)}")
    recovery = capacity.get("recovery_utc_today")
    if recovery is not None:
        if recovery.get("available") is False:
            lines.append("بازیابی صف: نامشخص")
        else:
            lines.append(f"بازیابی صف (UTC امروز): دانلود {recovery.get('downloads_republished',0)} | موزیک {recovery.get('music_republished',0)}")
        lines.append(f"دانلودهای متوقف‌شده بر اثر قطع پردازش (۶۰ دقیقه): {capacity.get('interrupted_downloads',0)}")
    delivery = capacity.get("music_delivery")
    if delivery and delivery.get("available"):
        total = delivery["totals"]
        percent = total["success_percent"]
        rate = f"{percent}٪" if percent is not None else "بدون نمونه"
        lines += ["", f"🎵 فایل کامل آهنگ ({delivery['window_minutes']} دقیقه؛ آخرین Job هر درخواست):",
                  f"دانلود موفق {total['completed']} | ناموفق {total['failed']} | تحویل {total['delivered']} | نرخ دانلود {rate}",
                  f"ارسال تأییدنشده {total['unconfirmed']} | ارسال آغازنشده {total['not_started']} | بدون Job {delivery['recognized_without_job']} (ردشده {delivery['rejected_without_job']})",
                  f"خطای HUMAN_CHECK: {total['human_check']}"]
        sources = sorted(delivery["sources"].items(), key=lambda item: (-item[1]["submitted"], item[0]))
        for source, row in sources[:5]:
            lines.append(f"{source}: موفق {row['completed']} | ناموفق {row['failed']} | تحویل {row['delivered']}")
        if len(sources) > 5:
            lines.append(f"{len(sources)-5} منبع دیگر در music_capacity_status")
    elif delivery:
        lines.append("آمار تحویل فایل موزیک‌یاب: نامشخص")
    if capacity["music_errors"]:
        lines.append("خطاهای ثبت‌شده موزیک‌یاب: " + " | ".join(f"{k}: {v}" for k,v in sorted(capacity["music_errors"].items())))
    return "\n".join(lines)


class CapacityReporter:
    """One existing monitor process; persistent report/alert state, no extra daemon."""
    def __init__(self, path=None):
        self.path = Path(path or os.getenv("CAPACITY_MONITOR_STATE_PATH", "/app/monitor-data/capacity.json"))
        self.last_sent = 0
        self.alerts = {}
        self.streaks = {}
        self.last_sample = self.last_report_attempt = None
        self.alert_attempts = {}
        self.capacity = None
        try:
            state = json.loads(self.path.read_text())
            self.last_sent = min(time.time(), max(0, float(state.get("last_sent", 0))))
            self.alerts = {k: v for k,v in state.get("alerts", {}).items() if isinstance(v,bool)}
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def _save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix(".tmp")
            temp.write_text(json.dumps({"last_sent": self.last_sent, "alerts": self.alerts}))
            temp.chmod(0o600)
            temp.replace(self.path)
        except OSError:
            pass

    @staticmethod
    def _send(routes, message, silent):
        # Never fall back to the general group or a different Topic.
        if not routes.get("enabled") or not routes.get("chat_id") or not (routes.get("topics") or {}).get("monitoring"):
            return False
        return send_admin_notification("monitoring", message, silent=silent, routes_override=routes)

    def tick(self, states, metrics, thresholds, routes, *, redis_healthy, postgres_healthy):
        monotonic = time.monotonic()
        now = time.time()
        if not redis_healthy or not postgres_healthy:
            self.capacity = None
            self.last_sample = None
            self.streaks.clear()
        elif self.last_sample is None or monotonic-self.last_sample >= SAMPLE_SECONDS:
            self.last_sample = monotonic
            try:
                self.capacity = collect_capacity(thresholds)
            except Exception as exc:
                self.capacity = None
                self.streaks.clear()
                print(f"Capacity sample unavailable: {type(exc).__name__}")
            if self.capacity is not None:
                changes = {}
                for key,(bad,description) in checks(self.capacity, thresholds).items():
                    previous,n = self.streaks.get(key, (None,0))
                    self.streaks[key] = (bad, min(2,n+1) if previous == bad else 1)
                    # Shazam cooldown can be short: alert on the first observation.
                    if (self.streaks[key][1] >= 2 or (key in {"shazam", "recognition_outage"} and bad)) and self.alerts.get(key,False) != bad:
                        changes[key] = (bad,description)
                changes = {key: item for key, item in changes.items()
                           if key not in self.alert_attempts or monotonic-self.alert_attempts[key] >= RETRY_SECONDS}
                if changes:
                    self.alert_attempts.update({key:monotonic for key in changes})
                    message = "📊 MediaHub AI — تغییر وضعیت ظرفیت\n" + "\n".join(
                        ("⚠️ " if bad else "🟢 بازیابی: ")+description for bad,description in changes.values())
                    if self._send(routes,message,False):
                        self.alerts.update({key:bad for key,(bad,_) in changes.items()})
                        for key in changes:
                            self.alert_attempts.pop(key, None)
                        self._save()
        every = thresholds["capacity_report_minutes"]
        if every and now-self.last_sent >= every*60 and (self.last_report_attempt is None or monotonic-self.last_report_attempt >= RETRY_SECONDS):
            self.last_report_attempt = monotonic
            if self._send(routes,format_report(states,metrics,self.capacity),True):
                self.last_sent = now
                self.last_report_attempt = None
                self._save()
        return self.capacity
