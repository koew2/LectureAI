"""On-demand lecture quizzes and server-graded, replay-safe attempts."""

import asyncio
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID
from weakref import WeakValueDictionary

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, SessionDep, SettingsDep
from app.api.limits import limit_chat
from app.models import AudioFile, LectureStatus, Quiz, QuizAttempt, Summary, Transcription
from app.schemas import ORMModel
from app.services.ai import AIService, AIUnavailable
from app.services.event_log import record_event
from app.services.quizzes import Question, QuizContent, ReviewedQuestion


async def _private_response(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(
    prefix="/lectures/{file_id}/quiz", tags=["Quizzes"], dependencies=[Depends(_private_response)]
)

# Coalesce repeated clicks on this instance. Database locks below also serialize
# publication and grading across instances, without holding a connection for AI.
_generating: WeakValueDictionary[tuple[UUID, UUID], asyncio.Lock] = WeakValueDictionary()


class SubmitAnswers(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quiz_id: UUID
    attempt_id: UUID
    answers: list[Annotated[int, Field(strict=True, ge=0, le=4)]] = Field(
        min_length=1, max_length=8
    )


class AttemptSummary(ORMModel):
    id: UUID
    correct_count: int
    total_count: int
    score: int
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def as_utc(cls, value: datetime) -> datetime:
        # SQLite does not retain the UTC offset on round trips.
        return value.replace(tzinfo=value.tzinfo or UTC)


class AttemptResult(AttemptSummary):
    review: list[ReviewedQuestion]


class QuizResponse(BaseModel):
    id: UUID
    questions: list[Question]
    attempts: list[AttemptSummary]
    latest: AttemptResult | None


async def _current_quiz(
    session: AsyncSession, file_id: UUID, user_id: UUID, *, lock: bool = False
) -> tuple[UUID, Quiz | None]:
    statement = select(AudioFile.status).where(
        AudioFile.id == file_id, AudioFile.user_id == user_id
    )
    status = await session.scalar(statement.with_for_update() if lock else statement)
    if status is None:
        raise HTTPException(status_code=404, detail="Lecture not found")
    if status != LectureStatus.completed:
        raise HTTPException(status_code=409, detail="Lecture processing is not completed")
    # Read the current version after acquiring the row lock. Processing also
    # locks this lecture before replacing the summary.
    row = (
        await session.execute(
            select(Summary.id, Quiz)
            .outerjoin(Quiz, (Quiz.summary_id == Summary.id) & (Quiz.lecture_id == file_id))
            .where(Summary.file_id == file_id)
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=409, detail="Lecture materials are unavailable")
    return row[0], row[1]


def _result(content: QuizContent, attempt: QuizAttempt) -> AttemptResult:
    return AttemptResult(
        **AttemptSummary.model_validate(attempt).model_dump(),
        review=content.review(attempt.answers),
    )


async def _response(session: AsyncSession, quiz: Quiz) -> QuizResponse:
    content = QuizContent.model_validate({"questions": quiz.questions})
    attempts = (
        await session.scalars(
            select(QuizAttempt)
            .where(QuizAttempt.quiz_id == quiz.id)
            .order_by(QuizAttempt.created_at.desc(), QuizAttempt.id.desc())
        )
    ).all()
    return QuizResponse(
        id=quiz.id,
        questions=[Question(question=q.question, options=q.options) for q in content.questions],
        attempts=[AttemptSummary.model_validate(a) for a in attempts],
        latest=_result(content, attempts[0]) if attempts else None,
    )


@router.get("")
async def get_quiz(file_id: UUID, user: CurrentUser, session: SessionDep) -> QuizResponse | None:
    """Look up a saved quiz and the student's latest review without calling AI."""
    _, quiz = await _current_quiz(session, file_id, user.id)
    return await _response(session, quiz) if quiz else None


@router.post("", dependencies=[Depends(limit_chat)])
async def generate_quiz(
    file_id: UUID, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> QuizResponse:
    """Generate once per published summary, including lectures predating this feature."""
    user_id = user.id
    await session.rollback()
    async with _generating.setdefault((user_id, file_id), asyncio.Lock()):
        summary_id, quiz = await _current_quiz(session, file_id, user_id)
        if quiz:
            return await _response(session, quiz)
        source = (
            await session.execute(
                select(
                    Transcription.clean_text,
                    Summary.key_points_json,
                    AudioFile.language,
                    AudioFile.detected_language,
                )
                .select_from(AudioFile)
                .join(Transcription, Transcription.file_id == AudioFile.id)
                .join(Summary, Summary.file_id == AudioFile.id)
                .where(
                    AudioFile.id == file_id,
                    AudioFile.user_id == user_id,
                    Summary.id == summary_id,
                    AudioFile.status == LectureStatus.completed,
                )
            )
        ).one_or_none()
        if source is None or not source.clean_text.strip():
            raise HTTPException(status_code=409, detail="Lecture transcript is unavailable")
        await session.rollback()
        language = source.detected_language if source.language == "auto" else source.language
        try:
            content = await AIService(settings).generate_quiz(
                source.clean_text, source.key_points_json, language=language
            )
        except AIUnavailable as exc:
            await record_event(
                session,
                "quiz_failed",
                user_id=user_id,
                lecture_id=file_id,
                error=exc,
                status_code=503,
            )
            raise HTTPException(status_code=503, detail="AI provider is unavailable") from None

        current_id, quiz = await _current_quiz(session, file_id, user_id, lock=True)
        if current_id != summary_id:
            raise HTTPException(status_code=409, detail="Lecture materials changed")
        if quiz is None:
            quiz = Quiz(
                lecture_id=file_id,
                summary_id=summary_id,
                questions=content.model_dump()["questions"],
            )
            session.add(quiz)
            await session.commit()
        return await _response(session, quiz)


@router.post("/attempts")
async def submit_answers(
    file_id: UUID, body: SubmitAnswers, user: CurrentUser, session: SessionDep
) -> AttemptResult:
    """Grade one complete set of answers. Replaying a request returns the same result."""
    _, quiz = await _current_quiz(session, file_id, user.id, lock=True)
    if quiz is None or quiz.id != body.quiz_id:
        raise HTTPException(status_code=409, detail="Quiz has changed")
    content = QuizContent.model_validate({"questions": quiz.questions})
    attempt = await session.get(QuizAttempt, (quiz.id, body.attempt_id))
    if attempt is not None:
        if attempt.answers != body.answers:
            raise HTTPException(status_code=409, detail="Attempt already submitted")
        return _result(content, attempt)
    try:
        correct, score = content.grade(body.answers)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    attempt = QuizAttempt(
        id=body.attempt_id,
        quiz_id=quiz.id,
        answers=body.answers,
        correct_count=correct,
        total_count=len(body.answers),
        score=score,
        created_at=datetime.now(UTC),
    )
    session.add(attempt)
    await session.commit()
    return _result(content, attempt)


@router.get("/attempts/{attempt_id}")
async def get_attempt(
    file_id: UUID, attempt_id: UUID, user: CurrentUser, session: SessionDep
) -> AttemptResult:
    """Review a previous submission with its correct answers and study suggestions."""
    _, quiz = await _current_quiz(session, file_id, user.id)
    if quiz is None:
        raise HTTPException(status_code=404, detail="Attempt not found")
    attempt = await session.get(QuizAttempt, (quiz.id, attempt_id))
    if attempt is None:
        raise HTTPException(status_code=404, detail="Attempt not found")
    return _result(QuizContent.model_validate({"questions": quiz.questions}), attempt)
