"""Preserve transcripts, allow language review and schedule recovery from the database."""

import sqlalchemy as sa

from alembic import op

revision = "0006_lecture_recovery"
down_revision = "0005_operational_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    name = op.f("ck_audio_files_lecture_status")
    op.drop_constraint(name, "audio_files", type_="check")
    op.alter_column("audio_files", "status", type_=sa.String(12))
    op.create_check_constraint(
        name,
        "audio_files",
        "status IN ('pending','processing','needs_review','completed','failed')",
    )
    op.add_column(
        "audio_files",
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.add_column(
        "audio_files", sa.Column("language", sa.String(4), nullable=False, server_default="auto")
    )
    op.add_column("audio_files", sa.Column("requested_language", sa.String(4)))
    op.add_column("audio_files", sa.Column("detected_language", sa.String(3)))
    op.add_column("audio_files", sa.Column("language_probability", sa.Float()))
    op.add_column("audio_files", sa.Column("next_dispatch_at", sa.DateTime(timezone=True)))
    op.add_column(
        "audio_files",
        sa.Column("recovery_attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("audio_files", sa.Column("processing_token", sa.Uuid()))
    op.execute(
        "UPDATE audio_files SET updated_at = created_at, next_dispatch_at = CURRENT_TIMESTAMP "
        "WHERE status IN ('pending','processing')"
    )
    op.create_index("ix_audio_files_next_dispatch_at", "audio_files", ["next_dispatch_at"])


def downgrade() -> None:
    # Old workers cannot stop for review. Keep the saved transcript and do not send it to AI.
    op.execute(
        "UPDATE audio_files SET status = 'failed', error_message = 'Language review required' "
        "WHERE status = 'needs_review'"
    )
    name = op.f("ck_audio_files_lecture_status")
    op.drop_constraint(name, "audio_files", type_="check")
    op.alter_column("audio_files", "status", type_=sa.String(10))
    op.create_check_constraint(
        name, "audio_files", "status IN ('pending','processing','completed','failed')"
    )
    op.drop_index("ix_audio_files_next_dispatch_at", table_name="audio_files")
    for column in (
        "processing_token",
        "recovery_attempts",
        "next_dispatch_at",
        "language_probability",
        "detected_language",
        "requested_language",
        "language",
        "updated_at",
    ):
        op.drop_column("audio_files", column)
