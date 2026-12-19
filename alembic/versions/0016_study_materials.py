"""Add study sources, persistent edits, bookmarks and timed photos."""

import sqlalchemy as sa

from alembic import op

revision = "0016_study_materials"
down_revision = "0015_telegram"
branch_labels = None
depends_on = None


def _file_id(*, nullable: bool = False, primary: bool = False) -> sa.Column[object]:
    return sa.Column(
        "file_id",
        sa.Uuid(),
        sa.ForeignKey("audio_files.id", ondelete="CASCADE"),
        primary_key=primary,
        nullable=nullable,
    )


def upgrade() -> None:
    op.add_column(
        "audio_files",
        sa.Column("source_kind", sa.String(12), nullable=False, server_default="audio"),
    )
    op.add_column("audio_files", sa.Column("document_month", sa.Date()))
    op.create_table(
        "material_edits",
        _file_id(primary=True),
        sa.Column("version", sa.Uuid(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
    )
    op.create_table(
        "material_bookmarks",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _file_id(),
        sa.Column("seconds", sa.Float(), nullable=False),
        sa.Column("label", sa.String(120), nullable=False),
        sa.CheckConstraint("seconds >= 0", name="moment"),
    )
    op.create_index("ix_material_bookmarks_file_id", "material_bookmarks", ["file_id"])
    op.create_table(
        "material_photos",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _file_id(nullable=True),
        sa.Column("quote_id", sa.Uuid(), sa.ForeignKey("sandbox_quotes.id", ondelete="CASCADE")),
        sa.Column("seconds", sa.Float(), nullable=False),
        sa.Column("image", sa.LargeBinary(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.CheckConstraint("seconds >= 0", name="moment"),
        sa.CheckConstraint("(file_id IS NULL) <> (quote_id IS NULL)", name="one_parent"),
    )
    for field in ("file_id", "quote_id"):
        op.create_index(f"ix_material_photos_{field}", "material_photos", [field])


def downgrade() -> None:
    op.drop_table("material_photos")
    op.drop_table("material_bookmarks")
    op.drop_table("material_edits")
    op.drop_column("audio_files", "document_month")
    op.drop_column("audio_files", "source_kind")
