"""One upload, one processing attempt at a time, at most one successful purchase."""

import asyncio
import logging
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.billing_models import SandboxQuestion
from app.checkout_models import Payment, Quote
from app.core.config import Settings
from app.material_models import MaterialPhoto
from app.models import AudioFile, LectureProcessingResult, LectureStatus, User
from app.schemas import UploadResponse
from app.services.billing import (
    activate_plan,
    active_plan,
    reserve_minutes,
    reward_for_lecture,
    settle_minutes,
)
from app.services.event_log import add_event
from app.services.mail import notify_lecture_owner
from app.services.storage import ALLOWED_EXTENSIONS, discard_upload
from app.services.yookassa import Confirmation, ProviderUnavailable, verify_payment

logger = logging.getLogger(__name__)

DRAFT_LIFETIME = timedelta(hours=24)
REVIEW_HOLD = timedelta(hours=24)
FINAL = ("succeeded", "canceled", "failed")
SimulatedStatus = Literal["succeeded", "canceled", "failed"]


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=value.tzinfo or UTC)


async def finish_lecture(
    session: AsyncSession, settings: Settings, lecture: AudioFile, *, success: bool
) -> None:
    """Called under the worker's lecture lock. Never call a provider in this transaction."""
    if settings.billing_mode == "off" or lecture.user_id is None or lecture.source_kind != "audio":
        return
    quote = await session.get(Quote, lecture.id, with_for_update=True)
    if quote is not None and quote.state == "single":
        payment = await session.scalar(
            select(Payment)
            .where(
                Payment.quote_id == lecture.id,
                Payment.user_id == lecture.user_id,
                Payment.status == "authorized",
                Payment.provider == settings.billing_mode,
            )
            .with_for_update()
        )
        if payment is None:
            raise RuntimeError("Missing payment authorization")
        payment.status = "capturing" if success else "canceling"
        payment.next_check_at = datetime.now(UTC)
        if success:
            # Notes are durable but remain private until capture is confirmed.
            lecture.awaiting_capture = True
            lecture.status = LectureStatus.processing
        return
    if success:
        if quote is not None:
            quote.state = "done"
        await reward_for_lecture(session, settings, lecture)
    await settle_minutes(session, settings, lecture.user_id, lecture.id, success=success)


async def reconcile_payments(factory: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    """Replay durable capture/cancellation intents and reconcile interrupted redirects."""
    if settings.billing_mode == "off":
        return
    async with factory() as session:
        now = datetime.now(UTC)
        due = (
            await session.scalars(
                select(Payment)
                .where(Payment.provider == settings.billing_mode, Payment.next_check_at <= now)
                .order_by(Payment.next_check_at)
                .limit(12)
                .with_for_update(skip_locked=True)
            )
        ).all()
        for payment in due:
            payment.next_check_at = now + timedelta(seconds=45)
        await session.commit()
        await expire_quotes(session, settings, now)
        await release_idle_holds(session, settings, now)

    async def reconcile(payment: Payment) -> None:
        try:
            async with factory() as session:
                await refresh_payment(session, settings, payment.user_id, payment.id)
        except Exception as exc:
            logger.warning("Payment reconciliation postponed (%s)", type(exc).__name__)

    await asyncio.gather(*(reconcile(item) for item in due))


async def release_idle_holds(session: AsyncSession, settings: Settings, now: datetime) -> None:
    # A terminated API process may not have had a chance to release a tutor request.
    grace = timedelta(seconds=max(900, 4 * settings.ai_timeout_seconds))
    await session.execute(
        update(SandboxQuestion)
        .where(
            SandboxQuestion.state == "reserved",
            SandboxQuestion.created_at <= now - grace,
        )
        .values(state="released")
    )
    reviews = await session.scalars(
        select(AudioFile)
        .where(
            AudioFile.status == LectureStatus.needs_review,
            AudioFile.next_dispatch_at <= now,
            AudioFile.user_id.is_not(None),
        )
        .order_by(AudioFile.user_id, AudioFile.id)
        .limit(30)
        .with_for_update(skip_locked=True)
    )
    for lecture in reviews.all():
        # A later language confirmation must reserve again. Single payments have
        # their own provider deadline and are reconciled via their remote status.
        await settle_minutes(session, settings, lecture.user_id, lecture.id, success=False)
        lecture.next_dispatch_at = None
    await session.commit()


async def expire_quotes(session: AsyncSession, settings: Settings, now: datetime) -> None:
    drafts = await session.scalars(
        select(Quote)
        .where(
            Quote.state == "ready",
            Quote.expires_at <= now,
            ~select(AudioFile.id).where(AudioFile.id == Quote.id).exists(),
        )
        .limit(30)
        .with_for_update(skip_locked=True)
    )
    for draft in drafts.all():
        path = Path(draft.file_path)
        if path.suffix in ALLOWED_EXTENSIONS and path == (
            settings.upload_dir.resolve() / f"{draft.id}{path.suffix}"
        ):
            await discard_upload(path, draft.id)
        await session.delete(draft)
    await session.commit()


class Offer(BaseModel):
    id: UUID
    filename: str
    duration: float
    minutes: int
    single_available: bool
    expires_at: datetime


def offer(quote: Quote, settings: Settings) -> Offer:
    return Offer(
        id=quote.id,
        filename=quote.filename,
        duration=quote.duration,
        minutes=math.ceil(quote.duration / 60),
        single_available=quote.duration <= settings.billing_single_max_minutes * 60,
        expires_at=utc(quote.expires_at),
    )


async def lock_file(
    session: AsyncSession, user_id: UUID, file_id: UUID
) -> tuple[AudioFile | None, Quote]:
    # Keep the same ordering as finish_lecture: lecture, quote, order, user.
    lecture = await session.scalar(
        select(AudioFile)
        .where(AudioFile.id == file_id, AudioFile.user_id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    quote = await session.scalar(
        select(Quote)
        .where(Quote.id == file_id, Quote.user_id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if quote is None:
        raise HTTPException(404, "Запись не найдена")
    if lecture is None and quote.state not in {"ready", "paying"}:
        # A concurrent start may just have created it.
        lecture = await session.get(AudioFile, file_id)
    return lecture, quote


def check_ready(quote: Quote) -> None:
    if quote.state != "ready":
        raise HTTPException(409, "Запись уже обрабатывается или ожидает оплаты")
    if utc(quote.expires_at) <= datetime.now(UTC):
        raise HTTPException(409, "Время подтверждения истекло. Загрузи запись снова.")


async def _schedule(
    session: AsyncSession,
    settings: Settings,
    lecture: AudioFile | None,
    quote: Quote,
    *,
    single: bool,
) -> AudioFile:
    from app.recovery import schedule_lecture

    if lecture is None:
        lecture = AudioFile(
            id=quote.id,
            user_id=quote.user_id,
            subject_id=quote.subject_id,
            language=quote.language,
            filename=quote.filename,
            file_path=quote.file_path,
            duration=quote.duration,
        )
        session.add(lecture)
    elif lecture.status not in {LectureStatus.failed, LectureStatus.needs_review}:
        raise HTTPException(409, "Запись уже обрабатывается или готова")
    schedule_lecture(lecture, settings)
    await session.flush()
    await session.execute(
        update(MaterialPhoto)
        .where(MaterialPhoto.quote_id == quote.id)
        .values(file_id=lecture.id, quote_id=None)
    )
    quote.state = "single" if single else "minutes"
    if not single:
        await reserve_minutes(
            session, settings, quote.user_id, quote.id, offer(quote, settings).minutes
        )
    plan, _ = await active_plan(session, settings, quote.user_id)
    lecture.billing_priority = plan == "pro"
    add_event(session, "lecture_uploaded", user_id=quote.user_id, lecture_id=quote.id)
    return lecture


async def _publish(session: AsyncSession, settings: Settings, file_id: UUID) -> UploadResponse:
    from app.recovery import publish
    from app.worker import enqueue_lecture

    status = await publish(file_id, session, settings, enqueue_lecture)
    return UploadResponse(id=file_id, status=status)


async def start_with_minutes(
    session: AsyncSession, settings: Settings, user_id: UUID, file_id: UUID
) -> UploadResponse:
    lecture, quote = await lock_file(session, user_id, file_id)
    if lecture and quote.state in {"minutes", "done"}:
        return UploadResponse(id=file_id, status=lecture.status)
    check_ready(quote)
    await _schedule(session, settings, lecture, quote, single=False)
    await session.commit()
    return await _publish(session, settings, file_id)


async def prepare_retry(
    session: AsyncSession, settings: Settings, lecture: AudioFile
) -> Offer | None:
    if lecture.user_id is None or settings.billing_mode == "off":
        return None
    # Explicit retries use the current plan even for files without a checkout
    # (documents, photos, claimed previews and recordings from before billing).
    plan, _ = await active_plan(session, settings, lecture.user_id)
    lecture.billing_priority = plan == "pro"
    quote = await session.get(Quote, lecture.id, with_for_update=True)
    if quote is None:
        return None
    if quote.state == "paying" or (
        quote.state == "single" and lecture.status != LectureStatus.needs_review
    ):
        raise HTTPException(409, "Дождись подтверждения или отмены платежа")
    if quote.state == "minutes":
        try:
            await reserve_minutes(
                session, settings, lecture.user_id, lecture.id, offer(quote, settings).minutes
            )
        except HTTPException as exc:
            if exc.status_code != 402:
                raise
            # The refunded minutes may have been used for another lecture.
            # Reopen checkout for the same recording without losing its checkpoint.
            quote.state = "ready"
    if quote.state == "ready":
        quote.expires_at = datetime.now(UTC) + DRAFT_LIFETIME
        result = offer(quote, settings)
        await session.commit()
        return result
    return None


def prices(settings: Settings) -> dict[str, tuple[int, int, int]]:
    return {
        "free": (0, settings.billing_free_minutes, settings.billing_free_questions),
        "student": (
            settings.billing_student_price,
            settings.billing_student_minutes,
            settings.billing_student_questions,
        ),
        "pro": (
            settings.billing_pro_price,
            settings.billing_pro_minutes,
            settings.billing_pro_questions,
        ),
        "single": (settings.billing_single_price, 0, 0),
    }


def checked_allowance(settings: Settings, product: str, price: int) -> tuple[int, int]:
    expected, minutes, questions = prices(settings)[product]
    if price != expected:
        raise HTTPException(409, "Цена изменилась. Обнови страницу тарифов.")
    return minutes, questions


async def create_order(
    session: AsyncSession,
    settings: Settings,
    user_id: UUID,
    *,
    request_id: UUID,
    product: str,
    price: int,
    quote_id: UUID | None,
) -> Payment:
    if (product == "single") != (quote_id is not None):
        raise HTTPException(422, "Проверь выбранный способ оплаты")
    quote = None
    if quote_id:
        _, quote = await lock_file(session, user_id, quote_id)
    await session.execute(select(User.id).where(User.id == user_id).with_for_update(key_share=True))
    orders = select(Payment).where(Payment.user_id == user_id)
    original = await session.scalar(orders.where(Payment.request_id == request_id))
    if original:
        if (original.product, original.quote_id, original.price) != (product, quote_id, price):
            raise HTTPException(409, "Эта попытка уже использована для другой покупки")
        return original
    minutes, questions = checked_allowance(settings, product, price)
    pending = await session.scalar(orders.where(Payment.status == "pending"))
    if pending:
        # A second key must not silently alias this order: replay after success
        # would otherwise create a new purchase under the unrecorded key.
        raise HTTPException(409, "Сначала заверши предыдущую оплату в разделе «Тариф и баланс»")
    plan, unlimited = await active_plan(session, settings, user_id)
    # Existing users retain unlimited minutes and questions, but may still
    # purchase premium study tools that are tied to the actual plan.
    if unlimited and quote is not None:
        raise HTTPException(409, "У тебя уже есть безлимитные минуты на обработку")
    if quote:
        check_ready(quote)
        if not offer(quote, settings).single_available:
            raise HTTPException(422, "Для этой длительности выбери оплату минутами")
        quote.state = "paying"
    elif plan not in {"free", product}:
        raise HTTPException(409, "Сменить тариф можно после окончания текущего периода")
    now = datetime.now(UTC)
    payment = Payment(
        user_id=user_id,
        request_id=request_id,
        product=product,
        quote_id=quote_id,
        price=price,
        minutes=minutes,
        questions=questions,
        created_at=now,
        provider=settings.billing_mode,
        next_check_at=now + timedelta(seconds=30),
    )
    session.add(payment)
    await session.commit()
    if settings.billing_mode == "demo":
        return payment
    return await refresh_payment(session, settings, user_id, payment.id)


def simulate_outcome(outcome: str) -> SimulatedStatus:
    """Resolve the requested demo outcome without creating a payment."""
    if outcome == "success":
        return "succeeded"
    return "canceled" if outcome == "cancel" else "failed"


def _simulate(payment: Payment, outcome: str | None) -> Confirmation:
    if datetime.now(UTC) - utc(payment.created_at) >= DRAFT_LIFETIME:
        return Confirmation("canceled")
    if payment.status == "capturing":
        return Confirmation("succeeded")
    if payment.status == "canceling":
        return Confirmation("canceled")
    if payment.status == "authorized":
        return Confirmation("waiting_for_capture")
    if outcome is None:
        return Confirmation("pending")
    status = simulate_outcome(outcome)
    if status == "succeeded" and payment.quote_id:
        return Confirmation("waiting_for_capture")
    return Confirmation(status)


def _close_lecture(session: AsyncSession, lecture: AudioFile, *, paid: bool) -> None:
    lecture.awaiting_capture = False
    lecture.updated_at = datetime.now(UTC)
    lecture.processing_token = None
    lecture.next_dispatch_at = None
    lecture.status = LectureStatus.completed if paid else LectureStatus.failed
    lecture.error_message = None if paid else "Резерв оплаты истёк. Подтверди обработку снова."
    session.add(
        LectureProcessingResult(
            lecture_id=lecture.id,
            successful=paid,
            finished_at=lecture.updated_at,
            error_message=lecture.error_message,
        )
    )
    add_event(
        session,
        "lecture_completed" if paid else "lecture_failed",
        user_id=lecture.user_id,
        lecture_id=lecture.id,
    )


async def refresh_payment(
    session: AsyncSession,
    settings: Settings,
    user_id: UUID,
    payment_id: UUID,
    *,
    outcome: str | None = None,
) -> Payment:
    stmt = select(Payment).where(
        Payment.id == payment_id,
        Payment.user_id == user_id,
        Payment.provider == settings.billing_mode,
    )
    before = await session.scalar(stmt)
    if before is None:
        raise HTTPException(404, "Платёж не найден")
    if before.status in FINAL or (outcome and before.status != "pending"):
        return before
    # Never hold DB locks over the network. A second consumer may win while we wait.
    await session.commit()
    if settings.billing_mode == "demo":
        state = _simulate(before, outcome)
    else:
        try:
            state = await verify_payment(settings, before)
        except ProviderUnavailable:
            raise HTTPException(
                503, "Не удалось проверить платёж. Повтори проверку в разделе «Тариф и баланс»."
            ) from None
    old_status = before.status
    lecture = None
    quote = None
    if before.quote_id:
        lecture, quote = await lock_file(session, user_id, before.quote_id)
    payment = (
        await session.scalars(stmt.with_for_update().execution_options(populate_existing=True))
    ).one()
    if payment.status != old_status:
        return payment
    if payment.provider_id and state.remote_id != payment.provider_id:
        raise HTTPException(409, "Не удалось сопоставить платёж")
    payment.provider_id = state.remote_id
    now = datetime.now(UTC)
    notify = False
    publish = False
    if state.status == "pending":
        if payment.status == "pending" and state.redirect:
            payment.confirmation_url = state.redirect
    elif state.status in {"canceled", "failed"}:
        payment.status = state.status
        if quote:
            quote.state = "ready"
            quote.expires_at = now + DRAFT_LIFETIME
            if lecture and old_status in {"authorized", "capturing"}:
                _close_lecture(session, lecture, paid=False)
                notify = True
    elif state.status == "waiting_for_capture":
        if quote is not None and payment.status == "pending":
            if quote.state != "paying":
                raise HTTPException(409, "Проверь состояние записи")
            lecture = await _schedule(session, settings, lecture, quote, single=True)
            payment.lecture_id = lecture.id
            payment.status = "authorized"
            publish = True
    elif state.status == "succeeded":
        if quote is not None:
            if payment.status != "capturing" or not lecture or not lecture.awaiting_capture:
                raise HTTPException(409, "Неожиданное подтверждение списания")
            quote.state = "done"
            _close_lecture(session, lecture, paid=True)
            await reward_for_lecture(session, settings, lecture)
            notify = True
        else:
            await activate_plan(
                session,
                settings,
                user_id,
                payment.product,
                payment.id,
                minutes=payment.minutes,
                questions=payment.questions,
            )
        payment.status = "succeeded"
    if payment.status != "pending":
        payment.confirmation_url = None
    payment.next_check_at = None if payment.status in FINAL else now + timedelta(seconds=30)
    await session.commit()
    if lecture is not None:
        if publish:
            await _publish(session, settings, lecture.id)
        elif notify:
            # Notification may end its read transaction with rollback.
            session.expunge(payment)
            await notify_lecture_owner(session, settings, lecture)
    return payment
