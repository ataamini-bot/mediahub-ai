"""Referrals are assigned only by registration; awards share the payment transaction."""
import re
from decimal import Decimal, ROUND_DOWN

from sqlalchemy import func, select

from app.models.affiliate import Affiliate, AffiliateSettlement, Commission, Referral
from app.models.payment import Payment, PaymentStatus
from app.services.audit import AuditService


async def attribute_new_user(db, user, code):
    if not code or not re.fullmatch(r"[a-zA-Z0-9_-]{16}", code):
        return
    partner_id = await db.scalar(select(Affiliate.id).where(
        Affiliate.code == code, Affiliate.active.is_(True),
        Affiliate.telegram_id != user.telegram_id,
    ).with_for_update(read=True))
    if partner_id is not None:
        db.add(Referral(user_id=user.id, affiliate_id=partner_id))


def commission_amount(amount, rate_bps, currency):
    unit = Decimal("0.0001") if currency == "USDT" else Decimal("1")
    return (Decimal(amount) * rate_bps / 10000).quantize(unit, rounding=ROUND_DOWN)


async def accrue(db, payment):
    # Both payment flows already hold the buyer lock. Shared partner locks allow
    # unrelated buyers to purchase concurrently but serialize edits/settlements.
    if payment.status != PaymentStatus.APPROVED:
        return
    partner = await db.scalar(select(Affiliate).join(Referral, Referral.affiliate_id == Affiliate.id)
        .where(Referral.user_id == payment.user_id, Affiliate.active.is_(True))
        .with_for_update(read=True, of=Affiliate).execution_options(populate_existing=True))
    if partner is None:
        return
    # Count purchases, not rewards: changing terms or pausing must never reset a buyer's ordinal.
    previous = await db.scalar(select(func.count(Payment.id)).where(
        Payment.user_id == payment.user_id, Payment.status == PaymentStatus.APPROVED,
        Payment.id != payment.id))
    ordinal = previous + 1
    if partner.purchase_limit is not None and ordinal > partner.purchase_limit:
        return
    currency = "USDT" if payment.payment_method in ("usdt", "credit_usdt") else "IRT"
    amount = commission_amount(payment.amount, partner.rate_bps, currency)
    if amount > 0:
        db.add(Commission(payment_id=payment.id, affiliate_id=partner.id, user_id=payment.user_id,
            purchase_no=ordinal, rate_bps=partner.rate_bps, purchase_limit=partner.purchase_limit,
            currency=currency, paid_amount=payment.amount, amount=amount))


class AffiliateConflict(Exception):
    pass


def terms(partner):
    return {key: getattr(partner, key) for key in
            ("id", "telegram_id", "name", "code", "active", "rate_bps", "purchase_limit", "version")}


class AffiliateService:
    def __init__(self, db):
        self.db = db

    async def get(self, partner_id, *, lock=False):
        stmt = select(Affiliate).where(Affiliate.id == partner_id)
        if lock:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        partner = await self.db.scalar(stmt)
        if partner is None:
            raise LookupError("affiliate_missing")
        return partner

    async def listing(self, page):
        rows = (await self.db.scalars(select(Affiliate).order_by(Affiliate.id.desc())
                                      .limit(7).offset((page-1)*6))).all()
        return {"items": [terms(p) for p in rows[:6]], "more": len(rows) > 6}

    async def save(self, data, partner_id=None):
        if partner_id is None:
            if data.expected_version != 0:
                raise AffiliateConflict("stale")
            partner = Affiliate(telegram_id=data.telegram_id)
            before = None
            self.db.add(partner)
        else:
            partner = await self.get(partner_id, lock=True)
            if partner.version != data.expected_version or partner.telegram_id != data.telegram_id:
                raise AffiliateConflict("stale")
            before = terms(partner)
            partner.version += 1
        partner.name = data.name
        partner.rate_bps = data.rate_bps
        partner.purchase_limit = data.purchase_limit
        partner.active = data.active
        await self.db.flush()
        AuditService(self.db).record(action="affiliate.updated" if before else "affiliate.created",
            actor_telegram_id=data.actor_telegram_id, target_type="affiliate", target_id=partner.id,
            details={"before": before, "after": terms(partner)})
        return terms(partner)

    async def totals(self, partner_id):
        # Aggregate each ledger separately so joining settlements cannot multiply commissions.
        earned = (select(Commission.currency.label("currency"), func.count().label("orders"),
            func.sum(Commission.paid_amount).label("sales"), func.sum(Commission.amount).label("earned"))
            .where(Commission.affiliate_id == partner_id).group_by(Commission.currency).subquery())
        settled = (select(AffiliateSettlement.currency.label("currency"),
            func.sum(AffiliateSettlement.amount).label("paid"))
            .where(AffiliateSettlement.affiliate_id == partner_id)
            .group_by(AffiliateSettlement.currency).subquery())
        rows = await self.db.execute(select(earned, func.coalesce(settled.c.paid, 0).label("paid"))
            .outerjoin(settled, earned.c.currency == settled.c.currency).order_by(earned.c.currency))
        return {r.currency: {"orders": r.orders, "sales": str(r.sales), "earned": str(r.earned),
                             "paid": str(r.paid), "due": str(r.earned - r.paid)} for r in rows}

    async def detail(self, partner_id):
        partner = await self.get(partner_id)
        referrals = await self.db.scalar(select(func.count()).select_from(Referral)
            .where(Referral.affiliate_id == partner_id))
        recent = (await self.db.scalars(select(Commission).where(Commission.affiliate_id == partner_id)
            .order_by(Commission.created_at.desc(), Commission.payment_id.desc()).limit(5))).all()
        latest = (await self.db.scalars(select(AffiliateSettlement)
            .where(AffiliateSettlement.affiliate_id == partner_id)
            .order_by(AffiliateSettlement.id.desc()).limit(3))).all()
        return {**terms(partner), "referrals": referrals, "totals": await self.totals(partner_id),
                "recent": [{"payment_id": c.payment_id, "purchase_no": c.purchase_no,
                            "currency": c.currency, "amount": str(c.amount), "rate_bps": c.rate_bps,
                            "time": c.created_at.isoformat()} for c in recent],
                "settlements": [{"id": s.id, "amount": str(s.amount), "currency": s.currency,
                                 "time": s.created_at.isoformat()} for s in latest]}

    async def settle(self, partner_id, data):
        await self.get(partner_id, lock=True)
        totals = (await self.totals(partner_id)).get(data.currency)
        if (not totals or Decimal(totals["paid"]) != data.previous_paid
                or data.earned_to_date > Decimal(totals["earned"])
                or data.earned_to_date <= data.previous_paid):
            raise AffiliateConflict("stale")
        # New commissions that arrived AFTER preview remain outstanding.
        amount = data.earned_to_date - data.previous_paid
        entry = AffiliateSettlement(affiliate_id=partner_id, actor_telegram_id=data.actor_telegram_id,
            currency=data.currency, amount=amount, earned_to_date=data.earned_to_date)
        self.db.add(entry)
        await self.db.flush()
        AuditService(self.db).record(action="affiliate.settled", actor_telegram_id=data.actor_telegram_id,
            target_type="affiliate", target_id=partner_id,
            details={"id": entry.id, "currency": entry.currency, "amount": str(amount)})
        return {"id": entry.id, "amount": str(amount), "currency": entry.currency}
