"""Keep prior and guest lectures unassigned until the owner picks a subject."""

import sqlalchemy as sa

from alembic import op

revision = "0008_subjects"
down_revision = "0007_guest_trials"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "subjects",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("name_key", sa.String(240), nullable=False),
        sa.UniqueConstraint("user_id", "name_key", name="uq_subjects_user_name"),
    )
    op.add_column(
        "audio_files",
        sa.Column("subject_id", sa.Uuid(), sa.ForeignKey("subjects.id", ondelete="SET NULL")),
    )
    op.create_index("ix_audio_files_subject_id", "audio_files", ["subject_id"])


def downgrade() -> None:
    op.drop_index("ix_audio_files_subject_id", table_name="audio_files")
    op.drop_column("audio_files", "subject_id")
    op.drop_table("subjects")
