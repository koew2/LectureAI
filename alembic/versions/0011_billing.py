"""Keep sandbox quotas, minute history and tutor limits separate from money."""

import sqlalchemy as sa

from alembic import op

revision = "0011_billing"
down_revision = "0010_progress"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sandbox_accounts",
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("existing", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("plan", sa.String(12), server_default="free", nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True)),
        sa.Column("period_end", sa.DateTime(timezone=True)),
        sa.Column("minutes_limit", sa.Integer(), server_default="0", nullable=False),
        sa.Column("questions_limit", sa.Integer(), server_default="0", nullable=False),
        sa.CheckConstraint("plan IN ('free', 'student', 'pro')", name="plan"),
        sa.CheckConstraint(
            "plan = 'free' OR (period_start IS NOT NULL AND period_end IS NOT NULL"
            " AND period_start < period_end AND minutes_limit > 0 AND questions_limit > 0)",
            name="paid_period",
        ),
    )
    # One snapshot, independent of server time and of the deployment's feature flags.
    op.execute("INSERT INTO sandbox_accounts (user_id, existing) SELECT id, true FROM users")
    op.create_table(
        "sandbox_entries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("plan", sa.String(12), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("minutes", sa.Integer(), nullable=False),
        sa.Column("lecture_id", sa.Uuid(), sa.ForeignKey("audio_files.id", ondelete="SET NULL")),
        sa.Column("payment_id", sa.Uuid(), unique=True),
        sa.CheckConstraint("minutes > 0", name="positive_minutes"),
        sa.CheckConstraint(
            "(kind IN ('activate', 'renew') AND payment_id IS NOT NULL)"
            " OR (kind IN ('reserve', 'release', 'charge') AND payment_id IS NULL)",
            name="kind",
        ),
    )
    op.create_index("ix_sandbox_entries_history", "sandbox_entries", ["user_id", "id"])
    op.create_index("ix_sandbox_entries_period", "sandbox_entries", ["user_id", "period_start"])
    op.create_index("ix_sandbox_entries_lecture", "sandbox_entries", ["lecture_id", "id"])
    op.create_table(
        "sandbox_questions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(12), nullable=False),
        sa.CheckConstraint("state IN ('reserved', 'charged', 'released')", name="state"),
    )
    op.create_index("ix_sandbox_questions_day", "sandbox_questions", ["user_id", "created_at"])


def downgrade() -> None:
    op.drop_table("sandbox_questions")
    op.drop_table("sandbox_entries")
    op.drop_table("sandbox_accounts")
