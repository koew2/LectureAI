"""Saved exam preparations with versioned quiz references."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0013_exams"
down_revision = "0012_checkout"
branch_labels = None
depends_on = None


def upgrade() -> None:
    json_type = sa.JSON().with_variant(JSONB(), "postgresql")
    op.create_table(
        "exams",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("subject_id", sa.Uuid(), sa.ForeignKey("subjects.id", ondelete="SET NULL")),
        sa.Column("subject_name", sa.String(80), nullable=False),
        sa.Column("exam_date", sa.Date(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("lecture_ids", json_type, nullable=False),
        sa.Column("summary_ids", json_type, nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("error_message", sa.Text()),
        sa.Column("processed_count", sa.Integer(), nullable=False),
        sa.Column("next_dispatch_at", sa.DateTime(timezone=True)),
        sa.Column("recovery_attempts", sa.Integer(), nullable=False),
        sa.Column("materials", json_type),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'completed', 'failed')", name="status"
        ),
    )
    op.create_index("ix_exams_user_id", "exams", ["user_id"])
    op.create_index("ix_exams_next_dispatch_at", "exams", ["next_dispatch_at"])
    op.create_table(
        "exam_attempts",
        sa.Column(
            "exam_id", sa.Uuid(), sa.ForeignKey("exams.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("quiz_attempt_id", sa.Uuid(), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("exam_attempts")
    op.drop_table("exams")
