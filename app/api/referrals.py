"""A student's own invitation link and stats, without classmates' personal data."""

from typing import Any

from fastapi import APIRouter, Response

from app.api.deps import CurrentUser, SessionDep, SettingsDep
from app.services.referrals import referral_info

router = APIRouter(prefix="/referrals", tags=["Referrals"])


@router.get("")
async def dashboard(
    user: CurrentUser, session: SessionDep, settings: SettingsDep, response: Response
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "private, no-store"
    result = await referral_info(session, settings, user.id)
    await session.commit()
    return result
