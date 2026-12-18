"""Pair a signed-in browser with a private Telegram chat in both directions."""

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models import User
from app.services.checkout import utc
from app.telegram_models import TelegramLink

LINK_LIFETIME = timedelta(minutes=10)
TELEGRAM_MAX_BYTES = 20_000_000


def enabled(settings: Settings) -> bool:
    return bool(settings.telegram_bot_username and settings.telegram_public_url)


def allowed_chat(settings: Settings, chat_id: int) -> bool:
    return enabled(settings) and settings.telegram_test_chat_id in (None, chat_id)


def expires(link: TelegramLink | None) -> datetime | None:
    if link and link.expires_at and utc(link.expires_at) > datetime.now(UTC):
        return utc(link.expires_at)
    return None


def disconnect(link: TelegramLink) -> None:
    # Changing generation invalidates past callbacks and unsent notifications.
    link.generation = uuid4()
    link.chat_id = link.pending_chat_id = None
    link.username = None
    link.linked_at = link.expires_at = None
    link.start_digest = link.code_digest = None
    link.attempts_left = 0


def _code_digest(settings: Settings, link: TelegramLink, code: str) -> str:
    return hmac.new(
        settings.jwt_secret.get_secret_value().encode(),
        f"telegram:{link.generation}:{link.pending_chat_id}:{code}".encode(),
        hashlib.sha256,
    ).hexdigest()


async def new_link(session: AsyncSession, user_id: UUID) -> tuple[TelegramLink, str]:
    link = await session.get(TelegramLink, user_id, with_for_update=True)
    if link is None:
        # Serialize first-time inserts only. An upload locks an existing link before
        # the user's balance, so an active link must never take these locks in reverse.
        await session.execute(
            select(User.id).where(User.id == user_id).with_for_update(key_share=True)
        )
        link = await session.get(TelegramLink, user_id, with_for_update=True)
    if link is None:
        link = TelegramLink(user_id=user_id)
        session.add(link)
    if link.chat_id:
        raise HTTPException(409, "Сначала отключи текущий аккаунт Telegram.")
    disconnect(link)
    token = secrets.token_urlsafe(32)
    link.start_digest = hashlib.sha256(token.encode()).hexdigest()
    link.expires_at = datetime.now(UTC) + LINK_LIFETIME
    await session.commit()
    return link, token


async def claim_link(
    session: AsyncSession, settings: Settings, token: str, chat_id: int, username: str | None
) -> str | None:
    """Consume /start once. The browser must prove possession of a second secret."""
    if not allowed_chat(settings, chat_id):
        return None
    link = await session.scalar(
        select(TelegramLink)
        .join(User)
        .where(
            TelegramLink.start_digest == hashlib.sha256(token.encode()).hexdigest(),
            TelegramLink.chat_id.is_(None),
            User.is_active.is_(True),
        )
        .with_for_update(of=TelegramLink)
    )
    if not link or not expires(link):
        return None
    if await session.scalar(select(TelegramLink.user_id).where(TelegramLink.chat_id == chat_id)):
        return None
    link.start_digest = None
    link.pending_chat_id = chat_id
    link.username = username
    code = f"{secrets.randbelow(1_000_000):06}"
    link.code_digest = _code_digest(settings, link, code)
    link.attempts_left = 5
    await session.commit()
    return code


async def confirm_link(
    session: AsyncSession, settings: Settings, user_id: UUID, code: str
) -> TelegramLink:
    link = await session.get(TelegramLink, user_id, with_for_update=True)
    if not link or not expires(link):
        raise HTTPException(410, "Ссылка недействительна. Создай новую в кабинете.")
    if not link.pending_chat_id or not link.code_digest:
        raise HTTPException(400, "Сначала открой бота по ссылке и нажми «Старт».")
    if not hmac.compare_digest(link.code_digest, _code_digest(settings, link, code)):
        link.attempts_left -= 1
        if not link.attempts_left:
            disconnect(link)
        await session.commit()
        if not link.attempts_left:
            raise HTTPException(410, "Попытки закончились. Создай новую ссылку.")
        raise HTTPException(400, f"Неверный код. Осталось попыток — {link.attempts_left}.")
    link.chat_id = link.pending_chat_id
    link.linked_at = datetime.now(UTC)
    link.pending_chat_id = link.code_digest = link.expires_at = None
    link.attempts_left = 0
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "Этот чат уже подключён к другому аккаунту.") from None
    return link
