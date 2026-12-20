"""A student's queue, review history and synchronization with manual card marks."""

from datetime import UTC, datetime, time, timedelta
from math import ceil
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import ColumnElement, Select, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AudioFile, Flashcard, LectureStatus, Summary
from app.services.checkout import utc
from app.smart_review_models import ReviewAnswer, ReviewCard

Rating = Literal["again", "hard", "good", "easy"]
DAY = 24 * 60
KNOWN_DELAY = timedelta(days=3)


class Question(BaseModel):
    id: UUID
    version: int
    lecture_id: UUID
    filename: str | None
    question: str
    answer: str
    studied: bool
    intervals: dict[Rating, int]


class Answer(BaseModel):
    question: str | None
    rating: str
    answered_at: datetime
    due_at: datetime


class Queue(BaseModel):
    total: int
    due: int
    later_today: int
    answered_today: int
    next_at: datetime | None
    now: datetime
    card: Question | None
    recent: list[Answer]


def intervals(schedule: ReviewCard | None) -> dict[Rating, int]:
    """Whole-day intervals after a successful recall, ten minutes after a lapse."""
    days = schedule.interval_minutes / DAY if schedule else 0
    streak = min(schedule.streak, 5) if schedule else 0

    def grow(minimum: int, factor: float) -> int:
        return min(365, max(minimum, ceil(days * factor))) * DAY

    return {
        "again": 10,
        "hard": grow(1, 1.2),
        "good": grow(3, 2 + 0.1 * streak),
        "easy": grow(7, 2.8 + 0.15 * streak),
    }


def _cards(user_id: UUID) -> Select[tuple[Flashcard, AudioFile, ReviewCard]]:
    return (
        select(Flashcard, AudioFile, ReviewCard)
        .select_from(AudioFile)
        .join(Summary, Summary.file_id == AudioFile.id)
        .join(Flashcard, Flashcard.summary_id == Summary.id)
        .outerjoin(
            ReviewCard,
            and_(ReviewCard.user_id == user_id, ReviewCard.card_id == Flashcard.id),
        )
        .where(
            AudioFile.user_id == user_id,
            AudioFile.status == LectureStatus.completed,
            AudioFile.awaiting_capture.is_(False),
        )
    )


def _due(at: datetime) -> ColumnElement[bool]:
    # Older cards have no mark timestamp. Give studied ones three days from publication.
    return or_(
        ReviewCard.due_at <= at,
        and_(
            ReviewCard.card_id.is_(None),
            or_(Flashcard.studied.is_(False), AudioFile.updated_at <= at - KNOWN_DELAY),
        ),
    )


async def due_count(session: AsyncSession, user_id: UUID, now: datetime) -> int:
    statement = _cards(user_id).where(_due(now)).with_only_columns(func.count(Flashcard.id))
    return (await session.scalar(statement)) or 0


async def queue(session: AsyncSession, user_id: UUID, zone: ZoneInfo, now: datetime) -> Queue:
    """Return one question and counts, regardless of the total size of the library."""
    today = now.astimezone(zone).date()
    start = datetime.combine(today, time.min, zone).astimezone(UTC)
    end = datetime.combine(today, time.max, zone).astimezone(UTC)
    cards = _cards(user_id)
    totals = cards.with_only_columns(
        func.count(Flashcard.id),
        func.count().filter(_due(now)),
        func.count().filter(_due(end)),
        func.min(ReviewCard.due_at).filter(ReviewCard.due_at > now),
        func.min(AudioFile.updated_at).filter(
            ReviewCard.card_id.is_(None),
            Flashcard.studied.is_(True),
            AudioFile.updated_at > now - KNOWN_DELAY,
        ),
    )
    total, due, by_end, upcoming, known = (await session.execute(totals)).one()
    next_at = [utc(upcoming)] if upcoming else []
    if known:
        next_at.append(utc(known) + KNOWN_DELAY)

    first = (
        cards.where(_due(now))
        .order_by(
            ReviewCard.due_at.asc().nulls_last(),
            Flashcard.studied,
            AudioFile.created_at,
            Flashcard.id,
        )
        .limit(1)
    )
    row = (await session.execute(first)).first()
    question = None
    if row:
        card, lecture, schedule = row
        question = Question(
            id=card.id,
            version=schedule.version if schedule else 0,
            lecture_id=lecture.id,
            filename=lecture.filename,
            question=card.question,
            answer=card.answer,
            studied=card.studied,
            intervals=intervals(schedule),
        )
    answered_today = await session.scalar(
        select(func.count())
        .select_from(ReviewAnswer)
        .where(ReviewAnswer.user_id == user_id, ReviewAnswer.answered_at.between(start, now))
    )
    # The answer log survives republication. Show question text only for currently
    # published cards from lectures the student still owns.
    live = cards.with_only_columns(Flashcard.id, Flashcard.question).subquery()
    history = (
        select(ReviewAnswer, live.c.question)
        .outerjoin(live, live.c.id == ReviewAnswer.card_id)
        .where(ReviewAnswer.user_id == user_id)
        .order_by(ReviewAnswer.answered_at.desc(), ReviewAnswer.version.desc())
        .limit(8)
    )
    recent = [
        Answer(
            question=text,
            rating=item.rating,
            answered_at=utc(item.answered_at),
            due_at=utc(item.due_at),
        )
        for item, text in await session.execute(history)
    ]
    return Queue(
        total=total,
        due=due,
        later_today=by_end - due,
        answered_today=answered_today or 0,
        next_at=min(next_at, default=None),
        now=now,
        card=question,
        recent=recent,
    )


def _schedule(
    session: AsyncSession, user_id: UUID, card_id: UUID, existing: ReviewCard | None
) -> ReviewCard:
    if existing is None:
        existing = ReviewCard(user_id=user_id, card_id=card_id, version=0, streak=0)
        session.add(existing)
    existing.version += 1
    return existing


async def manual_mark(session: AsyncSession, user_id: UUID, card: Flashcard, studied: bool) -> None:
    """A deliberate change in the original card view overrides its due date once."""
    if card.studied == studied:
        return
    card.studied = studied
    current = await session.get(ReviewCard, (user_id, card.id))
    schedule = _schedule(session, user_id, card.id, current)
    schedule.streak = schedule.interval_minutes = 0
    schedule.due_at = datetime.now(UTC) + (KNOWN_DELAY if studied else timedelta())


async def rate(
    session: AsyncSession, user_id: UUID, card_id: UUID, version: int, rating: Rating, now: datetime
) -> None:
    # Both the worker publishing fresh notes and the manual card endpoint lock the
    # lecture first. Read the schedule in a NEW statement after acquiring this lock.
    lecture_id = await session.scalar(
        _cards(user_id)
        .with_only_columns(AudioFile.id)
        .where(Flashcard.id == card_id)
        .with_for_update(of=AudioFile)
    )
    if not lecture_id:
        raise HTTPException(404, "Карточка недоступна. Обнови очередь.")
    row = (
        await session.execute(
            _cards(user_id).where(AudioFile.id == lecture_id, Flashcard.id == card_id, _due(now))
        )
    ).first()
    if not row or (row[2].version if row[2] else 0) != version:
        # A question version is also the idempotency key for a lost HTTP response.
        prior = await session.get(ReviewAnswer, (user_id, card_id, version))
        if prior and prior.rating == rating:
            return
        raise HTTPException(409, "Расписание карточки изменилось. Обнови очередь.")
    card, _, current = row
    delay = intervals(current)[rating]
    schedule = _schedule(session, user_id, card_id, current)
    card.studied = rating in ("good", "easy")
    schedule.streak = schedule.streak + 1 if card.studied else 0
    schedule.interval_minutes = delay
    schedule.due_at = now + timedelta(minutes=delay)
    session.add(
        ReviewAnswer(
            user_id=user_id,
            card_id=card.id,
            version=version,
            rating=rating,
            answered_at=now,
            due_at=schedule.due_at,
        )
    )
    await session.commit()
