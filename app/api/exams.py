"""Student-owned exam preparation, durable generation and server-graded practice."""

from datetime import UTC, date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import undefer

from app.api.deps import CurrentUser, SessionDep, SettingsDep
from app.api.limits import limit_chat
from app.api.subjects import owned_subject
from app.exam_models import Exam
from app.models import User
from app.recovery import publish_exam
from app.schemas import ORMModel
from app.services.billing import active_plan, plan_allows_exams
from app.services.exam_jobs import SourcesChanged, schedule_exam, selected_summaries
from app.services.exam_materials import MAX_LECTURES
from app.services.exam_practice import Materials, practice


async def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/exams", tags=["Exams"], dependencies=[Depends(_private)])


class ExamRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject_id: UUID | None = None
    lecture_ids: list[UUID] = Field(min_length=2, max_length=MAX_LECTURES)
    exam_date: date

    @field_validator("lecture_ids")
    @classmethod
    def distinct_lectures(cls, ids: list[UUID]) -> list[UUID]:
        if len(set(ids)) != len(ids):
            raise ValueError("Choose distinct lectures")
        return ids

    @field_validator("exam_date")
    @classmethod
    def upcoming_date(cls, value: date) -> date:
        if value < datetime.now(UTC).date():
            raise ValueError("Choose today or a later date")
        return value


class ExamInfo(ORMModel):
    id: UUID
    subject_id: UUID | None
    subject_name: str
    lecture_ids: list[UUID]
    exam_date: date
    created_at: datetime
    status: Literal["pending", "processing", "completed", "failed"]
    error_message: str | None
    processed_count: int

    @field_validator("created_at")
    @classmethod
    def as_utc(cls, value: datetime) -> datetime:
        return value.replace(tzinfo=value.tzinfo or UTC)


class ExamDetails(ExamInfo):
    materials: Materials | None


class ExamCatalog(BaseModel):
    can_create: bool
    plans_enabled: bool
    min_plan: str
    today: date
    max_lectures: int
    items: list[ExamInfo]


class ExamAnswers(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attempt_id: UUID
    answers: list[Annotated[int, Field(strict=True, ge=0, le=4)]] = Field(
        min_length=1, max_length=MAX_LECTURES * 8
    )


async def _can_create(session: SessionDep, settings: SettingsDep, user_id: UUID) -> bool:
    # Unmetered minutes and an actual Pro subscription are separate entitlements.
    plan, _ = await active_plan(session, settings, user_id)
    return plan_allows_exams(settings, plan)


async def _authorize_creation(session: SessionDep, settings: SettingsDep, user_id: UUID) -> None:
    # Serialize identical submissions and verify the current paid plan under the same lock.
    await session.scalar(select(User.id).where(User.id == user_id).with_for_update(key_share=True))
    if not await _can_create(session, settings, user_id):
        raise HTTPException(403, "Exam preparation requires a higher plan")


async def _owned(session: SessionDep, user_id: UUID, exam_id: UUID, *, lock: bool = False) -> Exam:
    query = (
        select(Exam)
        .where(Exam.user_id == user_id, Exam.id == exam_id)
        .options(undefer(Exam.materials))
    )
    exam = await session.scalar(query.with_for_update() if lock else query)
    if exam is None:
        raise HTTPException(404, "Exam not found")
    return exam


async def _versions(
    session: SessionDep, user_id: UUID, subject_id: UUID | None, lecture_ids: list[UUID]
) -> list[str]:
    try:
        return await selected_summaries(session, user_id, subject_id, lecture_ids)
    except SourcesChanged:
        # Do not distinguish another student's lecture from a non-existent ID.
        raise HTTPException(404, "Choose completed lectures from the same subject") from None


async def _start(session: SessionDep, settings: SettingsDep, exam: Exam) -> ExamInfo:
    schedule_exam(exam, settings)
    await session.commit()
    await publish_exam(exam.id, session, settings)
    return ExamInfo.model_validate(exam)


@router.get("")
async def list_exams(user: CurrentUser, session: SessionDep, settings: SettingsDep) -> ExamCatalog:
    rows = await session.scalars(
        select(Exam).where(Exam.user_id == user.id).order_by(Exam.created_at.desc(), Exam.id.desc())
    )
    return ExamCatalog(
        can_create=await _can_create(session, settings, user.id),
        plans_enabled=settings.billing_mode != "off",
        min_plan=settings.exam_min_plan,
        today=datetime.now(UTC).date(),
        max_lectures=MAX_LECTURES,
        items=[ExamInfo.model_validate(item) for item in rows],
    )


@router.post("", status_code=202, dependencies=[Depends(limit_chat)])
async def create_exam(
    body: ExamRequest, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> ExamInfo:
    await _authorize_creation(session, settings, user.id)
    name = "Без предмета"
    if body.subject_id is not None:
        name = (await owned_subject(body.subject_id, user.id, session)).name
    versions = await _versions(session, user.id, body.subject_id, body.lecture_ids)
    matches = await session.scalars(
        select(Exam).where(
            Exam.user_id == user.id,
            Exam.subject_id == body.subject_id,
            Exam.exam_date == body.exam_date,
        )
    )
    for existing in matches:
        if set(existing.summary_ids) == set(versions):
            return ExamInfo.model_validate(existing)
    exam = Exam(
        user_id=user.id,
        subject_id=body.subject_id,
        subject_name=name,
        exam_date=body.exam_date,
        created_at=datetime.now(UTC),
        lecture_ids=[str(key) for key in body.lecture_ids],
        summary_ids=versions,
    )
    session.add(exam)
    return await _start(session, settings, exam)


@router.get("/{exam_id}")
async def get_exam(exam_id: UUID, user: CurrentUser, session: SessionDep) -> ExamDetails:
    exam = await _owned(session, user.id, exam_id)
    return ExamDetails(
        **ExamInfo.model_validate(exam).model_dump(), materials=await practice(session, exam)
    )


@router.post("/{exam_id}/retry", status_code=202, dependencies=[Depends(limit_chat)])
async def retry_exam(
    exam_id: UUID, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> ExamInfo:
    await _authorize_creation(session, settings, user.id)
    exam = await _owned(session, user.id, exam_id, lock=True)
    if exam.status != "failed":
        raise HTTPException(409, "Exam is not failed")
    exam.summary_ids = await _versions(
        session, user.id, exam.subject_id, [UUID(key) for key in exam.lecture_ids]
    )
    return await _start(session, settings, exam)


@router.post("/{exam_id}/attempts")
async def submit_answers(
    exam_id: UUID, body: ExamAnswers, user: CurrentUser, session: SessionDep
) -> ExamDetails:
    exam = await _owned(session, user.id, exam_id, lock=True)
    materials = await practice(session, exam, submission=(body.attempt_id, body.answers))
    result = ExamDetails(**ExamInfo.model_validate(exam).model_dump(), materials=materials)
    await session.commit()
    return result
