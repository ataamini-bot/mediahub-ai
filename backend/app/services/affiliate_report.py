"""Partner performance is based on all referred buyers, not the commission ledger."""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import case, distinct, func, select

from app.models.affiliate import Commission, Referral
from app.models.payment import Payment, PaymentStatus
from app.models.payment_order import PaymentOrder

TEHRAN = ZoneInfo("Asia/Tehran")


def report_dates(period, start=None, end=None, now=None):
    today = (now or datetime.now(timezone.utc)).astimezone(TEHRAN).date()
    if period == "custom":
        if not start or not end or not date(1970, 1, 1) <= start <= end <= today:
            raise ValueError("Invalid date range")
        return start, end
    if start is not None or end is not None:
        raise ValueError("Dates require a custom range")
    if period == "all":
        return None, today
    days = {"today": 1, "7d": 7, "30d": 30}.get(period)
    if days is None:
        raise ValueError("Unknown report period")
    return today - timedelta(days=days - 1), today


async def performance(db, partner, start, end, *, daily=False):
    """The end date is inclusive. Roll up in SQL so exports scale with days, not users."""
    lower = datetime.combine(start, time.min, TEHRAN) if start else None
    upper = datetime.combine(end + timedelta(days=1), time.min, TEHRAN)
    totals, by_day = {}, {}
    scope = Referral.affiliate_id == partner.id

    async def aggregate(source, stamp, **metrics):
        # Use the same query for a summary and an export. Distinct buyer counts
        # for the whole interval must NOT be the sum of daily distinct counts.
        day = func.date(func.timezone(TEHRAN.key, stamp))
        query = source.add_columns(*(expr.label(key) for key, expr in metrics.items())).where(stamp < upper)
        if lower is not None:
            query = query.where(stamp >= lower)
        if daily:
            query = query.add_columns(day.label("day")).group_by(func.rollup(day))
        for row in (await db.execute(query)).mappings():
            target = totals if row.get("day") is None else by_day.setdefault(row["day"], {})
            for key in metrics:
                target[key] = row[key] or 0

    await aggregate(select().select_from(Referral).where(scope), Referral.created_at,
                    joins=func.count())

    o = PaymentOrder
    order_time = case((o.status == "cancelled", o.updated_at), else_=o.created_at)
    orders = (select().select_from(o).join(Referral, Referral.user_id == o.user_id)
              .where(scope, o.status.in_(("open", "cancelled"))))
    await aggregate(orders, order_time, cancelled=func.count().filter(o.status == "cancelled"),
                    open_orders=func.count().filter(o.status == "open"))

    # Rank BEFORE applying the lower bound. Payment IDs break timestamp ties;
    # neither rejected receipts nor pending payments consume an approval number.
    event_time = func.coalesce(Payment.reviewed_at, Payment.created_at)
    events = (select(Payment.id, Payment.user_id, Payment.status, Payment.payment_method,
                     Payment.subscription_change_type, Payment.amount, event_time.label("at"),
                     Referral.created_at.label("joined"),
                     func.row_number().over(partition_by=(Payment.user_id, Payment.status),
                                            order_by=(event_time, Payment.id)).label("ordinal"))
              .join(Referral, Referral.user_id == Payment.user_id)
              .where(scope, event_time < upper).subquery())
    p = events.c
    payments = (select().select_from(events).outerjoin(Commission, (Commission.payment_id == p.id)
              & (Commission.affiliate_id == partner.id)))
    approved = p.status == PaymentStatus.APPROVED
    renewal = p.subscription_change_type == "renewal"
    cohort = (p.joined < upper) & (p.joined >= lower) if lower is not None else p.joined < upper
    metrics = {
        "approved": func.count().filter(approved),
        "rejected": func.count().filter(p.status == PaymentStatus.REJECTED),
        "pending": func.count().filter(p.status == PaymentStatus.PENDING),
        "buyers": func.count(distinct(p.user_id)).filter(approved),
        "converted": func.count(distinct(p.user_id)).filter(approved & cohort),
        "first": func.count().filter(approved & (p.ordinal == 1)),
        "renewals": func.count().filter(approved & renewal),
        "upgrades": func.count().filter(approved & (p.subscription_change_type == "upgrade")),
        "commissioned": func.count(Commission.payment_id).filter(approved),
    }
    usdt = p.payment_method.in_(("usdt", "credit_usdt"))
    credit = p.payment_method.in_(("credit_irt", "credit_usdt"))
    for unit, currency in (("irt", ~usdt), ("usdt", usdt)):
        paid = approved & currency
        metrics.update({
            f"sales_{unit}": func.sum(p.amount).filter(paid),
            f"credit_{unit}": func.sum(p.amount).filter(paid & credit),
            f"renewal_{unit}": func.sum(p.amount).filter(paid & renewal),
            f"commission_{unit}": func.sum(Commission.amount).filter(paid),
        })
    await aggregate(payments, p.at, **metrics)

    def complete(data):
        result = {key: data.get(key, 0) for key in totals}
        result["repeat"] = result["approved"] - result["first"]
        result["uncommissioned"] = result["approved"] - result["commissioned"]
        for unit in ("irt", "usdt"):
            result[f"after_{unit}"] = result[f"sales_{unit}"] - result[f"commission_{unit}"]
        return {key: str(value) if isinstance(value, Decimal) else value for key, value in result.items()}

    summary = complete(totals)
    summary["conversion_pct"] = (str((Decimal(totals["converted"]) * 100 / totals["joins"])
                                     .quantize(Decimal("0.01"))) if totals["joins"] else None)
    return {"id": partner.id, "name": partner.name, "start": start, "end": end, "timezone": TEHRAN.key,
            "totals": summary, "daily": [{"date": d, **complete(by_day[d])} for d in sorted(by_day)]}
