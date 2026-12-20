"""Subject tutor with private, versioned conversations and server-verified references."""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from anyio import CancelScope
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.deps import CurrentUser, SessionDep, SettingsDep
from app.api.limits import limit_chat
from app.api.subjects import owned_subject
from app.services.ai import AIUnavailable
from app.services.billing import reserve_question, settle_question
from app.services.smart_access import allows_smart
from app.services.smart_tutor import (
    CourseTutor,
    Source,
    available,
    retrieve,
    selection_titles,
    visible_sources,
)
from app.smart_tutor_models import TutorThread, TutorTurn

PAGE = 20


async def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/smart/tutor", tags=["Course tutor"], dependencies=[Depends(_private)])


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    scope: Literal["subject", "selected", "unfiled"]
    subject_id: UUID | None = None
    lecture_ids: list[UUID] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def check_scope(self) -> "Selection":
        if (self.scope == "subject") != (self.subject_id is not None):
            raise ValueError("Choose one folder")
        if (self.scope == "selected") != bool(self.lecture_ids) or len(self.lecture_ids) != len(
            set(self.lecture_ids)
        ):
            raise ValueError("Choose distinct lectures")
        return self


class Ask(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: UUID
    version: int = Field(strict=True, ge=0, le=2_147_483_646)
    question: str = Field(min_length=1, max_length=2000, pattern=r"^[^\x00]*$")


class Info(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    scope: str
    title: str
    version: int
    updated_at: datetime


class Library(BaseModel):
    can_ask: bool
    min_plan: str
    plans_enabled: bool
    items: list[Info]
    more: bool


class Turn(BaseModel):
    position: int
    question: str
    answer: str
    sources: list[Source]
    outdated: bool


class Conversation(BaseModel):
    thread: Info
    turns: list[Turn]
    selection: list[str]
    can_ask: bool
    available: bool


async def _allowed(session: SessionDep, settings: SettingsDep, owner: UUID) -> bool:
    return await allows_smart(session, settings, owner, settings.smart_tutor_min_plan)


async def _owned(
    session: SessionDep, owner: UUID, thread_id: UUID, *, lock: bool = False
) -> TutorThread:
    query = select(TutorThread).where(TutorThread.id == thread_id, TutorThread.user_id == owner)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    thread = await session.scalar(query)
    if thread is None:
        raise HTTPException(404, "Conversation not found")
    return thread


async def _history(
    session: SessionDep, thread: TutorThread, *, limit: int, before: int | None = None
) -> list[TutorTurn]:
    query = select(TutorTurn).where(TutorTurn.thread_id == thread.id)
    if before is not None:
        query = query.where(TutorTurn.position < before)
    rows = await session.scalars(query.order_by(TutorTurn.position.desc()).limit(limit))
    return list(reversed(rows.all()))


async def _turns(session: SessionDep, thread: TutorThread, rows: list[TutorTurn]) -> list[Turn]:
    sources = [[Source.model_validate(item) for item in row.sources] for row in rows]
    valid = await visible_sources(session, thread, [s for group in sources for s in group])
    result = []
    for row, group in zip(rows, sources, strict=True):
        current = [valid[s] for s in group if s in valid]
        result.append(
            Turn(
                position=row.position,
                question=row.question,
                answer=row.answer,
                sources=current,
                outdated=len(group) != len(current),
            )
        )
    return result


@router.get("")
async def library(
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
    offset: int = Query(0, ge=0, le=2_147_483_647),
) -> Library:
    rows = (
        await session.scalars(
            select(TutorThread)
            .where(TutorThread.user_id == user.id)
            .order_by(TutorThread.updated_at.desc(), TutorThread.id)
            .offset(offset)
            .limit(PAGE + 1)
        )
    ).all()
    return Library(
        can_ask=await _allowed(session, settings, user.id),
        min_plan=settings.smart_tutor_min_plan,
        plans_enabled=settings.plans_visible,
        items=[Info.model_validate(row) for row in rows[:PAGE]],
        more=len(rows) > PAGE,
    )


@router.post("", status_code=201, dependencies=[Depends(limit_chat)])
async def create(
    body: Selection,
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
) -> Info:
    if not await _allowed(session, settings, user.id):
        raise HTTPException(403, "Course tutor requires a higher plan")
    title = "Без предмета"
    if body.subject_id:
        title = (await owned_subject(body.subject_id, user.id, session)).name
    elif body.lecture_ids:
        title = "Выбранные лекции"
    ids = [str(x) for x in body.lecture_ids]
    owner = user.id
    thread = TutorThread(
        id=body.id,
        scope=body.scope,
        user_id=owner,
        subject_id=body.subject_id,
        lecture_ids=ids,
        title=title,
    )
    if not await available(session, thread):
        raise HTTPException(404, "No completed transcripts for this selection")
    session.add(thread)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        thread = await _owned(session, owner, body.id)
        if (thread.scope, thread.subject_id, thread.lecture_ids) != (
            body.scope,
            body.subject_id,
            ids,
        ):
            raise HTTPException(409, "Conversation already exists") from None
    return Info.model_validate(thread)


@router.get("/{thread_id}")
async def read(
    thread_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
    before: int | None = Query(None, ge=1, le=2_147_483_647),
) -> Conversation:
    thread = await _owned(session, user.id, thread_id)
    rows = await _history(session, thread, limit=PAGE, before=before)
    return Conversation(
        thread=Info.model_validate(thread),
        turns=await _turns(session, thread, rows),
        selection=await selection_titles(session, thread),
        can_ask=await _allowed(session, settings, user.id),
        available=await available(session, thread),
    )


async def _replay(session: SessionDep, thread: TutorThread, body: Ask) -> Turn | None:
    row = await session.get(TutorTurn, (thread.id, body.request_id))
    if row and row.question == body.question and row.position == body.version + 1:
        return (await _turns(session, thread, [row]))[0]
    if row or thread.version != body.version:
        raise HTTPException(409, "Conversation changed")
    return None


@router.post("/{thread_id}/ask", dependencies=[Depends(limit_chat)])
async def ask(
    thread_id: UUID, body: Ask, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> Turn:
    owner = user.id
    thread = await _owned(session, owner, thread_id)
    if turn := await _replay(session, thread, body):
        return turn
    if not await _allowed(session, settings, owner):
        raise HTTPException(403, "Course tutor requires a higher plan")
    if not await available(session, thread):
        raise HTTPException(409, "Lecture selection changed")
    history = await _history(session, thread, limit=5)
    checked = await _turns(session, thread, history)
    context = [row for row, view in zip(history, checked, strict=True) if not view.outdated]
    excerpts = await retrieve(session, thread, body.question, context)
    # Share the existing daily allowance. Never hold a user lock while awaiting a provider.
    reservation = await reserve_question(session, settings, owner)
    await session.commit()
    saved = False
    try:
        answer, sources = await CourseTutor(settings).answer(body.question, context, excerpts)
        thread = await _owned(session, owner, thread_id, lock=True)
        if turn := await _replay(session, thread, body):
            return turn
        if not await _allowed(session, settings, owner):
            raise HTTPException(403, "Course tutor requires a higher plan")
        valid = await visible_sources(session, thread, sources)
        if not await available(session, thread) or len(valid) != len(sources):
            raise HTTPException(409, "Lecture selection changed")
        if not thread.version:
            thread.title = f"{thread.title} · {body.question[:90]}"
        thread.version += 1
        thread.updated_at = datetime.now(UTC)
        session.add(
            TutorTurn(
                thread_id=thread.id,
                request_id=body.request_id,
                position=thread.version,
                question=body.question,
                answer=answer,
                sources=[s.model_dump(mode="json", exclude={"offset"}) for s in sources],
            )
        )
        await settle_question(session, settings, owner, reservation, success=bool(sources))
        await session.commit()
        saved = True
        return Turn(
            position=thread.version,
            question=body.question,
            answer=answer,
            sources=[valid[s] for s in sources],
            outdated=False,
        )
    except AIUnavailable:
        raise HTTPException(503, "Unable to verify tutor reply") from None
    except IntegrityError:
        await session.rollback()
        thread = await _owned(session, owner, thread_id)
        if turn := await _replay(session, thread, body):
            return turn
        raise HTTPException(409, "Conversation changed") from None
    finally:
        if not saved and reservation:
            with CancelScope(shield=True):
                await session.rollback()
                await settle_question(session, settings, owner, reservation, success=False)
                await session.commit()
