"""Persist one quiz per summary version and idempotent submissions."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0009_quizzes"
down_revision = "0008_subjects"
branch_labels = None
depends_on = None


def upgrade() -> None:
    json_type = sa.JSON().with_variant(JSONB(), "postgresql")
    op.create_table(
        "quizzes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "lecture_id",
            sa.Uuid(),
            sa.ForeignKey("audio_files.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "summary_id",
            sa.Uuid(),
            sa.ForeignKey("summaries.id", ondelete="SET NULL"),
            unique=True,
        ),
        sa.Column("questions", json_type, nullable=False),
    )
    op.create_index("ix_quizzes_lecture_id", "quizzes", ["lecture_id"])
    op.create_table(
        "quiz_attempts",
        sa.Column(
            "quiz_id",
            sa.Uuid(),
            sa.ForeignKey("quizzes.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("answers", json_type, nullable=False),
        sa.Column("correct_count", sa.Integer(), nullable=False),
        sa.Column("total_count", sa.Integer(), nullable=False),
        sa.Column("score", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "total_count > 0 AND correct_count BETWEEN 0 AND total_count", name="answer_counts"
        ),
        sa.CheckConstraint("score BETWEEN 0 AND 100", name="score"),
    )


def downgrade() -> None:
    op.drop_table("quiz_attempts")
    op.drop_table("quizzes")
