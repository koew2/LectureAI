"""Plan checks for new study activities, independent of legacy minute balances."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.services.billing import active_plan

TIERS = ("free", "student", "pro")


def tier_meets(plan: str, minimum: str) -> bool:
    return plan in TIERS and minimum in TIERS and TIERS.index(plan) >= TIERS.index(minimum)


def oral_limit(settings: Settings, plan: str) -> int | None:
    return {
        "free": settings.smart_oral_free_limit,
        "student": settings.smart_oral_student_limit,
        "pro": settings.smart_oral_pro_limit,
    }.get(plan, 0)


async def allows_smart(
    session: AsyncSession, settings: Settings, user_id: UUID, minimum: str
) -> bool:
    plan, _ = await active_plan(session, settings, user_id)
    return tier_meets(plan, minimum)
