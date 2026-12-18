"""Allow expiring guest ownership and carry the source duration across a claim."""

import sqlalchemy as sa

from alembic import op

revision = "0007_guest_trials"
down_revision = "0006_lecture_recovery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("audio_files", sa.Column("trial_digest", sa.String(64)))
    op.add_column("audio_files", sa.Column("trial_expires_at", sa.DateTime(timezone=True)))
    op.add_column("audio_files", sa.Column("original_duration", sa.Float()))
    op.create_index("ix_audio_files_trial_expires_at", "audio_files", ["trial_expires_at"])
    op.alter_column("audio_files", "user_id", nullable=True)
    op.create_check_constraint(
        "lecture_owner",
        "audio_files",
        "(user_id IS NOT NULL AND trial_digest IS NULL AND trial_expires_at IS NULL)"
        " OR (user_id IS NULL AND trial_digest IS NOT NULL AND trial_expires_at IS NOT NULL)",
    )


def downgrade() -> None:
    # Let NOT NULL fail transactionally if any live trials still need to expire or be saved.
    op.alter_column("audio_files", "user_id", nullable=False)
    op.drop_constraint(op.f("ck_audio_files_lecture_owner"), "audio_files", type_="check")
    op.drop_index("ix_audio_files_trial_expires_at", table_name="audio_files")
    for column in ("trial_digest", "trial_expires_at", "original_duration"):
        op.drop_column("audio_files", column)
