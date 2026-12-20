"""Student preferences and explicit completions. Pending work adapts on each read."""

from datetime import date, datetime
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, String, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base


class SmartPlan(Base):
    __tablename__ = "smart_plans"
    __table_args__ = (
        CheckConstraint("minutes_per_day BETWEEN 5 AND 1440", name="daily_minutes"),
        CheckConstraint("source IN ('subject', 'unfiled', 'exam')", name="source"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    # Keep the original kind and name if a source ever becomes unavailable. In
    # particular, a missing folder must not silently switch to unfiled lectures.
    source: Mapped[str] = mapped_column(String(10))
    source_name: Mapped[str] = mapped_column(String(80))
    subject_id: Mapped[UUID | None] = mapped_column(ForeignKey("subjects.id", ondelete="SET NULL"))
    exam_id: Mapped[UUID | None] = mapped_column(ForeignKey("exams.id", ondelete="SET NULL"))
    goal: Mapped[str] = mapped_column(String(180))
    exam_date: Mapped[date] = mapped_column(Date)
    minutes_per_day: Mapped[int]
    timezone: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SmartPlanCompletion(Base):
    """Keep the original wording even if the student retakes a quiz or moves a lecture."""

    __tablename__ = "smart_plan_completions"

    plan_id: Mapped[UUID] = mapped_column(
        ForeignKey("smart_plans.id", ondelete="CASCADE"), primary_key=True
    )
    task_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    lecture_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("audio_files.id", ondelete="SET NULL")
    )
    kind: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(Text)
    minutes: Mapped[int]
    completed_on: Mapped[date | None] = mapped_column(Date)
