"""Email-bound invitations and bonus minutes in the existing billing ledger."""

import sqlalchemy as sa

from alembic import op

revision = "0014_referrals"
down_revision = "0013_exams"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "referral_links",
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("code", sa.String(32), nullable=False, unique=True),
    )
    op.create_table(
        "referrals",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "referrer_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "invitee_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("bonus_minutes", sa.Integer(), nullable=False),
        sa.Column("count_trial", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("rewarded_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("referrer_id <> invitee_id", name="distinct_users"),
        sa.CheckConstraint("bonus_minutes > 0", name="positive_minutes"),
    )
    op.create_index("ix_referrals_referrer", "referrals", ["referrer_id", "rewarded_at"])
    with op.batch_alter_table("registration_codes") as batch:
        batch.add_column(sa.Column("referrer_id", sa.Uuid()))
        batch.create_foreign_key(
            op.f("fk_registration_codes_referrer_id_users"),
            "users",
            ["referrer_id"],
            ["id"],
            ondelete="SET NULL",
        )
    with op.batch_alter_table("sandbox_entries") as batch:
        batch.add_column(
            sa.Column("bonus_minutes", sa.Integer(), nullable=False, server_default="0")
        )
        batch.add_column(sa.Column("referral_id", sa.Uuid()))
        batch.create_unique_constraint(
            "uq_sandbox_entries_referral_credit", ["user_id", "referral_id"]
        )
        batch.drop_constraint(op.f("ck_sandbox_entries_kind"), type_="check")
        batch.create_check_constraint(
            op.f("ck_sandbox_entries_kind"),
            "(kind IN ('activate', 'renew') AND payment_id IS NOT NULL"
            " AND referral_id IS NULL AND bonus_minutes = 0)"
            " OR (kind IN ('reserve', 'release', 'charge') AND payment_id IS NULL"
            " AND referral_id IS NULL AND bonus_minutes BETWEEN 0 AND minutes)"
            " OR (kind = 'referral' AND payment_id IS NULL AND referral_id IS NOT NULL"
            " AND lecture_id IS NULL AND bonus_minutes = minutes)",
        )


def downgrade() -> None:
    # Version 0011 cannot represent a credited or spent bonus. Refuse silent loss.
    if op.get_bind().scalar(
        sa.text("SELECT 1 FROM sandbox_entries WHERE bonus_minutes > 0 LIMIT 1")
    ):
        raise RuntimeError("Cannot downgrade a ledger containing referral minutes")
    with op.batch_alter_table("sandbox_entries") as batch:
        batch.drop_constraint(op.f("ck_sandbox_entries_kind"), type_="check")
        batch.drop_constraint("uq_sandbox_entries_referral_credit", type_="unique")
        batch.drop_column("bonus_minutes")
        batch.drop_column("referral_id")
        batch.create_check_constraint(
            op.f("ck_sandbox_entries_kind"),
            "(kind IN ('activate', 'renew') AND payment_id IS NOT NULL)"
            " OR (kind IN ('reserve', 'release', 'charge') AND payment_id IS NULL)",
        )
    with op.batch_alter_table("registration_codes") as batch:
        batch.drop_constraint(op.f("fk_registration_codes_referrer_id_users"), type_="foreignkey")
        batch.drop_column("referrer_id")
    op.drop_table("referrals")
    op.drop_table("referral_links")
