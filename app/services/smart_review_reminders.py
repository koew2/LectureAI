"""Opt-in private Telegram reminders, claimed once per student's local day."""

import logging
from datetime import UTC, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo, available_timezones

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram import LinkPreviewOptions
from telegram.error import TelegramError

from app.core.config import Settings
from app.models import User
from app.services.checkout import utc
from app.services.smart_review import due_count
from app.services.telegram import TelegramService
from app.services.telegram_link import allowed_chat, enabled
from app.smart_review_models import ReviewReminder
from app.telegram_models import TelegramLink

logger = logging.getLogger(__name__)
TIME_ZONES = available_timezones()


class Reminder(BaseModel):
    configured: bool
    linked: bool
    allowed: bool
    enabled: bool
    time_zone: str | None
    send_time: str


def zone(name: str) -> ZoneInfo:
    if name not in TIME_ZONES:
        raise HTTPException(422, "Выбери часовой пояс из списка.")
    return ZoneInfo(name)


def _next(reminder: ReviewReminder, now: datetime) -> datetime:
    """Rebuild the local wall clock daily, including changes in UTC offset."""
    tz = zone(reminder.time_zone)
    today = now.astimezone(tz).date()
    last = reminder.last_attempt_at
    target = datetime.combine(today, time.fromisoformat(reminder.send_time), tz)
    if target.astimezone(UTC) <= now or (last and utc(last).astimezone(tz).date() >= today):
        target += timedelta(days=1)
    return target.astimezone(UTC)


def _status(
    settings: Settings, link: TelegramLink | None, reminder: ReviewReminder | None
) -> Reminder:
    paired = bool(link and link.chat_id and link.chat_id > 0 and link.linked_at)
    return Reminder(
        configured=enabled(settings),
        linked=paired,
        allowed=bool(paired and link and link.chat_id and allowed_chat(settings, link.chat_id)),
        enabled=bool(paired and link and reminder and reminder.generation == link.generation),
        time_zone=reminder.time_zone if reminder else None,
        send_time=reminder.send_time if reminder else "18:00",
    )


async def preferences(session: AsyncSession, user_id: UUID, settings: Settings) -> Reminder:
    link = await session.get(TelegramLink, user_id)
    return _status(settings, link, await session.get(ReviewReminder, user_id))


async def save_preferences(
    session: AsyncSession,
    user_id: UUID,
    settings: Settings,
    opt_in: bool,
    send_time: str,
    time_zone: str,
    now: datetime,
) -> Reminder:
    zone(time_zone)
    link = await session.get(TelegramLink, user_id, with_for_update=True)
    reminder = await session.get(ReviewReminder, user_id, with_for_update=True)
    status = _status(settings, link, reminder)
    if opt_in and not status.allowed:
        if not status.linked:
            raise HTTPException(409, "Сначала подключи Telegram в личном кабинете.")
        raise HTTPException(403, "Напоминания для этого чата пока недоступны.")
    if reminder is None:
        if not opt_in:
            return status
        reminder = ReviewReminder(user_id=user_id)
        session.add(reminder)
    reminder.send_time = send_time
    reminder.time_zone = time_zone
    reminder.generation = link.generation if link and opt_in else None
    reminder.next_at = _next(reminder, now) if opt_in else None
    await session.commit()
    return _status(settings, link, reminder)


async def notify_reviews(service: TelegramService, now: datetime) -> None:
    """Run only inside the existing bot, with its private-chat allowlist."""
    settings = service.settings
    if not enabled(settings):
        return
    stmt = (
        select(ReviewReminder, TelegramLink.chat_id)
        .join(TelegramLink, TelegramLink.user_id == ReviewReminder.user_id)
        .join(User, User.id == ReviewReminder.user_id)
        .where(
            ReviewReminder.next_at <= now,
            ReviewReminder.generation == TelegramLink.generation,
            TelegramLink.chat_id > 0,
            TelegramLink.linked_at.is_not(None),
            User.is_active.is_(True),
        )
        .order_by(ReviewReminder.next_at)
        .limit(1)
        .with_for_update(of=(TelegramLink, ReviewReminder), skip_locked=True)
    )
    if settings.telegram_test_chat_id is not None:
        stmt = stmt.where(TelegramLink.chat_id == settings.telegram_test_chat_id)
    for _ in range(20):
        async with service.factory() as session:
            row = (await session.execute(stmt)).first()
            if not row:
                return
            reminder, chat_id = row
            if not chat_id or not allowed_chat(settings, chat_id) or not reminder.next_at:
                return
            tz = zone(reminder.time_zone)
            local_date = now.astimezone(tz).date()
            last = reminder.last_attempt_at
            scheduled = utc(reminder.next_at)
            reminder.next_at = _next(reminder, now)
            # A restart must not send yesterday's message or wake someone at night.
            if (
                now - scheduled > timedelta(minutes=15)
                or scheduled.astimezone(tz).date() != local_date
                or (last and utc(last).astimezone(tz).date() >= local_date)
            ):
                await session.commit()
                continue
            count = await due_count(session, reminder.user_id, now)
            if not count:
                await session.commit()
                continue
            # Telegram cannot deduplicate an ambiguous network timeout. Commit the
            # claim before transport and never resend the same day's notification.
            reminder.last_attempt_at = now
            await session.commit()
        try:
            await service.bot.send_message(
                chat_id=chat_id,
                text=f"Карточек к повторению — {count}.\n{service.site}/#study/smart/review",
                protect_content=True,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except TelegramError as exc:
            logger.warning("Review reminder failed (%s)", type(exc).__name__)
