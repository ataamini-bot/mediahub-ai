"""Read-only, bounded stats for the latest download linked to each recognition.

No provider requests. Never return source URLs, raw errors, user IDs or titles.
"""
from datetime import datetime, timedelta, timezone

WINDOW_MINUTES = 60


def source_hosts():
    from app.services.music_download_backoff import YOUTUBE_HOSTS
    from app.services.music_source_catalog import SOURCES
    return {"youtube": YOUTUBE_HOSTS, **{
        source.key: source.media_hosts for source in SOURCES if source.media_hosts}}


def report_query(since, hosts):
    params = {"since": since}
    cases = []
    for index, (source, domains) in enumerate(sorted(hosts.items())):
        selectors = []
        params[f"source_{index}"] = source
        for n, domain in enumerate(domains):
            for scheme in ("http", "https"):
                key = f"host_{index}_{n}_{scheme}"
                params[key] = f"{scheme}://{domain.lower()}/%"
                selectors.append(f"lower(d.source_url) LIKE :{key}")
        if selectors:
            cases.append(f"WHEN ({' OR '.join(selectors)}) THEN :source_{index}")
    case = "CASE WHEN d.id IS NULL THEN 'no_job' " + " ".join(cases) + " ELSE 'other' END"
    query = f"""
        SELECT {case} AS source,
            COUNT(*) AS submitted,
            COUNT(*) FILTER (WHERE CAST(d.status AS TEXT) = 'COMPLETED') AS completed,
            COUNT(*) FILTER (WHERE CAST(d.status AS TEXT) = 'FAILED') AS failed,
            COUNT(*) FILTER (WHERE CAST(d.status AS TEXT) = 'COMPLETED'
                AND d.delivered_at IS NOT NULL) AS delivered,
            COUNT(*) FILTER (WHERE CAST(d.status AS TEXT) = 'COMPLETED'
                AND d.delivered_at IS NULL AND d.delivery_started_at IS NOT NULL) AS unconfirmed,
            COUNT(*) FILTER (WHERE CAST(d.status AS TEXT) = 'COMPLETED'
                AND d.delivered_at IS NULL AND d.delivery_started_at IS NULL) AS not_started,
            COUNT(*) FILTER (WHERE CAST(d.status AS TEXT) = 'FAILED'
                AND (lower(coalesce(d.error_message,'')) LIKE '%youtube_human_check%'
                OR lower(coalesce(d.error_message,'')) LIKE '%sign in to confirm you%not a bot%')) AS human_check,
            COUNT(*) FILTER (WHERE d.id IS NULL AND m.download_state = 'rejected') AS rejected
        FROM media_tool_requests m
        LEFT JOIN download_jobs d ON m.download_job_id = d.id
        WHERE m.kind = 'music' AND m.status = 'completed' AND m.created_at >= :since
        GROUP BY 1
    """
    return query, params


def summarize(rows, window_minutes=WINDOW_MINUTES):
    result = {"available": True, "window_minutes": window_minutes,
              "recognized_without_job": 0, "rejected_without_job": 0, "sources": {}}
    totals = {key: 0 for key in ("submitted", "completed", "failed", "delivered",
                               "unconfirmed", "not_started", "human_check")}
    for row in rows:
        source, submitted, completed, failed, delivered, unconfirmed, not_started, human_check, rejected = row
        if source == "no_job":
            result["recognized_without_job"] = int(submitted)
            result["rejected_without_job"] = int(rejected)
            continue
        item = dict(zip(totals, map(int, (submitted, completed, failed, delivered, unconfirmed, not_started, human_check))))
        for key in totals:
            totals[key] += item[key]
        item["success_percent"] = _percent(item["completed"], item["completed"] + item["failed"])
        result["sources"][source] = item
    totals["success_percent"] = _percent(totals["completed"], totals["completed"] + totals["failed"])
    totals["delivery_percent"] = _percent(totals["delivered"], totals["completed"])
    result["totals"] = totals
    return result


def _percent(n, d):
    return round(100*n/d, 1) if d else None


def collect(window_minutes=WINDOW_MINUTES):
    """Separate transaction so a metrics failure cannot break the health sample."""
    from sqlalchemy import text
    from app.db.worker_session import WorkerSessionLocal
    try:
        with WorkerSessionLocal() as db:
            db.execute(text("SET LOCAL statement_timeout = '2000ms'"))
            query, params = report_query(datetime.now(timezone.utc)-timedelta(minutes=window_minutes), source_hosts())
            return summarize(db.execute(text(query), params).all(), window_minutes)
    except Exception as exc:
        print(f"Music delivery metrics unavailable: {type(exc).__name__}")
        return {"available": False, "window_minutes": window_minutes}
