"""Private course conversations with an immutable order and idempotent submissions."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, String, Text, UniqueConstraint, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base, json_type


class TutorThread(Base):
    __tablename__ = "smart_tutor_threads"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    # A folder follows its current contents. A selection keeps its original lecture IDs.
    scope: Mapped[str] = mapped_column(String(10))
    subject_id: Mapped[UUID | None] = mapped_column(ForeignKey("subjects.id", ondelete="SET NULL"))
    lecture_ids: Mapped[list[str]] = mapped_column(json_type)
    title: Mapped[str] = mapped_column(String(180))
    version: Mapped[int] = mapped_column(default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TutorTurn(Base):
    __tablename__ = "smart_tutor_turns"
    __table_args__ = (UniqueConstraint("thread_id", "position", name="uq_smart_tutor_position"),)

    thread_id: Mapped[UUID] = mapped_column(
        ForeignKey("smart_tutor_threads.id", ondelete="CASCADE"), primary_key=True
    )
    request_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    position: Mapped[int]
    question: Mapped[str] = mapped_column(Text)
    answer: Mapped[str] = mapped_column(Text)
    sources: Mapped[list[dict[str, object]]] = mapped_column(json_type)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
