"""Student progress for the currently published lecture materials."""

from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy import and_, func, select

from app.api.deps import CurrentUser, SessionDep
from app.models import AudioFile, Flashcard, LectureStatus, Quiz, QuizAttempt, Summary
from app.services.smart_review import due_count, manual_mark

router = APIRouter(tags=["Progress"])


class CardUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    studied: StrictBool


class CardProgress(BaseModel):
    id: UUID
    studied: bool


class LectureProgress(BaseModel):
    lecture_id: UUID
    studied_cards: int
    total_cards: int
    attempts: int
    latest_score: int | None


class StudyProgress(BaseModel):
    total_lectures: int
    completed_lectures: int
    processing_lectures: int
    duration_seconds: float
    studied_cards: int
    total_cards: int
    due_cards: int
    completed_quizzes: int
    attempts: int
    average_score: float | None
    lectures: list[LectureProgress]


@router.put("/lectures/{file_id}/cards/{card_id}")
async def set_studied(
    file_id: UUID, card_id: UUID, body: CardUpdate, user: CurrentUser, session: SessionDep
) -> CardProgress:
    """Set an explicit mark so retries and repeated clicks never count a card twice."""
    # Lock in the same order as the worker replacing a lecture's materials.
    status = await session.scalar(
        select(AudioFile.status)
        .where(AudioFile.id == file_id, AudioFile.user_id == user.id)
        .with_for_update()
    )
    if status is None:
        raise HTTPException(404, "Lecture not found")
    if status != LectureStatus.completed:
        raise HTTPException(409, "Lecture processing is not completed")
    summary = select(Summary.id).where(Summary.file_id == file_id).scalar_subquery()
    card = await session.scalar(
        select(Flashcard).where(Flashcard.id == card_id, Flashcard.summary_id == summary)
    )
    if card is None:
        raise HTTPException(404, "Flashcard not found")
    await manual_mark(session, user.id, card, body.studied)
    await session.commit()
    return CardProgress(id=card_id, studied=body.studied)


@router.get("/progress")
async def study_progress(
    user: CurrentUser, session: SessionDep, response: Response
) -> StudyProgress:
    """Count each completed lecture once and average its most recent quiz score."""
    # Rank attempts before joining cards, so neither count multiplies the other.
    # A new summary invalidates the old quiz for progress, preserving its history.
    ranked = (
        select(
            Quiz.summary_id,
            QuizAttempt.score,
            func.count().over(partition_by=Quiz.summary_id).label("attempts"),
            func.row_number()
            .over(
                partition_by=Quiz.summary_id,
                order_by=(QuizAttempt.created_at.desc(), QuizAttempt.id.desc()),
            )
            .label("position"),
        )
        .select_from(Quiz)
        .join(QuizAttempt, QuizAttempt.quiz_id == Quiz.id)
        .join(AudioFile, AudioFile.id == Quiz.lecture_id)
        .where(
            AudioFile.user_id == user.id,
            AudioFile.status == LectureStatus.completed,
            Quiz.summary_id.is_not(None),
        )
        .subquery()
    )
    statement = (
        select(
            AudioFile.id,
            AudioFile.status,
            AudioFile.duration,
            func.count(Flashcard.id).label("total_cards"),
            func.count(Flashcard.id).filter(Flashcard.studied).label("studied_cards"),
            ranked.c.attempts,
            ranked.c.score,
        )
        .select_from(AudioFile)
        .outerjoin(Summary, Summary.file_id == AudioFile.id)
        .outerjoin(Flashcard, Flashcard.summary_id == Summary.id)
        .outerjoin(ranked, and_(ranked.c.summary_id == Summary.id, ranked.c.position == 1))
        .where(AudioFile.user_id == user.id)
        .group_by(AudioFile.id, ranked.c.attempts, ranked.c.score)
        .order_by(AudioFile.created_at.desc(), AudioFile.id.desc())
    )
    rows = (await session.execute(statement)).all()
    ready = [row for row in rows if row.status == LectureStatus.completed]
    lectures = [
        LectureProgress(
            lecture_id=row.id,
            studied_cards=row.studied_cards,
            total_cards=row.total_cards,
            attempts=row.attempts or 0,
            latest_score=row.score,
        )
        for row in ready
    ]
    scores = [item.latest_score for item in lectures if item.latest_score is not None]
    response.headers["Cache-Control"] = "private, no-store"
    return StudyProgress(
        total_lectures=len(rows),
        completed_lectures=len(lectures),
        processing_lectures=sum(
            row.status in (LectureStatus.pending, LectureStatus.processing) for row in rows
        ),
        duration_seconds=sum(row.duration or 0 for row in ready),
        studied_cards=sum(item.studied_cards for item in lectures),
        total_cards=sum(item.total_cards for item in lectures),
        due_cards=await due_count(session, user.id, datetime.now(UTC)) if lectures else 0,
        completed_quizzes=len(scores),
        attempts=sum(item.attempts for item in lectures),
        average_score=round(sum(scores) / len(scores), 1) if scores else None,
        lectures=lectures,
    )
