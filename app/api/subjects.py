"""Student-owned subjects. Renaming a folder never changes its lectures."""

from uuid import UUID

from fastapi import APIRouter, HTTPException
from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError

from app.api.deps import CurrentUser, SessionDep
from app.models import AudioFile, Subject
from app.schemas import SubjectRequest, SubjectResponse

router = APIRouter(prefix="/subjects", tags=["Subjects"])


async def owned_subject(subject_id: UUID, user_id: UUID, session: SessionDep) -> Subject:
    subject = await session.scalar(
        select(Subject).where(Subject.id == subject_id, Subject.user_id == user_id)
    )
    if subject is None:
        raise HTTPException(status_code=404, detail="Subject not found")
    return subject


async def _save_name(subject: Subject, name: str, session: SessionDep) -> None:
    subject.name = name
    # Store a Unicode-aware key so concurrent writes cannot create case-only duplicates.
    subject.name_key = name.casefold()
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="Subject name already exists") from None


@router.get("")
async def list_subjects(user: CurrentUser, session: SessionDep) -> list[SubjectResponse]:
    result = await session.execute(
        select(Subject.id, Subject.name, func.count(AudioFile.id))
        .outerjoin(
            AudioFile,
            and_(AudioFile.subject_id == Subject.id, AudioFile.user_id == Subject.user_id),
        )
        .where(Subject.user_id == user.id)
        .group_by(Subject.id)
        .order_by(Subject.name_key)
    )
    return [
        SubjectResponse(id=subject_id, name=name, lecture_count=count)
        for subject_id, name, count in result
    ]


@router.post("", status_code=201)
async def create_subject(
    body: SubjectRequest, user: CurrentUser, session: SessionDep
) -> SubjectResponse:
    subject = Subject(user_id=user.id)
    session.add(subject)
    await _save_name(subject, body.name, session)
    return SubjectResponse(id=subject.id, name=subject.name, lecture_count=0)


@router.patch("/{subject_id}")
async def rename_subject(
    subject_id: UUID, body: SubjectRequest, user: CurrentUser, session: SessionDep
) -> SubjectResponse:
    subject = await owned_subject(subject_id, user.id, session)
    await _save_name(subject, body.name, session)
    count = await session.scalar(
        select(func.count(AudioFile.id)).where(
            AudioFile.user_id == user.id, AudioFile.subject_id == subject_id
        )
    )
    return SubjectResponse(id=subject.id, name=subject.name, lecture_count=count or 0)
