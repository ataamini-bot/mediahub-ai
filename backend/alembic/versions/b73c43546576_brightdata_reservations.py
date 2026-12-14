"""Bind backup requests to their credential and track the monthly credit ceiling."""
from alembic import op
import sqlalchemy as sa

revision = "b73c43546576"
down_revision = "a62b32435465"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("source_requests", sa.Column("account_ref", sa.String(64), nullable=True))
    op.add_column("source_requests", sa.Column("credits_after", sa.Integer(), nullable=True))


def downgrade():
    op.drop_column("source_requests", "credits_after")
    op.drop_column("source_requests", "account_ref")
