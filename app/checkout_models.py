"""Private upload quotes and durable test payment intents."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base


class Quote(Base):
    """Stable file identity before and after the first processing attempt."""

    __tablename__ = "sandbox_quotes"
    __table_args__ = (
        UniqueConstraint("user_id", "digest", name="uq_sandbox_quotes_file"),
        CheckConstraint("duration > 0", name="duration"),
        CheckConstraint("state IN ('ready','paying','minutes','single','done')", name="state"),
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    subject_id: Mapped[UUID | None] = mapped_column(ForeignKey("subjects.id", ondelete="SET NULL"))
    digest: Mapped[str] = mapped_column(String(64))
    filename: Mapped[str] = mapped_column(String(255))
    file_path: Mapped[str] = mapped_column(Text)
    duration: Mapped[float]
    language: Mapped[str] = mapped_column(String(4))
    state: Mapped[str] = mapped_column(String(12), default="ready")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class Payment(Base):
    """Persist the price and entitlement offered at checkout, before any network call."""

    __tablename__ = "sandbox_payments"
    __table_args__ = (
        UniqueConstraint("user_id", "request_id", name="uq_sandbox_payments_request"),
        CheckConstraint("price > 0", name="price"),
        CheckConstraint("provider IN ('demo','yookassa_test')", name="provider"),
        CheckConstraint("product IN ('single','student','pro')", name="product"),
        CheckConstraint(
            "status IN ('pending','authorized','capturing','canceling',"
            "'succeeded','canceled','failed')",
            name="status",
        ),
        Index("ix_sandbox_payments_history", "user_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    request_id: Mapped[UUID] = mapped_column(Uuid)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    quote_id: Mapped[UUID | None] = mapped_column(Uuid, index=True)
    lecture_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("audio_files.id", ondelete="SET NULL")
    )
    product: Mapped[str] = mapped_column(String(12))
    provider: Mapped[str] = mapped_column(String(20))
    provider_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    confirmation_url: Mapped[str | None] = mapped_column(Text)
    price: Mapped[int]
    minutes: Mapped[int]
    questions: Mapped[int]
    status: Mapped[str] = mapped_column(String(12), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
