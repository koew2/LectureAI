"""Opt-in Telegram accounts, expiring challenges and upload receipts."""

import sqlalchemy as sa

from alembic import op

revision = "0015_telegram"
down_revision = "0014_referrals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "telegram_links",
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("generation", sa.Uuid(), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), unique=True),
        sa.Column("username", sa.String(64)),
        sa.Column("linked_at", sa.DateTime(timezone=True)),
        sa.Column("start_digest", sa.String(64), unique=True),
        sa.Column("pending_chat_id", sa.BigInteger()),
        sa.Column("code_digest", sa.String(64)),
        sa.Column("attempts_left", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "telegram_uploads",
        sa.Column("message_key", sa.String(64), primary_key=True),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("generation", sa.Uuid(), nullable=False),
        sa.Column("file_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("notified_at", sa.DateTime(timezone=True)),
        sa.Column("retry_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_telegram_uploads_file_id", "telegram_uploads", ["file_id"])
    op.create_index(
        "ix_telegram_uploads_latest", "telegram_uploads", ["user_id", "generation", "created_at"]
    )


def downgrade() -> None:
    op.drop_table("telegram_uploads")
    op.drop_table("telegram_links")
