"""Reserve bounded external-source calls before sending them.

Revision ID: f51a21324354
Revises: e40f10213243
"""
from alembic import op
import sqlalchemy as sa

revision = "f51a21324354"
down_revision = "e40f10213243"
branch_labels = depends_on = None


def upgrade():
    op.create_table("source_requests",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("source_key", sa.String(64), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("snapshot_id", sa.String(100)),
        sa.Column("first_result_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
    op.create_index("ix_source_requests_source_created", "source_requests", ["source_key", "created_at"])
    op.create_index("ix_source_requests_provider_created", "source_requests", ["provider", "created_at"])


def downgrade():
    op.drop_table("source_requests")

