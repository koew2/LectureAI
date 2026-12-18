"""Confirmed invitations. Spendable minutes live exclusively in sandbox_entries."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base


class ReferralLink(Base):
    """Public, random handles stay valid across sign-ins and JWT key rotations."""

    __tablename__ = "referral_links"

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    code: Mapped[str] = mapped_column(String(32), unique=True)


class Referral(Base):
    """Only a successful email challenge can create a referral for a new user."""

    __tablename__ = "referrals"
    __table_args__ = (
        CheckConstraint("referrer_id <> invitee_id", name="distinct_users"),
        CheckConstraint("bonus_minutes > 0", name="positive_minutes"),
        Index("ix_referrals_referrer", "referrer_id", "rewarded_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    referrer_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    invitee_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True
    )
    bonus_minutes: Mapped[int]
    count_trial: Mapped[bool]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    rewarded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
