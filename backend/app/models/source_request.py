"""Durable external lookup reservations; no media or signed media URLs."""
from datetime import datetime
from sqlalchemy import DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column
from app.db.base import Base, TimestampMixin


class SourceRequest(Base, TimestampMixin):
    __tablename__ = "source_requests"
    __table_args__ = (Index("ix_source_requests_source_created", "source_key", "created_at"),
                     Index("ix_source_requests_provider_created", "provider", "created_at"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    source_key: Mapped[str] = mapped_column(String(64), nullable=False)
    # Opaque binding to the original credential, never an API key.
    account_ref: Mapped[str | None] = mapped_column(String(64))
    credits_after: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="starting")
    snapshot_id: Mapped[str | None] = mapped_column(String(100))
    first_result_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

