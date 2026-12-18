"""Isolated test-plan balances. These tables never represent spendable money."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    Uuid,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base


class SandboxAccount(Base):
    """Keep the original paid allowance even if the price list is edited later."""

    __tablename__ = "sandbox_accounts"
    __table_args__ = (
        CheckConstraint("plan IN ('free', 'student', 'pro')", name="plan"),
        CheckConstraint(
            "plan = 'free' OR (period_start IS NOT NULL AND period_end IS NOT NULL"
            " AND period_start < period_end AND minutes_limit > 0 AND questions_limit > 0)",
            name="paid_period",
        ),
    )

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    existing: Mapped[bool] = mapped_column(Boolean, server_default=false())
    plan: Mapped[str] = mapped_column(String(12), server_default="free")
    period_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    minutes_limit: Mapped[int] = mapped_column(server_default="0")
    questions_limit: Mapped[int] = mapped_column(server_default="0")


class SandboxEntry(Base):
    """Immutable minute movements. Reservations and settlements share a period."""

    __tablename__ = "sandbox_entries"
    __table_args__ = (
        CheckConstraint("minutes > 0", name="positive_minutes"),
        CheckConstraint(
            "(kind IN ('activate', 'renew') AND payment_id IS NOT NULL"
            " AND referral_id IS NULL AND bonus_minutes = 0)"
            " OR (kind IN ('reserve', 'release', 'charge') AND payment_id IS NULL"
            " AND referral_id IS NULL AND bonus_minutes BETWEEN 0 AND minutes)"
            " OR (kind = 'referral' AND payment_id IS NULL AND referral_id IS NOT NULL"
            " AND lecture_id IS NULL AND bonus_minutes = minutes)",
            name="kind",
        ),
        UniqueConstraint("user_id", "referral_id", name="uq_sandbox_entries_referral_credit"),
        Index("ix_sandbox_entries_history", "user_id", "id"),
        Index("ix_sandbox_entries_period", "user_id", "period_start"),
        Index("ix_sandbox_entries_lecture", "lecture_id", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(12))
    plan: Mapped[str] = mapped_column(String(12))
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    minutes: Mapped[int]
    bonus_minutes: Mapped[int] = mapped_column(server_default="0")
    # Keep a deduplication key even when the other party closes their account.
    referral_id: Mapped[UUID | None] = mapped_column(Uuid)
    lecture_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("audio_files.id", ondelete="SET NULL")
    )
    payment_id: Mapped[UUID | None] = mapped_column(Uuid, unique=True)


class SandboxQuestion(Base):
    """Meter tutor requests without retaining their text or the answers."""

    __tablename__ = "sandbox_questions"
    __table_args__ = (
        CheckConstraint("state IN ('reserved', 'charged', 'released')", name="state"),
        Index("ix_sandbox_questions_day", "user_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(12))
