"""Oral exam API. Attempts are metered only when a final grade is published."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi import Path as PathParam
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, update

from app.api.deps import CurrentUser, SessionDep, SettingsDep
from app.api.limits import limit_chat
from app.api.subjects import owned_subject
from app.services.exam_jobs import SourcesChanged, selected_summaries
from app.services.smart_oral import (
    Allowance,
    Grade,
    Level,
    Moment,
    StoredGrade,
    allowance,
    draw_ticket,
    lock_student,
)
from app.services.smart_oral_jobs import (
    EXHAUSTED,
    MAX_BYTES,
    MAX_SECONDS,
    OUTDATED,
    RELEASE,
)
from app.services.storage import open_audio_upload
from app.smart_oral_models import SmartOralExam
from app.smart_oral_tasks import enqueue_oral


async def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/smart/oral", tags=["Oral exams"], dependencies=[Depends(_private)])
Step = Annotated[int, PathParam(ge=1, le=2)]


class TicketRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    subject_id: UUID | None = None
    difficulty: Level


class Attempt(BaseModel):
    id: UUID
    subject_name: str
    difficulty: str
    state: Literal["ticket", "followup", "pending", "processing", "completed"]
    grade: int | None
    created_at: datetime


class Catalog(BaseModel):
    quota: Allowance
    plans_enabled: bool
    items: list[Attempt]
    more: bool


class Details(Attempt):
    ticket: str
    answer: str | None
    followup: str | None
    second_answer: str | None
    error_message: str | None
    current: bool
    lecture_id: UUID
    title: str | None
    feedback: Grade | None
    moments: list[Moment]
    max_seconds: int
    max_bytes: int
    quota: Allowance
    plans_enabled: bool


def _attempt(exam: SmartOralExam) -> Attempt:
    return Attempt(
        id=exam.id,
        subject_name=exam.subject_name,
        difficulty=exam.difficulty,
        state=(
            "completed"
            if exam.feedback
            else "processing"
            if exam.processing
            else "pending"
            if exam.job_id
            else "followup"
            if exam.followup
            else "ticket"
        ),
        grade=StoredGrade.model_validate(exam.feedback).grade if exam.feedback else None,
        created_at=exam.created_at.replace(tzinfo=exam.created_at.tzinfo or UTC),
    )


async def _owned(
    session: SessionDep, owner: UUID, exam_id: UUID, *, lock: bool = False
) -> SmartOralExam:
    stmt = (
        select(SmartOralExam)
        .where(SmartOralExam.id == exam_id, SmartOralExam.user_id == owner)
        .execution_options(populate_existing=True)
    )
    exam = await session.scalar(stmt.with_for_update() if lock else stmt)
    if exam is None:
        raise HTTPException(404, "Билет не найден.")
    return exam


async def _current(session: SessionDep, exam: SmartOralExam) -> bool:
    try:
        return await selected_summaries(
            session, exam.user_id, exam.subject_id, [exam.lecture_id]
        ) == [str(exam.summary_id)]
    except SourcesChanged:
        return False


async def _reserve(session: SessionDep, settings: SettingsDep, owner: UUID) -> str:
    try:
        await lock_student(session, owner)
    except SourcesChanged:
        raise HTTPException(404, "Пользователь не найден.") from None
    quota = await allowance(session, settings, owner, datetime.now(UTC))
    if not quota.allowed:
        raise HTTPException(403, EXHAUSTED)
    return quota.plan


@router.get("")
async def catalog(
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
    offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
) -> Catalog:
    rows = (
        await session.scalars(
            select(SmartOralExam)
            .where(SmartOralExam.user_id == user.id)
            .order_by(SmartOralExam.created_at.desc(), SmartOralExam.id.desc())
            .offset(offset)
            .limit(21)
        )
    ).all()
    return Catalog(
        quota=await allowance(session, settings, user.id, datetime.now(UTC)),
        plans_enabled=settings.plans_visible,
        items=[_attempt(exam) for exam in rows[:20]],
        more=len(rows) > 20,
    )


@router.post("", status_code=201, dependencies=[Depends(limit_chat)])
async def start(
    body: TicketRequest, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> Attempt:
    await _reserve(session, settings, user.id)
    previous = await session.scalar(
        select(SmartOralExam).where(
            SmartOralExam.user_id == user.id, SmartOralExam.request_id == body.request_id
        )
    )
    if previous:
        if previous.subject_id != body.subject_id or previous.difficulty != body.difficulty:
            raise HTTPException(409, "Запрос уже использован для другого билета.")
        return _attempt(previous)
    name = "Без предмета"
    if body.subject_id is not None:
        name = (await owned_subject(body.subject_id, user.id, session)).name
    exam = SmartOralExam(user_id=user.id, subject_name=name, **body.model_dump())
    try:
        await draw_ticket(session, exam)
    except SourcesChanged:
        raise HTTPException(404, "В этой папке пока нет лекций с готовым конспектом.") from None
    session.add(exam)
    await session.commit()
    return _attempt(exam)


@router.get("/{exam_id}", response_model_exclude_unset=True)
async def get_attempt(
    exam_id: UUID, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> Details:
    exam = await _owned(session, user.id, exam_id)
    current = await _current(session, exam)
    feedback = StoredGrade.model_validate(exam.feedback) if exam.feedback else None
    review = feedback.review if feedback and current else None
    return Details(
        **_attempt(exam).model_dump(),
        current=current,
        title=review.title if review else None,
        lecture_id=exam.lecture_id,
        ticket=exam.ticket,
        answer=exam.answer,
        followup=exam.followup,
        second_answer=exam.second_answer,
        feedback=feedback,
        moments=review.moments if review else [],
        error_message=exam.error_message,
        max_seconds=min(MAX_SECONDS, settings.max_audio_seconds),
        max_bytes=min(MAX_BYTES, settings.max_upload_bytes),
        quota=await allowance(session, settings, user.id, datetime.now(UTC)),
        plans_enabled=settings.plans_visible,
    )


def _check_step(exam: SmartOralExam, step: int) -> None:
    if exam.feedback or exam.job_id or step != (2 if exam.followup else 1):
        raise HTTPException(409, "Состояние билета изменилось. Обнови страницу.")


async def _dispatch(
    session: SessionDep,
    settings: SettingsDep,
    owner: UUID,
    exam_id: UUID,
    step: int,
    audio: bytes | None,
) -> Attempt:
    plan = await _reserve(session, settings, owner)
    exam = await _owned(session, owner, exam_id, lock=True)
    _check_step(exam, step)
    if audio is None and not (exam.second_answer if step == 2 else exam.answer):
        raise HTTPException(409, "Для проверки нужен голосовой ответ.")
    if not await _current(session, exam):
        raise HTTPException(409, OUTDATED)
    if (
        await session.scalar(
            select(SmartOralExam.id)
            .where(SmartOralExam.user_id == owner, SmartOralExam.job_id.is_not(None))
            .limit(1)
        )
        is not None
    ):
        raise HTTPException(409, "Дождись проверки предыдущего билета.")
    job_id = uuid4()
    exam.job_id = job_id
    exam.expires_at = datetime.now(UTC) + timedelta(minutes=15)
    exam.audio = audio
    exam.error_message = None
    await session.commit()
    try:
        priority = plan == "pro" or settings.billing_mode == "off"
        await run_in_threadpool(enqueue_oral, exam_id, job_id, priority)
    except Exception:
        # A broker timeout can still mean a worker already claimed the job.
        cancelled = await session.scalar(
            update(SmartOralExam)
            .where(
                SmartOralExam.id == exam_id,
                SmartOralExam.job_id == job_id,
                SmartOralExam.processing.is_(False),
            )
            .values(**RELEASE, error_message="Очередь недоступна. Повтори отправку.")
            .returning(SmartOralExam.id)
        )
        await session.commit()
        if cancelled is not None:
            raise HTTPException(503, "Очередь недоступна. Повтори отправку.") from None
    return _attempt(exam)


@router.post("/{exam_id}/answer/{step}", status_code=202, dependencies=[Depends(limit_chat)])
async def answer(
    exam_id: UUID,
    step: Step,
    request: Request,
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
) -> Attempt:
    # Do not keep a transaction open during a slow upload. Lock and recheck afterwards.
    _check_step(await _owned(session, user.id, exam_id), step)
    await session.commit()
    options = settings.model_copy(
        update={"max_upload_bytes": min(MAX_BYTES, settings.max_upload_bytes)}
    )
    async with open_audio_upload(request, options) as (upload, size, _, _):
        if not size:
            raise HTTPException(422, "Файл пуст.")
        extension = Path(upload.filename or "").suffix.lower()
        if extension not in {".mp3", ".wav", ".m4a", ".webm", ".ogg", ".mp4"}:
            raise HTTPException(415, "Выбери MP3, WAV, M4A, WebM, MP4 или OGG.")
        data = await upload.read()
    return await _dispatch(session, settings, user.id, exam_id, step, data)


@router.post("/{exam_id}/retry/{step}", status_code=202, dependencies=[Depends(limit_chat)])
async def retry(
    exam_id: UUID,
    step: Step,
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
) -> Attempt:
    return await _dispatch(session, settings, user.id, exam_id, step, None)
