"""Browser-side Telegram pairing. No Telegram credentials are required by the API."""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import CurrentUser, SessionDep, SettingsDep
from app.services.rate_limit import get_rate_limiter
from app.services.telegram_link import (
    TELEGRAM_MAX_BYTES,
    confirm_link,
    disconnect,
    enabled,
    expires,
    new_link,
)
from app.telegram_models import TelegramLink


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/telegram", tags=["Telegram"], dependencies=[Depends(_private)])


class LinkStatus(BaseModel):
    enabled: bool
    linked: bool
    username: str | None
    bot_username: str | None
    max_bytes: int
    expires_at: datetime | None
    awaiting_code: bool


class LinkChallenge(LinkStatus):
    url: str


class ConfirmCode(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(pattern=r"^[0-9]{6}$")


def _status(settings: SettingsDep, link: TelegramLink | None) -> LinkStatus:
    deadline = expires(link)
    return LinkStatus(
        enabled=enabled(settings),
        linked=bool(link and link.chat_id),
        username=link.username if link and (link.chat_id or deadline) else None,
        bot_username=settings.telegram_bot_username or None,
        max_bytes=min(TELEGRAM_MAX_BYTES, settings.max_upload_bytes),
        expires_at=deadline,
        awaiting_code=bool(link and deadline and link.pending_chat_id),
    )


async def _check(request: Request, user: CurrentUser, settings: SettingsDep) -> None:
    if not enabled(settings):
        raise HTTPException(503, "Бот ещё не настроен.")
    if settings.rate_limit_enabled:
        await get_rate_limiter(request).check("telegram-link", str(user.id), 12, 60)


@router.get("")
async def status(user: CurrentUser, session: SessionDep, settings: SettingsDep) -> LinkStatus:
    return _status(settings, await session.get(TelegramLink, user.id))


@router.post("/link", dependencies=[Depends(_check)])
async def link_bot(user: CurrentUser, session: SessionDep, settings: SettingsDep) -> LinkChallenge:
    link, token = await new_link(session, user.id)
    return LinkChallenge(
        **_status(settings, link).model_dump(),
        url=f"https://t.me/{settings.telegram_bot_username}?start={token}",
    )


@router.post("/confirm", dependencies=[Depends(_check)])
async def confirm(
    body: ConfirmCode, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> LinkStatus:
    return _status(settings, await confirm_link(session, settings, user.id, body.code))


@router.delete("")
async def unlink(user: CurrentUser, session: SessionDep, settings: SettingsDep) -> LinkStatus:
    link = await session.get(TelegramLink, user.id, with_for_update=True)
    if link:
        disconnect(link)
        await session.commit()
    return _status(settings, link)
