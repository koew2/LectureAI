"""Telegram identities and durable receipts for private audio messages."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, String, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base


class TelegramLink(Base):
    """Only chat_id grants access. A pending code is never an active link."""

    __tablename__ = "telegram_links"

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    generation: Mapped[UUID] = mapped_column(Uuid, default=uuid4)
    chat_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    username: Mapped[str | None] = mapped_column(String(64))
    linked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    start_digest: Mapped[str | None] = mapped_column(String(64), unique=True)
    pending_chat_id: Mapped[int | None] = mapped_column(BigInteger)
    code_digest: Mapped[str | None] = mapped_column(String(64))
    attempts_left: Mapped[int] = mapped_column(default=0)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TelegramUpload(Base):
    """Identify a Telegram message even if its quote expires or the user reconnects."""

    __tablename__ = "telegram_uploads"
    __table_args__ = (Index("ix_telegram_uploads_latest", "user_id", "generation", "created_at"),)
    message_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    generation: Mapped[UUID] = mapped_column(Uuid)
    # A metered upload has a quote with this ID before the AudioFile exists.
    file_id: Mapped[UUID] = mapped_column(Uuid, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
