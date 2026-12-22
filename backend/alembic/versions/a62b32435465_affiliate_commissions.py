"""Affiliate terms, attribution, commissions and manual settlement records."""
from alembic import op
import sqlalchemy as sa

revision = "a62b32435465"
down_revision = "f51a21324354"
branch_labels = depends_on = None


def timestamp(name="created_at"):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def partner():
    return sa.Column("affiliate_id", sa.Integer, sa.ForeignKey("affiliates.id", ondelete="RESTRICT"), nullable=False)


def upgrade():
    op.create_table("affiliates",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("telegram_id", sa.BigInteger, nullable=False, unique=True),
        sa.Column("name", sa.String(60), nullable=False),
        sa.Column("code", sa.String(16), nullable=False, unique=True),
        sa.Column("rate_bps", sa.Integer, nullable=False),
        sa.Column("purchase_limit", sa.Integer),
        sa.Column("active", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("version", sa.Integer, nullable=False, server_default="1"),
        timestamp(), timestamp("updated_at"),
        sa.CheckConstraint("rate_bps BETWEEN 1 AND 10000", name="ck_affiliate_rate"),
        sa.CheckConstraint("purchase_limit IS NULL OR purchase_limit >= 1", name="ck_affiliate_limit"))
    op.create_table("affiliate_referrals",
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="RESTRICT"),
                  primary_key=True, autoincrement=False),
        partner(), timestamp(),
        sa.UniqueConstraint("user_id", "affiliate_id", name="uq_affiliate_referral_pair"))
    op.create_table("affiliate_commissions",
        sa.Column("payment_id", sa.Integer, sa.ForeignKey("payments.id", ondelete="RESTRICT"),
                  primary_key=True, autoincrement=False),
        sa.Column("user_id", sa.Integer, nullable=False),
        sa.Column("affiliate_id", sa.Integer, nullable=False),
        sa.Column("purchase_no", sa.Integer, nullable=False),
        sa.Column("rate_bps", sa.Integer, nullable=False),
        sa.Column("purchase_limit", sa.Integer),
        sa.Column("paid_amount", sa.Numeric(18, 4), nullable=False),
        sa.Column("amount", sa.Numeric(18, 4), nullable=False),
        sa.Column("currency", sa.String(4), nullable=False),
        timestamp(),
        sa.ForeignKeyConstraint(["user_id", "affiliate_id"],
            ["affiliate_referrals.user_id", "affiliate_referrals.affiliate_id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("user_id", "purchase_no", name="uq_affiliate_buyer_purchase"),
        sa.CheckConstraint("purchase_no >= 1 AND (purchase_limit IS NULL OR purchase_no <= purchase_limit)",
                           name="ck_affiliate_ordinal"),
        sa.CheckConstraint("rate_bps BETWEEN 1 AND 10000 AND amount > 0 AND amount <= paid_amount",
                           name="ck_affiliate_commission"),
        sa.CheckConstraint("currency IN ('IRT','USDT')", name="ck_affiliate_currency"))
    op.create_table("affiliate_settlements",
        sa.Column("id", sa.Integer, primary_key=True),
        partner(),
        sa.Column("actor_telegram_id", sa.BigInteger, nullable=False),
        sa.Column("currency", sa.String(4), nullable=False),
        sa.Column("amount", sa.Numeric(28, 4), nullable=False),
        sa.Column("earned_to_date", sa.Numeric(28, 4), nullable=False),
        timestamp(),
        sa.CheckConstraint("amount > 0 AND currency IN ('IRT','USDT')", name="ck_affiliate_settlement"),
        sa.UniqueConstraint("affiliate_id", "currency", "earned_to_date", name="uq_affiliate_settlement"))
    for table in ("affiliate_referrals", "affiliate_commissions", "affiliate_settlements"):
        op.create_index(f"ix_{table}_affiliate_id", table, ["affiliate_id"])
    op.execute("INSERT INTO admin_permissions (code, description) VALUES "
               "('affiliates.manage', 'Manage blogger referral links, commissions and settlement records')")


def downgrade():
    op.execute("DELETE FROM admin_role_permissions WHERE permission_id IN "
               "(SELECT id FROM admin_permissions WHERE code='affiliates.manage')")
    op.execute("DELETE FROM admin_permissions WHERE code='affiliates.manage'")
    op.drop_table("affiliate_settlements")
    op.drop_table("affiliate_commissions")
    op.drop_table("affiliate_referrals")
    op.drop_table("affiliates")
