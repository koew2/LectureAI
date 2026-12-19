"""Student-owned adaptive plans with replay-safe, server-validated checkmarks."""

from datetime import date
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator
from sqlalchemy import and_, func, select

from app.api.deps import CurrentUser, SessionDep, SettingsDep
from app.api.subjects import owned_subject
from app.exam_models import Exam
from app.models import AudioFile, LectureStatus, Subject, Summary, User
from app.schemas import ORMModel
from app.services.smart_access import allows_smart
from app.services.smart_plan import Schedule, current_schedule, local_date
from app.smart_plan_models import SmartPlan, SmartPlanCompletion


async def _access(
    response: Response, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> None:
    response.headers["Cache-Control"] = "private, no-store"
    if not await allows_smart(session, settings, user.id, settings.smart_plan_min_plan):
        raise HTTPException(
            403,
            {
                "min_plan": settings.smart_plan_min_plan,
                "plans_enabled": settings.billing_mode != "off",
            },
        )


router = APIRouter(prefix="/smart/plan", tags=["Study plans"], dependencies=[Depends(_access)])


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    goal: str = Field(min_length=1, max_length=180, pattern=r"^[^\x00-\x1f]+$")
    exam_date: date
    minutes_per_day: int = Field(strict=True, ge=5, le=1440)
    timezone: str = Field(default="UTC", min_length=1, max_length=64)

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("Choose a valid time zone") from None
        return value

    def today(self) -> date:
        today = local_date(self.timezone)
        if self.exam_date < today:
            raise HTTPException(422, "Choose today or a later date")
        return today


class NewPlan(Preferences):
    subject_id: UUID | None = None
    exam_id: UUID | None = None


class PlanInfo(ORMModel):
    id: UUID
    source: str
    source_name: str
    subject_id: UUID | None
    exam_id: UUID | None
    goal: str
    exam_date: date
    minutes_per_day: int
    timezone: str


class SourceChoice(BaseModel):
    subject_id: UUID | None = None
    exam_id: UUID | None = None
    name: str
    lecture_count: int
    exam_date: date | None = None


class Catalog(BaseModel):
    sources: list[SourceChoice]
    items: list[PlanInfo]


class Plan(PlanInfo):
    schedule: Schedule


class Checkmark(BaseModel):
    model_config = ConfigDict(extra="forbid")
    done: StrictBool


async def _owned(
    session: SessionDep, user_id: UUID, plan_id: UUID, *, lock: bool = False
) -> SmartPlan:
    query = select(SmartPlan).where(SmartPlan.id == plan_id, SmartPlan.user_id == user_id)
    row = await session.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise HTTPException(404, "Study plan not found")
    return row


async def _view(session: SessionDep, plan: SmartPlan, today: date) -> Plan:
    info = PlanInfo.model_validate(plan)
    if plan.subject_id is not None:
        info.source_name = (await owned_subject(plan.subject_id, plan.user_id, session)).name
    return Plan(
        **info.model_dump(),
        schedule=await current_schedule(session, plan, today),
    )


@router.get("")
async def list_plans(user: CurrentUser, session: SessionDep) -> Catalog:
    rows = await session.execute(
        select(Subject.id, Subject.name, func.count(AudioFile.id))
        .select_from(AudioFile)
        .join(Summary, Summary.file_id == AudioFile.id)
        .outerjoin(Subject, and_(Subject.id == AudioFile.subject_id, Subject.user_id == user.id))
        .where(
            AudioFile.user_id == user.id,
            AudioFile.status == LectureStatus.completed,
            AudioFile.awaiting_capture.is_(False),
            Subject.id.is_not(None) | AudioFile.subject_id.is_(None),
        )
        .group_by(Subject.id, Subject.name)
        .order_by(Subject.name.asc().nulls_last())
    )
    choices = [
        SourceChoice(subject_id=key, name=name or "Без предмета", lecture_count=count)
        for key, name, count in rows
    ]
    exams = await session.scalars(
        select(Exam)
        .where(Exam.user_id == user.id, Exam.status == "completed")
        .order_by(Exam.created_at.desc(), Exam.id.desc())
    )
    choices.extend(
        SourceChoice(
            exam_id=exam.id,
            name=exam.subject_name,
            lecture_count=len(exam.lecture_ids),
            exam_date=exam.exam_date,
        )
        for exam in exams
    )
    plans = await session.execute(
        select(SmartPlan, Subject.name)
        .outerjoin(Subject, and_(Subject.id == SmartPlan.subject_id, Subject.user_id == user.id))
        .where(SmartPlan.user_id == user.id)
        .order_by(SmartPlan.created_at.desc(), SmartPlan.id.desc())
    )
    items = []
    for row, name in plans:
        info = PlanInfo.model_validate(row)
        if name:
            info.source_name = name
        items.append(info)
    return Catalog(sources=choices, items=items)


@router.post("")
async def create_plan(body: NewPlan, user: CurrentUser, session: SessionDep) -> Plan:
    today = body.today()
    if body.exam_id and body.subject_id:
        raise HTTPException(422, "Choose one collection or one subject")
    source, name = "unfiled", "Без предмета"
    if body.exam_id:
        exam = await session.scalar(
            select(Exam).where(
                Exam.id == body.exam_id, Exam.user_id == user.id, Exam.status == "completed"
            )
        )
        if not exam:
            raise HTTPException(404, "Exam not found")
        source, name = "exam", exam.subject_name
    elif body.subject_id:
        source, name = "subject", (await owned_subject(body.subject_id, user.id, session)).name
    # Serialize identical submissions even when the browser retries after a timeout.
    await session.scalar(select(User.id).where(User.id == user.id).with_for_update(key_share=True))
    values = body.model_dump()
    row = await session.scalar(
        select(SmartPlan).filter_by(user_id=user.id, source=source, **values)
    )
    if row is None:
        row = SmartPlan(user_id=user.id, source=source, source_name=name, **values)
        session.add(row)
        await session.flush()
    result = await _view(session, row, today)
    if not result.schedule.lecture_count:
        raise HTTPException(409, "Choose a source with completed lecture notes")
    await session.commit()
    return result


@router.get("/{plan_id}")
async def get_plan(plan_id: UUID, user: CurrentUser, session: SessionDep) -> Plan:
    row = await _owned(session, user.id, plan_id)
    return await _view(session, row, local_date(row.timezone))


@router.put("/{plan_id}")
async def adjust_plan(
    plan_id: UUID, body: Preferences, user: CurrentUser, session: SessionDep
) -> Plan:
    row = await _owned(session, user.id, plan_id, lock=True)
    today = body.today()
    row.goal = body.goal
    row.exam_date = body.exam_date
    row.minutes_per_day = body.minutes_per_day
    row.timezone = body.timezone
    result = await _view(session, row, today)
    await session.commit()
    return result


@router.put("/{plan_id}/tasks/{task_id}")
async def set_done(
    plan_id: UUID, task_id: UUID, body: Checkmark, user: CurrentUser, session: SessionDep
) -> Plan:
    row = await _owned(session, user.id, plan_id, lock=True)
    today = local_date(row.timezone)
    mark = await session.get(SmartPlanCompletion, (plan_id, task_id))
    if body.done and (not mark or not mark.completed_on):
        schedule = await current_schedule(session, row, today)
        task = next((t for day in schedule.days for t in day.tasks if t.id == task_id), None)
        if task is None or task.minutes > schedule.remaining_today:
            raise HTTPException(409, "Task changed or daily time exhausted")
        if mark is None:
            mark = SmartPlanCompletion(plan_id=plan_id, task_id=task_id)
            session.add(mark)
        mark.title = task.title
        mark.kind = task.kind
        mark.lecture_id = task.lecture_id
        mark.minutes = task.minutes
        mark.completed_on = today
    elif not body.done:
        if mark is None:
            raise HTTPException(404, "No such completion")
        mark.completed_on = None
    await session.flush()
    result = await _view(session, row, today)
    await session.commit()
    return result
