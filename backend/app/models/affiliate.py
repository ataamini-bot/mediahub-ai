"""Partner terms, permanent first-touch attribution and amounts earned per payment."""
import secrets
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (BigInteger, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint,
                        Numeric, String, UniqueConstraint, func, true)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin


class Affiliate(Base, TimestampMixin):
    __tablename__ = "affiliates"
    __table_args__ = (
        CheckConstraint("rate_bps BETWEEN 1 AND 10000", name="ck_affiliate_rate"),
        CheckConstraint("purchase_limit IS NULL OR purchase_limit >= 1", name="ck_affiliate_limit"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    name: Mapped[str] = mapped_column(String(60))
    code: Mapped[str] = mapped_column(String(16), unique=True, default=lambda: secrets.token_urlsafe(12))
    rate_bps: Mapped[int]
    purchase_limit: Mapped[int | None]
    active: Mapped[bool] = mapped_column(server_default=true())
    version: Mapped[int] = mapped_column(server_default="1")


class Referral(Base):
    __tablename__ = "affiliate_referrals"
    __table_args__ = (UniqueConstraint("user_id", "affiliate_id", name="uq_affiliate_referral_pair"),)

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), primary_key=True,
                                         autoincrement=False)
    affiliate_id: Mapped[int] = mapped_column(ForeignKey("affiliates.id", ondelete="RESTRICT"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Commission(Base):
    __tablename__ = "affiliate_commissions"
    __table_args__ = (
        ForeignKeyConstraint(["user_id", "affiliate_id"],
                             ["affiliate_referrals.user_id", "affiliate_referrals.affiliate_id"],
                             ondelete="RESTRICT"),
        UniqueConstraint("user_id", "purchase_no", name="uq_affiliate_buyer_purchase"),
        CheckConstraint("purchase_no >= 1 AND (purchase_limit IS NULL OR purchase_no <= purchase_limit)",
                        name="ck_affiliate_ordinal"),
        CheckConstraint("rate_bps BETWEEN 1 AND 10000 AND amount > 0 AND amount <= paid_amount",
                        name="ck_affiliate_commission"),
        CheckConstraint("currency IN ('IRT','USDT')", name="ck_affiliate_currency"),
    )

    payment_id: Mapped[int] = mapped_column(ForeignKey("payments.id", ondelete="RESTRICT"), primary_key=True,
                                            autoincrement=False)
    user_id: Mapped[int]
    affiliate_id: Mapped[int] = mapped_column(index=True)
    purchase_no: Mapped[int]
    rate_bps: Mapped[int]
    purchase_limit: Mapped[int | None]
    paid_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    currency: Mapped[str] = mapped_column(String(4))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AffiliateSettlement(Base):
    """Manual acknowledgement of an external payout. Never initiates a transfer."""
    __tablename__ = "affiliate_settlements"
    __table_args__ = (
        CheckConstraint("amount > 0 AND currency IN ('IRT','USDT')", name="ck_affiliate_settlement"),
        UniqueConstraint("affiliate_id", "currency", "earned_to_date", name="uq_affiliate_settlement"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    affiliate_id: Mapped[int] = mapped_column(ForeignKey("affiliates.id", ondelete="RESTRICT"), index=True)
    actor_telegram_id: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(4))
    amount: Mapped[Decimal] = mapped_column(Numeric(28, 4))
    earned_to_date: Mapped[Decimal] = mapped_column(Numeric(28, 4))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
