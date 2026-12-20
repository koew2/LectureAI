"""Keep a study mark on each card and index lookups by the current summary."""

import sqlalchemy as sa

from alembic import op

revision = "0010_progress"
down_revision = "0009_quizzes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "flashcards", sa.Column("studied", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.create_index("ix_flashcards_summary_id", "flashcards", ["summary_id"])


def downgrade() -> None:
    op.drop_index("ix_flashcards_summary_id", table_name="flashcards")
    op.drop_column("flashcards", "studied")
