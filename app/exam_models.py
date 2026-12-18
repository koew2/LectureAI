"""Exam collections use the published lecture quizzes and their existing attempts."""

from datetime import date, datetime
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, String, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base, json_type


class Exam(Base):
    __tablename__ = "exams"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'processing', 'completed', 'failed')", name="status"
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    subject_id: Mapped[UUID | None] = mapped_column(ForeignKey("subjects.id", ondelete="SET NULL"))
    subject_name: Mapped[str] = mapped_column(String(80))
    exam_date: Mapped[date] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Keep order and summary versions even if a lecture is reprocessed later.
    lecture_ids: Mapped[list[str]] = mapped_column(json_type)
    summary_ids: Mapped[list[str]] = mapped_column(json_type)
    status: Mapped[str] = mapped_column(String(12))
    error_message: Mapped[str | None] = mapped_column(Text)
    processed_count: Mapped[int] = mapped_column(default=0)
    next_dispatch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    recovery_attempts: Mapped[int] = mapped_column(default=0)
    materials: Mapped[dict[str, object] | None] = mapped_column(json_type, deferred=True)


class ExamAttempt(Base):
    """Link one browser submission to one complete attempt per constituent quiz."""

    __tablename__ = "exam_attempts"

    exam_id: Mapped[UUID] = mapped_column(
        ForeignKey("exams.id", ondelete="CASCADE"), primary_key=True
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    quiz_attempt_id: Mapped[UUID] = mapped_column(Uuid, default=uuid4, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
