"""Metered uploads, durable payment confirmations and priority dispatch."""

import sqlalchemy as sa

from alembic import op

revision = "0012_checkout"
down_revision = "0011_billing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name in ("billing_priority", "awaiting_capture"):
        op.add_column(
            "audio_files", sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.false())
        )
    op.create_table(
        "sandbox_quotes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("subject_id", sa.Uuid(), sa.ForeignKey("subjects.id", ondelete="SET NULL")),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("file_path", sa.Text(), nullable=False),
        sa.Column("duration", sa.Float(), nullable=False),
        sa.Column("language", sa.String(4), nullable=False),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "digest", name="uq_sandbox_quotes_file"),
        sa.CheckConstraint("duration > 0", name="duration"),
        sa.CheckConstraint("state IN ('ready','paying','minutes','single','done')", name="state"),
    )
    op.create_index("ix_sandbox_quotes_expires_at", "sandbox_quotes", ["expires_at"])
    op.create_table(
        "sandbox_payments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("quote_id", sa.Uuid()),
        sa.Column("lecture_id", sa.Uuid(), sa.ForeignKey("audio_files.id", ondelete="SET NULL")),
        sa.Column("product", sa.String(12), nullable=False),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("provider_id", sa.String(64), unique=True),
        sa.Column("confirmation_url", sa.Text()),
        sa.Column("price", sa.Integer(), nullable=False),
        sa.Column("minutes", sa.Integer(), nullable=False),
        sa.Column("questions", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("next_check_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("user_id", "request_id", name="uq_sandbox_payments_request"),
        sa.CheckConstraint("price > 0", name="price"),
        sa.CheckConstraint("provider IN ('demo','yookassa_test')", name="provider"),
        sa.CheckConstraint("product IN ('single','student','pro')", name="product"),
        sa.CheckConstraint(
            "status IN ('pending','authorized','capturing','canceling',"
            "'succeeded','canceled','failed')",
            name="status",
        ),
    )
    op.create_index("ix_sandbox_payments_quote_id", "sandbox_payments", ["quote_id"])
    op.create_index("ix_sandbox_payments_next_check_at", "sandbox_payments", ["next_check_at"])
    op.create_index("ix_sandbox_payments_history", "sandbox_payments", ["user_id", "created_at"])


def downgrade() -> None:
    op.drop_table("sandbox_payments")
    op.drop_table("sandbox_quotes")
    op.drop_column("audio_files", "awaiting_capture")
    op.drop_column("audio_files", "billing_priority")
