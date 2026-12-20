"""Study tools are anchored to a file, never to disposable generated summaries."""

from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, Float, ForeignKey, LargeBinary, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base


class MaterialEdit(Base):
    __tablename__ = "material_edits"

    file_id: Mapped[UUID] = mapped_column(
        ForeignKey("audio_files.id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[UUID] = mapped_column(Uuid, default=uuid4)
    text: Mapped[str] = mapped_column(Text)


class MaterialBookmark(Base):
    __tablename__ = "material_bookmarks"
    __table_args__ = (CheckConstraint("seconds >= 0", name="moment"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    file_id: Mapped[UUID] = mapped_column(
        ForeignKey("audio_files.id", ondelete="CASCADE"), index=True
    )
    seconds: Mapped[float] = mapped_column(Float)
    label: Mapped[str] = mapped_column(String(120))


class MaterialPhoto(Base):
    """A normalized image belongs to one lecture or an expiring upload quote."""

    __tablename__ = "material_photos"
    __table_args__ = (
        CheckConstraint("seconds >= 0", name="moment"),
        CheckConstraint("(file_id IS NULL) <> (quote_id IS NULL)", name="one_parent"),
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    file_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("audio_files.id", ondelete="CASCADE"), index=True
    )
    quote_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("sandbox_quotes.id", ondelete="CASCADE"), index=True
    )
    seconds: Mapped[float] = mapped_column(Float)
    image: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    text: Mapped[str] = mapped_column(Text)
    digest: Mapped[str] = mapped_column(String(64))
