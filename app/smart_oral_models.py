"""Student-owned oral exams. Only a queued job may retain audio."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base, json_type


class SmartOralExam(Base):
    __tablename__ = "smart_oral_exams"
    __table_args__ = (
        UniqueConstraint("user_id", "request_id"),
        Index("ix_smart_oral_usage", "user_id", "plan", "completed_at"),
        CheckConstraint("difficulty IN ('easy', 'normal', 'strict')", name="difficulty"),
        CheckConstraint("audio IS NULL OR job_id IS NOT NULL", name="temporary_audio"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    request_id: Mapped[UUID] = mapped_column(Uuid)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    # Snapshot identifiers survive reprocessing so an old grade still counts. The
    # current owner, folder and summary version are checked before using a source.
    subject_id: Mapped[UUID | None] = mapped_column(Uuid)
    subject_name: Mapped[str] = mapped_column(String(80))
    lecture_id: Mapped[UUID] = mapped_column(Uuid)
    summary_id: Mapped[UUID] = mapped_column(Uuid)
    difficulty: Mapped[str] = mapped_column(String(8))
    ticket: Mapped[str] = mapped_column(Text)
    answer: Mapped[str | None] = mapped_column(Text)
    followup: Mapped[str | None] = mapped_column(Text)
    second_answer: Mapped[str | None] = mapped_column(Text)
    feedback: Mapped[dict[str, object] | None] = mapped_column(json_type)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    plan: Mapped[str | None] = mapped_column(String(12))
    job_id: Mapped[UUID | None] = mapped_column(Uuid)
    processing: Mapped[bool] = mapped_column(default=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    audio: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    error_message: Mapped[str | None] = mapped_column(Text)
