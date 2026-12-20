"""Spaced repetition of existing flashcards and optional Telegram reminders."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Index, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base


class ReviewCard(Base):
    """Only live cards need a schedule. Replacing a summary invalidates its queue."""

    __tablename__ = "smart_review_cards"

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    card_id: Mapped[UUID] = mapped_column(
        ForeignKey("flashcards.id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[int]
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    interval_minutes: Mapped[int]
    streak: Mapped[int]


class ReviewAnswer(Base):
    """Keep card IDs and ratings after reprocessing without copying the content."""

    __tablename__ = "smart_review_answers"
    __table_args__ = (Index("ix_smart_review_history", "user_id", "answered_at"),)

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    card_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    rating: Mapped[str] = mapped_column(String(10))
    answered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ReviewReminder(Base):
    """Only an explicit opt-in for the current Telegram link can deliver a message."""

    __tablename__ = "smart_review_reminders"

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    generation: Mapped[UUID | None] = mapped_column(Uuid)
    time_zone: Mapped[str] = mapped_column(String(80))
    send_time: Mapped[str] = mapped_column(String(5))
    next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
