"""Invitation codes, registration attribution and private aggregate statistics."""

from datetime import UTC
from secrets import token_urlsafe
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models import User
from app.referral_models import Referral, ReferralLink


async def _link(session: AsyncSession, user_id: UUID) -> str:
    stmt = select(ReferralLink.code).where(ReferralLink.user_id == user_id)
    code = await session.scalar(stmt)
    if code is None:
        # Two tabs opening the cabinet must always see the same permanent link.
        insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else postgres_insert
        await session.execute(
            insert(ReferralLink)
            .values(user_id=user_id, code=token_urlsafe(24))
            .on_conflict_do_nothing(index_elements=[ReferralLink.user_id])
        )
        code = (await session.scalars(stmt)).one()
    return code


async def resolve_referrer(
    session: AsyncSession, settings: Settings, code: str | None, email: str
) -> UUID | None:
    if code is None:
        return None
    if settings.billing_mode == "off":
        raise HTTPException(400, "Invalid referral code")
    owner = await session.scalar(
        select(User)
        .join(ReferralLink, ReferralLink.user_id == User.id)
        .where(ReferralLink.code == code, User.is_active.is_(True))
    )
    if owner is None or owner.email == email:
        raise HTTPException(400, "Invalid referral code")
    return owner.id


async def referral_info(session: AsyncSession, settings: Settings, user_id: UUID) -> dict[str, Any]:
    if settings.billing_mode == "off":
        return {"enabled": False}
    code = await _link(session, user_id)
    total, rewarded, earned = (
        await session.execute(
            select(
                func.count(Referral.id),
                func.count(Referral.rewarded_at),
                func.sum(Referral.bonus_minutes).filter(Referral.rewarded_at.is_not(None)),
            ).where(Referral.referrer_id == user_id)
        )
    ).one()
    incoming = await session.scalar(select(Referral).where(Referral.invitee_id == user_id))
    received = None
    if incoming is not None:
        when = incoming.rewarded_at
        received = {
            "bonus_minutes": incoming.bonus_minutes,
            "count_trial": incoming.count_trial,
            "rewarded_at": when.replace(tzinfo=when.tzinfo or UTC) if when else None,
        }
    return {
        "enabled": True,
        "code": code,
        "bonus_minutes": settings.referral_bonus_minutes,
        "count_trial": settings.referral_count_trial,
        "invited_count": total,
        "rewarded_count": rewarded,
        "earned_minutes": earned or 0,
        "received": received,
    }
