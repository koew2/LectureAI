"""One exam submission grades whole published quizzes and updates lecture progress."""

from collections import Counter
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.exam_models import Exam, ExamAttempt
from app.models import AudioFile, Flashcard, LectureStatus, Quiz, QuizAttempt, Summary
from app.schemas import FlashcardResponse
from app.services.exam_materials import Guide, StudyDay, Term, Topic, review_topics, study_plan
from app.services.quizzes import Question, QuizContent, ReviewedQuestion


class ExamCard(FlashcardResponse):
    lecture_id: UUID


class ExamResult(BaseModel):
    id: UUID
    correct_count: int
    total_count: int
    score: int
    created_at: datetime
    review: list[ReviewedQuestion]


class PracticeQuiz(BaseModel):
    questions: list[Question]
    latest: ExamResult | None
    attempts: int


class Materials(BaseModel):
    structured_markdown: str
    terms: list[Term]
    questions: list[str]
    cards: list[ExamCard]
    plan: list[StudyDay]
    review_topics: list[str]
    quiz: PracticeQuiz


async def _quizzes(session: AsyncSession, exam: Exam, guide: Guide) -> dict[UUID, QuizContent]:
    # A quiz's summary may have been replaced. Grade the exact saved version so an
    # already open practice test can never be graded against different questions.
    rows = await session.scalars(
        select(Quiz)
        .join(AudioFile, AudioFile.id == Quiz.lecture_id)
        .where(Quiz.id.in_(guide.quiz_ids), AudioFile.user_id == exam.user_id)
    )
    saved = {quiz.id: quiz for quiz in rows}
    quizzes = {}
    for key, lecture in zip(guide.quiz_ids, exam.lecture_ids, strict=True):
        if key not in saved or str(saved[key].lecture_id) != lecture:
            raise HTTPException(409, "Exam quiz is unavailable")
        quizzes[key] = QuizContent.model_validate({"questions": saved[key].questions})
    return quizzes


async def _attempt_answers(
    session: AsyncSession, attempt: ExamAttempt, quiz_ids: list[UUID]
) -> dict[UUID, list[int]]:
    rows = await session.execute(
        select(QuizAttempt.quiz_id, QuizAttempt.answers).where(
            QuizAttempt.id == attempt.quiz_attempt_id, QuizAttempt.quiz_id.in_(quiz_ids)
        )
    )
    return dict(rows.tuples().all())


async def _latest_answers(session: AsyncSession, quiz_ids: list[UUID]) -> dict[UUID, list[int]]:
    # Include any later attempts taken from the individual lecture screen.
    ranked = (
        select(
            QuizAttempt.quiz_id,
            QuizAttempt.answers,
            func.row_number()
            .over(
                partition_by=QuizAttempt.quiz_id,
                order_by=(QuizAttempt.created_at.desc(), QuizAttempt.id.desc()),
            )
            .label("position"),
        )
        .where(QuizAttempt.quiz_id.in_(quiz_ids))
        .subquery()
    )
    rows = await session.execute(
        select(ranked.c.quiz_id, ranked.c.answers).where(ranked.c.position == 1)
    )
    return dict(rows.tuples().all())


async def submit(
    session: AsyncSession,
    exam: Exam,
    guide: Guide,
    quizzes: dict[UUID, QuizContent],
    attempt_id: UUID,
    answers: list[int],
) -> None:
    # The caller locks the exam row before looking up the browser submission ID.
    existing = await session.get(ExamAttempt, (exam.id, attempt_id))
    if existing is not None:
        saved = await _attempt_answers(session, existing, guide.quiz_ids)
        if [a for key in guide.quiz_ids for a in saved[key]] != answers:
            raise HTTPException(409, "Attempt already submitted")
        return
    if len(answers) != sum(len(q.questions) for q in quizzes.values()):
        raise HTTPException(422, "Answer every question")
    submission = ExamAttempt(
        id=attempt_id, exam_id=exam.id, quiz_attempt_id=uuid4(), created_at=datetime.now(UTC)
    )
    start = 0
    for key, content in quizzes.items():
        selection = answers[start : start + len(content.questions)]
        try:
            correct, score = content.grade(selection)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        session.add(
            QuizAttempt(
                id=submission.quiz_attempt_id,
                quiz_id=key,
                answers=selection,
                correct_count=correct,
                total_count=len(selection),
                score=score,
                created_at=submission.created_at,
            )
        )
        start += len(selection)
    session.add(submission)
    await session.flush()


async def _cards(session: AsyncSession, exam: Exam) -> list[ExamCard]:
    rows = await session.execute(
        select(Flashcard, AudioFile.id)
        .join(Summary, Summary.id == Flashcard.summary_id)
        .join(AudioFile, AudioFile.id == Summary.file_id)
        .where(
            AudioFile.id.in_([UUID(v) for v in exam.lecture_ids]),
            AudioFile.user_id == exam.user_id,
            AudioFile.status == LectureStatus.completed,
        )
        .order_by(Flashcard.id)
    )
    return [
        ExamCard(
            lecture_id=lecture_id,
            id=card.id,
            question=card.question,
            answer=card.answer,
            studied=card.studied,
        )
        for card, lecture_id in rows
    ]


async def practice(
    session: AsyncSession, exam: Exam, *, submission: tuple[UUID, list[int]] | None = None
) -> Materials | None:
    if exam.status != "completed" or not exam.materials:
        if submission is not None:
            raise HTTPException(409, "Exam is not ready")
        return None
    guide = Guide.model_validate(exam.materials)
    quizzes = await _quizzes(session, exam, guide)
    if submission is not None:
        await submit(session, exam, guide, quizzes, *submission)
    row = (
        await session.execute(
            select(ExamAttempt, func.count().over())
            .where(ExamAttempt.exam_id == exam.id)
            .order_by(ExamAttempt.created_at.desc(), ExamAttempt.id.desc())
            .limit(1)
        )
    ).one_or_none()
    latest = None
    if row:
        attempt = row[0]
        saved = await _attempt_answers(session, attempt, guide.quiz_ids)
        review = [q for key, quiz in quizzes.items() for q in quiz.review(saved[key])]
        correct = sum(q.correct_index == q.selected_index for q in review)
        total = len(review)
        latest = ExamResult(
            id=attempt.id,
            correct_count=correct,
            total_count=total,
            score=(correct * 100 + total // 2) // total,
            created_at=attempt.created_at.replace(tzinfo=attempt.created_at.tzinfo or UTC),
            review=review,
        )
    cards = await _cards(session, exam)
    remaining = Counter(str(card.lecture_id) for card in cards if not card.studied)
    recent = await _latest_answers(session, guide.quiz_ids)
    topics = []
    for index, (key, quiz) in enumerate(quizzes.items()):
        mistakes = []
        if key in recent:
            mistakes = [
                q.recommendation
                for q in quiz.review(recent[key])
                if q.selected_index != q.correct_index
            ]
        topics.append(
            Topic(
                title=guide.titles[index],
                mistakes=mistakes,
                tested=key in recent,
                remaining_cards=remaining[exam.lecture_ids[index]],
            )
        )
    return Materials(
        structured_markdown=guide.structured_markdown,
        terms=guide.terms,
        questions=guide.questions,
        cards=cards,
        plan=study_plan(topics, datetime.now(UTC).date(), exam.exam_date),
        review_topics=review_topics(topics),
        quiz=PracticeQuiz(
            questions=[
                Question(question=q.question, options=q.options)
                for quiz in quizzes.values()
                for q in quiz.questions
            ],
            latest=latest,
            attempts=row[1] if row else 0,
        ),
    )
