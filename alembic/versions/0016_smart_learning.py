"""smart learning

Revision ID: 0016_smart_learning
Revises: 0015_telegram
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0016_smart_learning"
down_revision: str | Sequence[str] | None = "0015_telegram"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "smart_oral_exams",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=True),
        sa.Column("subject_name", sa.String(length=80), nullable=False),
        sa.Column("lecture_id", sa.Uuid(), nullable=False),
        sa.Column("summary_id", sa.Uuid(), nullable=False),
        sa.Column("difficulty", sa.String(length=8), nullable=False),
        sa.Column("ticket", sa.Text(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=True),
        sa.Column("followup", sa.Text(), nullable=True),
        sa.Column("second_answer", sa.Text(), nullable=True),
        sa.Column(
            "feedback",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("plan", sa.String(length=12), nullable=True),
        sa.Column("job_id", sa.Uuid(), nullable=True),
        sa.Column("processing", sa.Boolean(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("audio", sa.LargeBinary(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "difficulty IN ('easy', 'normal', 'strict')",
            name=op.f("ck_smart_oral_exams_difficulty"),
        ),
        sa.CheckConstraint(
            "audio IS NULL OR job_id IS NOT NULL", name=op.f("ck_smart_oral_exams_temporary_audio")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_smart_oral_exams_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_smart_oral_exams")),
        sa.UniqueConstraint("user_id", "request_id", name=op.f("uq_smart_oral_exams_user_id")),
    )
    op.create_index(
        op.f("ix_smart_oral_exams_expires_at"), "smart_oral_exams", ["expires_at"], unique=False
    )
    op.create_index(
        "ix_smart_oral_usage", "smart_oral_exams", ["user_id", "plan", "completed_at"], unique=False
    )
    op.create_table(
        "smart_review_answers",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("card_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("rating", sa.String(length=10), nullable=False),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_smart_review_answers_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "user_id", "card_id", "version", name=op.f("pk_smart_review_answers")
        ),
    )
    op.create_index(
        "ix_smart_review_history", "smart_review_answers", ["user_id", "answered_at"], unique=False
    )
    op.create_table(
        "smart_review_reminders",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("generation", sa.Uuid(), nullable=True),
        sa.Column("time_zone", sa.String(length=80), nullable=False),
        sa.Column("send_time", sa.String(length=5), nullable=False),
        sa.Column("next_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_smart_review_reminders_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_smart_review_reminders")),
    )
    op.create_index(
        op.f("ix_smart_review_reminders_next_at"),
        "smart_review_reminders",
        ["next_at"],
        unique=False,
    )
    op.create_table(
        "smart_tutor_threads",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("scope", sa.String(length=10), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=True),
        sa.Column(
            "lecture_ids",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column("title", sa.String(length=180), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["subject_id"],
            ["subjects.id"],
            name=op.f("fk_smart_tutor_threads_subject_id_subjects"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_smart_tutor_threads_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_smart_tutor_threads")),
    )
    op.create_index(
        op.f("ix_smart_tutor_threads_user_id"), "smart_tutor_threads", ["user_id"], unique=False
    )
    op.create_table(
        "smart_plans",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("source", sa.String(length=10), nullable=False),
        sa.Column("source_name", sa.String(length=80), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=True),
        sa.Column("exam_id", sa.Uuid(), nullable=True),
        sa.Column("goal", sa.String(length=180), nullable=False),
        sa.Column("exam_date", sa.Date(), nullable=False),
        sa.Column("minutes_per_day", sa.Integer(), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "source IN ('subject', 'unfiled', 'exam')", name=op.f("ck_smart_plans_source")
        ),
        sa.CheckConstraint(
            "minutes_per_day BETWEEN 5 AND 1440", name=op.f("ck_smart_plans_daily_minutes")
        ),
        sa.ForeignKeyConstraint(
            ["exam_id"],
            ["exams.id"],
            name=op.f("fk_smart_plans_exam_id_exams"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["subject_id"],
            ["subjects.id"],
            name=op.f("fk_smart_plans_subject_id_subjects"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_smart_plans_user_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_smart_plans")),
    )
    op.create_index(op.f("ix_smart_plans_user_id"), "smart_plans", ["user_id"], unique=False)
    op.create_table(
        "smart_tutor_turns",
        sa.Column("thread_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=False),
        sa.Column(
            "sources",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["thread_id"],
            ["smart_tutor_threads.id"],
            name=op.f("fk_smart_tutor_turns_thread_id_smart_tutor_threads"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("thread_id", "request_id", name=op.f("pk_smart_tutor_turns")),
        sa.UniqueConstraint("thread_id", "position", name="uq_smart_tutor_position"),
    )
    op.create_table(
        "smart_plan_completions",
        sa.Column("plan_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("lecture_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("minutes", sa.Integer(), nullable=False),
        sa.Column("completed_on", sa.Date(), nullable=True),
        sa.ForeignKeyConstraint(
            ["lecture_id"],
            ["audio_files.id"],
            name=op.f("fk_smart_plan_completions_lecture_id_audio_files"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["plan_id"],
            ["smart_plans.id"],
            name=op.f("fk_smart_plan_completions_plan_id_smart_plans"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("plan_id", "task_id", name=op.f("pk_smart_plan_completions")),
    )
    op.create_table(
        "smart_review_cards",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("card_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("interval_minutes", sa.Integer(), nullable=False),
        sa.Column("streak", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["card_id"],
            ["flashcards.id"],
            name=op.f("fk_smart_review_cards_card_id_flashcards"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_smart_review_cards_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", "card_id", name=op.f("pk_smart_review_cards")),
    )


def downgrade() -> None:
    op.drop_table("smart_review_cards")
    op.drop_table("smart_plan_completions")
    op.drop_table("smart_tutor_turns")
    op.drop_index(op.f("ix_smart_plans_user_id"), table_name="smart_plans")
    op.drop_table("smart_plans")
    op.drop_index(op.f("ix_smart_tutor_threads_user_id"), table_name="smart_tutor_threads")
    op.drop_table("smart_tutor_threads")
    op.drop_index(op.f("ix_smart_review_reminders_next_at"), table_name="smart_review_reminders")
    op.drop_table("smart_review_reminders")
    op.drop_index("ix_smart_review_history", table_name="smart_review_answers")
    op.drop_table("smart_review_answers")
    op.drop_index("ix_smart_oral_usage", table_name="smart_oral_exams")
    op.drop_index(op.f("ix_smart_oral_exams_expires_at"), table_name="smart_oral_exams")
    op.drop_table("smart_oral_exams")
