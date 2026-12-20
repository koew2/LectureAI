"""Persistence models shared by the API, worker and Alembic."""

import enum
from datetime import date, datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(column_0_label)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )


class LectureStatus(enum.StrEnum):
    pending = "pending"
    processing = "processing"
    needs_review = "needs_review"
    completed = "completed"
    failed = "failed"


json_type = JSON().with_variant(JSONB(), "postgresql")


class User(Base):
    __tablename__ = "users"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    username: Mapped[str | None] = mapped_column(String(80))
    hashed_password: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RefreshSession(Base):
    """Only a token's random jti is stored; rotating it prevents refresh replay."""

    __tablename__ = "refresh_sessions"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RegistrationCode(Base):
    """A time-limited email challenge, consumed when the account is created."""

    __tablename__ = "registration_codes"

    referrer_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    email: Mapped[str] = mapped_column(String(320), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    attempts_left: Mapped[int] = mapped_column(Integer)


class Subject(Base):
    __tablename__ = "subjects"
    __table_args__ = (UniqueConstraint("user_id", "name_key", name="uq_subjects_user_name"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(80))
    name_key: Mapped[str] = mapped_column(String(240))


class AudioFile(Base):
    __tablename__ = "audio_files"
    __table_args__ = (
        CheckConstraint("duration >= 0", name="nonnegative_duration"),
        CheckConstraint(
            "(user_id IS NOT NULL AND trial_digest IS NULL AND trial_expires_at IS NULL)"
            " OR (user_id IS NULL AND trial_digest IS NOT NULL AND trial_expires_at IS NOT NULL)",
            name="lecture_owner",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    subject_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("subjects.id", ondelete="SET NULL"), index=True
    )
    trial_digest: Mapped[str | None] = mapped_column(String(64))
    trial_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    original_duration: Mapped[float | None] = mapped_column(Float)
    billing_priority: Mapped[bool] = mapped_column(Boolean, server_default=false())
    awaiting_capture: Mapped[bool] = mapped_column(Boolean, server_default=false())
    source_kind: Mapped[str] = mapped_column(String(12), server_default="audio")
    document_month: Mapped[date | None] = mapped_column()
    file_path: Mapped[str] = mapped_column(Text)
    filename: Mapped[str | None] = mapped_column(String(255))
    duration: Mapped[float | None] = mapped_column(Float)
    status: Mapped[LectureStatus] = mapped_column(
        Enum(LectureStatus, native_enum=False, create_constraint=True, name="lecture_status"),
        default=LectureStatus.pending,
        server_default="pending",
        index=True,
    )
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    language: Mapped[str] = mapped_column(String(4), server_default="auto")
    requested_language: Mapped[str | None] = mapped_column(String(4))
    detected_language: Mapped[str | None] = mapped_column(String(3))
    language_probability: Mapped[float | None] = mapped_column(Float)
    next_dispatch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    recovery_attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    processing_token: Mapped[UUID | None] = mapped_column(Uuid)
    transcription: Mapped["Transcription | None"] = relationship(
        back_populates="audio_file", cascade="all, delete-orphan", lazy="raise", uselist=False
    )
    summary: Mapped["Summary | None"] = relationship(
        back_populates="audio_file", cascade="all, delete-orphan", lazy="raise", uselist=False
    )


class LectureProcessingResult(Base):
    """The outcome of one processing attempt, retained across retries."""

    __tablename__ = "lecture_processing_results"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    lecture_id: Mapped[UUID] = mapped_column(
        ForeignKey("audio_files.id", ondelete="CASCADE"), index=True
    )
    successful: Mapped[bool]
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_message: Mapped[str | None] = mapped_column(Text)


class OperationalEvent(Base):
    """Structured application activity visible to administrators."""

    __tablename__ = "operational_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    level: Mapped[str] = mapped_column(String(5), index=True)
    event: Mapped[str] = mapped_column(String(40))
    user_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    lecture_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("audio_files.id", ondelete="SET NULL")
    )
    error_type: Mapped[str | None] = mapped_column(String(80))
    status_code: Mapped[int | None] = mapped_column(Integer)


class Transcription(Base):
    __tablename__ = "transcriptions"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    file_id: Mapped[UUID] = mapped_column(
        ForeignKey("audio_files.id", ondelete="CASCADE"), unique=True
    )
    raw_text: Mapped[str] = mapped_column(Text)
    clean_text: Mapped[str] = mapped_column(Text)
    timestamps_json: Mapped[list[dict[str, str | float]]] = mapped_column(json_type)
    audio_file: Mapped[AudioFile] = relationship(back_populates="transcription", lazy="raise")


class Summary(Base):
    __tablename__ = "summaries"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    file_id: Mapped[UUID] = mapped_column(
        ForeignKey("audio_files.id", ondelete="CASCADE"), unique=True
    )
    structured_markdown: Mapped[str] = mapped_column(Text)
    key_points_json: Mapped[list[str]] = mapped_column(json_type)
    audio_file: Mapped[AudioFile] = relationship(back_populates="summary", lazy="raise")
    flashcards: Mapped[list["Flashcard"]] = relationship(
        cascade="all, delete-orphan", lazy="raise", order_by="Flashcard.id"
    )


class Flashcard(Base):
    __tablename__ = "flashcards"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    summary_id: Mapped[UUID] = mapped_column(
        ForeignKey("summaries.id", ondelete="CASCADE"), index=True
    )
    question: Mapped[str] = mapped_column(Text)
    answer: Mapped[str] = mapped_column(Text)
    studied: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class Quiz(Base):
    """Keep earlier quizzes and their attempts when a lecture is reprocessed."""

    __tablename__ = "quizzes"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    lecture_id: Mapped[UUID] = mapped_column(
        ForeignKey("audio_files.id", ondelete="CASCADE"), index=True
    )
    summary_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("summaries.id", ondelete="SET NULL"), unique=True
    )
    questions: Mapped[list[dict[str, object]]] = mapped_column(json_type)


class QuizAttempt(Base):
    """A submission ID is idempotent within a quiz, independent of other users."""

    __tablename__ = "quiz_attempts"
    __table_args__ = (
        CheckConstraint(
            "total_count > 0 AND correct_count BETWEEN 0 AND total_count", name="answer_counts"
        ),
        CheckConstraint("score BETWEEN 0 AND 100", name="score"),
    )

    quiz_id: Mapped[UUID] = mapped_column(
        ForeignKey("quizzes.id", ondelete="CASCADE"), primary_key=True
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    answers: Mapped[list[int]] = mapped_column(json_type)
    correct_count: Mapped[int]
    total_count: Mapped[int]
    score: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# Register the additional tables on the same metadata for Alembic and test fixtures.
from app import billing_models as billing_models  # noqa: E402
from app import checkout_models as checkout_models  # noqa: E402
from app import exam_models as exam_models  # noqa: E402
from app import material_models as material_models  # noqa: E402
from app import referral_models as referral_models  # noqa: E402
from app import smart_oral_models as smart_oral_models  # noqa: E402
from app import smart_plan_models as smart_plan_models  # noqa: E402
from app import smart_review_models as smart_review_models  # noqa: E402
from app import smart_tutor_models as smart_tutor_models  # noqa: E402
from app import telegram_models as telegram_models  # noqa: E402
