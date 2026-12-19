"""Spaced repetition is available to every signed-in student."""

from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.api.deps import CurrentUser, SessionDep, SettingsDep
from app.services.smart_review import Queue, Rating, queue, rate
from app.services.smart_review_reminders import Reminder, preferences, save_preferences, zone


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(
    prefix="/smart/review", tags=["Spaced repetition"], dependencies=[Depends(_private)]
)


class RatingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rating: Rating
    version: int = Field(strict=True, ge=0, le=2_147_483_647)


class ReminderInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool
    time_zone: str = Field(min_length=1, max_length=80)
    send_time: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


@router.get("")
async def today(
    user: CurrentUser, session: SessionDep, time_zone: str = Query("UTC", max_length=80)
) -> Queue:
    return await queue(session, user.id, zone(time_zone), datetime.now(UTC))


@router.post("/{card_id}/answers")
async def review(
    card_id: UUID,
    body: RatingInput,
    user: CurrentUser,
    session: SessionDep,
    time_zone: str = Query("UTC", max_length=80),
) -> Queue:
    tz = zone(time_zone)
    await rate(session, user.id, card_id, body.version, body.rating, datetime.now(UTC))
    return await queue(session, user.id, tz, datetime.now(UTC))


@router.get("/reminder")
async def reminder(user: CurrentUser, session: SessionDep, settings: SettingsDep) -> Reminder:
    return await preferences(session, user.id, settings)


@router.put("/reminder")
async def update_reminder(
    body: ReminderInput, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> Reminder:
    return await save_preferences(
        session, user.id, settings, body.enabled, body.send_time, body.time_zone, datetime.now(UTC)
    )
