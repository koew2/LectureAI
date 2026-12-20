"""Telegram transport for ordinary LectureAI uploads, checkout and progress."""

import hashlib
import logging
import re
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
from fastapi import HTTPException
from sqlalchemy import or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from telegram import (
    Bot,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    Update,
)
from telegram.error import BadRequest, Forbidden, TelegramError

from app.checkout_models import Quote
from app.core.config import Settings
from app.models import AudioFile, LectureStatus, Summary, User
from app.services.billing import account_info
from app.services.checkout import lock_file, offer, start_with_minutes, utc
from app.services.quotes import store_quote
from app.services.rate_limit import RateLimiter
from app.services.telegram_link import TELEGRAM_MAX_BYTES, allowed_chat, claim_link, disconnect
from app.services.telegram_media import download
from app.telegram_models import TelegramLink, TelegramUpload

logger = logging.getLogger(__name__)
_LINK = "Открой Telegram в личном кабинете LectureAI и создай ссылку для подключения."
_STATUS = {
    LectureStatus.pending: "Запись в очереди. Пришлю результат сюда. Проверить статус — /status.",
    LectureStatus.processing: "Идёт обработка. Пришлю результат сюда.",
    LectureStatus.needs_review: "Проверь язык расшифровки в личном кабинете.",
    LectureStatus.failed: "Не удалось обработать запись. Повтори попытку в личном кабинете.",
    LectureStatus.completed: "Готово! Конспект и карточки доступны в личном кабинете.",
}
_FINAL = (LectureStatus.completed, LectureStatus.failed, LectureStatus.needs_review)


async def _linked(
    session: AsyncSession, chat_id: int, *, lock: bool = False
) -> TelegramLink | None:
    stmt = (
        select(TelegramLink)
        .join(User)
        .where(TelegramLink.chat_id == chat_id, User.is_active.is_(True))
        .execution_options(populate_existing=True)
    )
    if lock:
        stmt = stmt.with_for_update(of=TelegramLink)
    link: TelegramLink | None = await session.scalar(stmt)
    return link


class TelegramService:
    def __init__(
        self,
        settings: Settings,
        factory: async_sessionmaker[AsyncSession],
        limiter: RateLimiter,
        bot: Bot,
        http: httpx.AsyncClient,
    ) -> None:
        self.settings = settings
        self.factory = factory
        self.bot = bot
        self.http = http
        self.limiter = limiter
        self.limit = min(TELEGRAM_MAX_BYTES, settings.max_upload_bytes)
        self.site = settings.telegram_public_url.rstrip("/")

    async def _send(
        self, chat_id: int, text: str, markup: InlineKeyboardMarkup | None = None
    ) -> None:
        if allowed_chat(self.settings, chat_id):
            await self.bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=markup,
                protect_content=True,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )

    def _explain(self, status: int) -> str:
        return {
            402: "Не хватает минут. Проверь баланс в кабинете и повтори подтверждение.",
            403: _LINK,
            404: "Запись недоступна. Проверь кабинет или отправь файл снова.",
            409: "Проверь статус записи и свободное место в кабинете.",
            413: f"Лимит бота — {self.limit / 1_000_000:g} МБ. Загрузи файл через сайт.",
            415: "Пришли голосовое сообщение или файл MP3, M4A, WAV или OGG.",
            422: "Не удалось прочитать аудио. Проверь формат, размер и длительность файла.",
            429: "Слишком много попыток. Попробуй позже.",
            507: "Не хватает места на сервере. Попробуй позже.",
        }.get(status, "Сервис временно недоступен. Проверь /status и повтори попытку.")

    async def handle(self, update_data: Update) -> None:
        """Only private messages from the chat owner may link, upload or confirm."""
        message = update_data.message
        query = update_data.callback_query
        user = update_data.effective_user
        chat = update_data.effective_chat
        if (
            not (message or query)
            or not user
            or user.is_bot
            or not chat
            or chat.type != "private"
            or chat.id != user.id
            or not allowed_chat(self.settings, chat.id)
        ):
            return
        try:
            if query:
                # An expired callback ID must not prevent checking a repeated update.
                with suppress(BadRequest):
                    await self.bot.answer_callback_query(callback_query_id=query.id)
                await self._confirm(chat.id, query.data or "")
            elif message:
                await self._message(message, user.username)
            return
        except HTTPException as exc:
            problem = exc.status_code
        except Forbidden:
            return
        except (httpx.HTTPError, TelegramError, SQLAlchemyError, OSError) as exc:
            # HTTP errors can contain the token-bearing file URL.
            logger.warning("Telegram request failed (%s)", type(exc).__name__)
            problem = 503
        await self._send(chat.id, f"{self._explain(problem)}\n{self.site}")

    async def _message(self, message: Message, username: str | None) -> None:
        chat_id = message.chat_id
        command = (message.text or "").strip()
        start = re.fullmatch(r"/start ([A-Za-z0-9_-]{43})", command)
        if start and not message.forward_origin and not message.via_bot:
            async with self.factory() as session:
                code = await claim_link(session, self.settings, start[1], chat_id, username)
            text = (
                f"Код подключения — {code}. Введи его только в своём кабинете LectureAI. "
                "Никому не сообщай код. Если ты не запрашивал привязку, проигнорируй его."
                if code
                else "Ссылка недействительна или чат уже подключён. Проверь кабинет."
            )
            await self._send(chat_id, text)
            return
        async with self.factory() as session:
            link = await _linked(session, chat_id, lock=command == "/unlink")
            if not link or not link.linked_at:
                raise HTTPException(403)
            if int(message.date.timestamp()) < int(utc(link.linked_at).timestamp()):
                return  # Do not import a backlog from before this account was linked.
            generation = link.generation
            if command == "/unlink" and not message.forward_origin:
                disconnect(link)
                await session.commit()
        if command == "/unlink" and not message.forward_origin:
            await self._send(chat_id, "Telegram отключён. Лекции остались в кабинете.")
        elif command == "/status":
            await self._status(chat_id, generation)
        elif command:
            await self._send(
                chat_id,
                f"{self._explain(415)} Лимит — {self.limit / 1_000_000:g} МБ.\n"
                "Последняя запись — /status. Отключить Telegram — /unlink.",
            )
        else:
            await self._upload(message, link.user_id, generation)

    async def _upload(self, message: Message, user_id: UUID, generation: UUID) -> None:
        chat_id = message.chat_id
        # A private chat message is stable across redeliveries of an update.
        key = hashlib.sha256(f"{chat_id}:{message.message_id}".encode()).hexdigest()[:32]
        async with self.factory() as session:
            if await session.get(TelegramUpload, key):
                return
        if self.settings.rate_limit_enabled:
            await self.limiter.check("upload", str(user_id), self.settings.uploads_per_hour, 3600)
        file, size = await download(message, self.bot, self.http, self.limit)
        async with self.factory() as session:

            async def register(file_id: UUID) -> None:
                # The user can unlink during a slow download or duration measurement.
                current = await _linked(session, chat_id, lock=True)
                if not current or current.generation != generation or current.user_id != user_id:
                    raise HTTPException(403)
                if await session.get(TelegramUpload, key):
                    raise _Duplicate
                session.add(
                    TelegramUpload(
                        message_key=key, user_id=user_id, generation=generation, file_id=file_id
                    )
                )

            try:
                await store_quote(
                    session,
                    self.settings,
                    user_id,
                    file,
                    size,
                    self.settings.whisper_language or "auto",
                    None,
                    register=register,
                )
            except _Duplicate:
                return
            finally:
                await file.close()
        await self._status(chat_id, generation, key)

    async def _confirm(self, chat_id: int, data: str) -> None:
        match = re.fullmatch(r"minutes:([0-9a-f]{32})", data)
        if not match or self.settings.billing_mode == "off":
            raise HTTPException(404)
        key = match[1]
        async with self.factory() as session:
            link = await _linked(session, chat_id)
            receipt = await session.get(TelegramUpload, key)
            if (
                not link
                or not receipt
                or receipt.user_id != link.user_id
                or receipt.generation != link.generation
            ):
                raise HTTPException(404)
            if self.settings.rate_limit_enabled:
                await self.limiter.check("billing", str(link.user_id), 40, 60)
            # Preserve the shared lock order: lecture, quote, link, then balance.
            await lock_file(session, receipt.user_id, receipt.file_id)
            current = await _linked(session, chat_id, lock=True)
            if not current or current.generation != receipt.generation:
                raise HTTPException(403)
            await start_with_minutes(session, self.settings, receipt.user_id, receipt.file_id)
        await self._status(chat_id, receipt.generation, key)

    async def _status(self, chat_id: int, generation: UUID, key: str | None = None) -> None:
        async with self.factory() as session:
            link = await _linked(session, chat_id)
            if not link or link.generation != generation:
                return
            stmt = select(TelegramUpload).where(
                TelegramUpload.user_id == link.user_id, TelegramUpload.generation == generation
            )
            if key:
                stmt = stmt.where(TelegramUpload.message_key == key)
            receipt = await session.scalar(stmt.order_by(TelegramUpload.created_at.desc()).limit(1))
            if not receipt:
                text, markup = "Пока нет записей из этого чата. Пришли аудио или голосовое.", None
            else:
                text, markup = await self._describe(session, receipt)
        await self._send(chat_id, text, markup)

    async def _describe(
        self, session: AsyncSession, receipt: TelegramUpload
    ) -> tuple[str, InlineKeyboardMarkup | None]:
        lecture = await session.scalar(
            select(AudioFile).where(
                AudioFile.id == receipt.file_id, AudioFile.user_id == receipt.user_id
            )
        )
        if lecture:
            return await self._result(session, lecture), None
        quote = await session.scalar(
            select(Quote).where(Quote.id == receipt.file_id, Quote.user_id == receipt.user_id)
        )
        if not quote or utc(quote.expires_at) <= datetime.now(UTC):
            return "Время подтверждения истекло. Отправь файл снова.", None
        if quote.state != "ready":
            return f"Проверь оплату в личном кабинете.\n{self.site}", None
        minutes = offer(quote, self.settings).minutes
        account = await account_info(session, self.settings, quote.user_id, history=False)
        info = "У тебя безлимитный доступ."
        if not account["unlimited"]:
            available = account["minutes_available"]
            info = (
                f"Доступно {available} мин. При запуске зарезервируем {minutes} мин. "
                "Спишем их только после успешной обработки."
                if available >= minutes
                else f"Не хватает минут. Доступно {available} из {minutes}. Проверь баланс."
            )
        button = InlineKeyboardButton(
            "Начать обработку", callback_data=f"minutes:{receipt.message_key}"
        )
        return (
            f"{quote.filename} · {minutes} мин.\n{info}\n{self.site}",
            InlineKeyboardMarkup([[button]]),
        )

    async def _result(self, session: AsyncSession, lecture: AudioFile) -> str:
        status = LectureStatus.processing if lecture.awaiting_capture else lecture.status
        text = f"{lecture.filename or 'Лекция'}\n{_STATUS[status]}"
        if status == LectureStatus.completed:
            summary = await session.scalar(select(Summary).where(Summary.file_id == lecture.id))
            if summary:
                for point in summary.key_points_json[:2]:
                    text += f"\n• {point[:400]}"
        return f"{text}\n{self.site}/#study/lecture/{lecture.id}/summary"

    async def notify(self) -> None:
        """Recover pending terminal results, including those finished during a bot restart."""
        for _ in range(12):
            async with self.factory() as session:
                now = datetime.now(UTC)
                stmt = (
                    select(TelegramUpload, AudioFile, TelegramLink.chat_id)
                    .join_from(TelegramUpload, AudioFile, AudioFile.id == TelegramUpload.file_id)
                    .join_from(TelegramUpload, User, User.id == TelegramUpload.user_id)
                    .join_from(User, TelegramLink, TelegramLink.user_id == User.id)
                    .where(
                        User.is_active.is_(True),
                        TelegramLink.chat_id.is_not(None),
                        TelegramLink.generation == TelegramUpload.generation,
                        AudioFile.user_id == TelegramUpload.user_id,
                        AudioFile.status.in_(_FINAL),
                        AudioFile.awaiting_capture.is_(False),
                        or_(
                            TelegramUpload.notified_at.is_(None),
                            TelegramUpload.notified_at < AudioFile.updated_at,
                        ),
                        or_(TelegramUpload.retry_at.is_(None), TelegramUpload.retry_at <= now),
                    )
                    .order_by(AudioFile.updated_at)
                    .limit(1)
                    .with_for_update(of=TelegramUpload, skip_locked=True)
                )
                if self.settings.telegram_test_chat_id is not None:
                    stmt = stmt.where(TelegramLink.chat_id == self.settings.telegram_test_chat_id)
                row = (await session.execute(stmt)).first()
                if not row:
                    return
                receipt, lecture, chat_id = row
                if not chat_id or not allowed_chat(self.settings, chat_id):
                    return
                same_file = update(TelegramUpload).where(
                    TelegramUpload.user_id == receipt.user_id,
                    TelegramUpload.generation == receipt.generation,
                    TelegramUpload.file_id == receipt.file_id,
                )
                await session.execute(same_file.values(retry_at=now + timedelta(minutes=2)))
                text = await self._result(session, lecture)
                await session.commit()
                try:
                    await self._send(chat_id, text)
                except Forbidden:
                    pass  # The owner blocked the bot. Never retry this notification.
                except TelegramError as exc:
                    logger.warning("Telegram notification postponed (%s)", type(exc).__name__)
                    continue
                await session.execute(
                    same_file.values(notified_at=lecture.updated_at, retry_at=None)
                )
                await session.commit()


class _Duplicate(Exception):
    """Another consumer stored this update between the preflight and the file commit."""
