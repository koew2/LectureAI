"""Rebuild pending study sessions from the latest published material and progress."""

import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo

from pydantic import BaseModel
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.exam_models import Exam
from app.models import (
    AudioFile,
    Flashcard,
    LectureStatus,
    Quiz,
    QuizAttempt,
    Summary,
    Transcription,
)
from app.services.exam_materials import Topic, study_plan
from app.services.quizzes import QuizContent
from app.smart_oral_models import SmartOralExam
from app.smart_plan_models import SmartPlan, SmartPlanCompletion

SESSION_MINUTES = 5


def local_date(timezone: str) -> date:
    return datetime.now(ZoneInfo(timezone)).date()


@dataclass(frozen=True)
class Lesson:
    id: UUID
    version: UUID
    topic: Topic
    attempt: UUID | None
    has_quiz: bool
    points: list[str]
    oral_id: UUID | None = None
    oral_missed: str = ""

    @property
    def errors(self) -> int:
        return len(self.topic.mistakes) + bool(self.oral_missed)


class Task(BaseModel):
    id: UUID
    title: str
    minutes: int = SESSION_MINUTES
    kind: str
    lecture_id: UUID | None
    completed_on: date | None = None


class Day(BaseModel):
    date: date
    tasks: list[Task]


class Schedule(BaseModel):
    today: date
    days: list[Day]
    completed: list[Task]
    lecture_count: int
    mistakes: int
    unscheduled: int
    remaining_today: int


async def lessons(session: AsyncSession, plan: SmartPlan) -> list[Lesson]:
    """Include retakes in the collection and in individual lectures, on this version only."""
    scope = [
        AudioFile.user_id == plan.user_id,
        AudioFile.status == LectureStatus.completed,
        AudioFile.awaiting_capture.is_(False),
    ]
    if plan.source == "exam":
        ids = await session.scalar(
            select(Exam.lecture_ids).where(
                Exam.id == plan.exam_id, Exam.user_id == plan.user_id, Exam.status == "completed"
            )
        )
        if not ids:
            return []
        scope.append(AudioFile.id.in_([UUID(key) for key in ids]))
    else:
        if plan.source == "subject" and plan.subject_id is None:
            return []
        scope.append(AudioFile.subject_id == plan.subject_id)

    latest = (
        select(QuizAttempt.id)
        .where(QuizAttempt.quiz_id == Quiz.id)
        .order_by(QuizAttempt.created_at.desc(), QuizAttempt.id.desc())
        .limit(1)
        .correlate(Quiz)
        .scalar_subquery()
    )
    remaining = (
        select(func.count(Flashcard.id))
        .where(Flashcard.summary_id == Summary.id, Flashcard.studied.is_(False))
        .scalar_subquery()
    )
    oral = (
        select(
            SmartOralExam.id,
            SmartOralExam.lecture_id,
            SmartOralExam.summary_id,
            SmartOralExam.feedback,
            func.row_number()
            .over(
                partition_by=SmartOralExam.summary_id,
                order_by=(SmartOralExam.completed_at.desc(), SmartOralExam.id.desc()),
            )
            .label("position"),
        )
        .where(
            SmartOralExam.user_id == plan.user_id,
            SmartOralExam.completed_at.is_not(None),
        )
        .subquery()
    )
    rows = await session.execute(
        select(
            AudioFile.id,
            AudioFile.filename,
            Summary.id.label("version"),
            func.substr(Summary.structured_markdown, 1, 500).label("notes"),
            Summary.key_points_json,
            Quiz.questions,
            QuizAttempt.id.label("attempt"),
            QuizAttempt.answers,
            remaining.label("remaining"),
            (func.length(func.trim(Transcription.clean_text, " \n\t\r\f\v")) > 0).label(
                "has_transcript"
            ),
            oral.c.id.label("oral_id"),
            oral.c.feedback,
        )
        .select_from(AudioFile)
        .join(Summary, Summary.file_id == AudioFile.id)
        .outerjoin(Transcription, Transcription.file_id == AudioFile.id)
        .outerjoin(Quiz, and_(Quiz.summary_id == Summary.id, Quiz.lecture_id == AudioFile.id))
        .outerjoin(QuizAttempt, and_(QuizAttempt.quiz_id == Quiz.id, QuizAttempt.id == latest))
        .outerjoin(
            oral,
            and_(
                oral.c.lecture_id == AudioFile.id,
                oral.c.summary_id == Summary.id,
                oral.c.position == 1,
            ),
        )
        .where(*scope)
        .order_by(AudioFile.created_at, AudioFile.id)
    )
    # A course can have several recordings with identical generated headings.
    # Distinguish their tasks using the filenames visible in the library.
    records = rows.all()
    titles = []
    for row in records:
        heading = re.search(r"^#{1,6}[ \t]+(.{1,160})$", row.notes, re.MULTILINE)
        titles.append(heading.group(1).strip() if heading else "")
    counts = Counter(titles)
    result: list[Lesson] = []
    for row, title in zip(records, titles, strict=True):
        if not title or counts[title] > 1:
            title = row.filename or f"Лекция {str(row.id)[:8]}"
        mistakes = []
        if row.attempt:
            content = QuizContent.model_validate({"questions": row.questions})
            mistakes = [
                q.recommendation
                for q in content.review(row.answers)
                if q.selected_index != q.correct_index
            ]
        result.append(
            Lesson(
                id=row.id,
                version=row.version,
                topic=Topic(title, mistakes, row.attempt is not None, row.remaining),
                attempt=row.attempt,
                has_quiz=bool(row.questions or row.has_transcript),
                points=row.key_points_json,
                oral_id=row.oral_id,
                oral_missed=(
                    row.feedback.get("missed", "")
                    if row.feedback and row.feedback.get("grade", 5) < 5
                    else ""
                ),
            )
        )
    return result


def _words(text: str) -> set[str]:
    # Match common inflections of a topic in the student's free-form goal.
    return {word[:5] for word in re.findall(r"[^\W\d_]{4,}", text.casefold())}


def _activities(plan: SmartPlan, items: list[Lesson], *, exam_day: bool) -> list[Task]:
    terms = _words(plan.goal)

    def priority(item: Lesson) -> tuple[int, int, bool, int]:
        topic = item.topic
        relevance = len(terms & _words(" ".join([topic.title, *item.points])))
        return -item.errors, -relevance, topic.tested, -topic.remaining_cards

    def task(item: Lesson, kind: str, title: str, key: str = "") -> Task:
        # A new quiz attempt can bring back an error. It must not also bring back
        # a completed reading assignment for an unchanged version of the notes.
        return Task(
            id=uuid5(plan.id, f"{item.version}:{kind}:{key}"),
            kind=kind,
            title=title,
            lecture_id=item.id,
        )

    if not items:
        return []
    ordered = sorted(items, key=priority)
    errors = []
    practice = []
    for item in ordered:
        topic = item.topic
        if item.oral_missed:
            errors.append(
                task(
                    item,
                    "oral",
                    f"Дополни устный ответ по теме «{topic.title}». {item.oral_missed}",
                    str(item.oral_id),
                )
            )
        for index, tip in enumerate(topic.mistakes):
            errors.append(
                task(
                    item,
                    "mistake",
                    f"Разбери ошибку по теме «{topic.title}». {tip}",
                    f"{item.attempt}:{index}",
                )
            )
        if exam_day:
            continue
        if not topic.tested:
            practice.append(
                task(item, "summary", f"Выпиши главную мысль конспекта «{topic.title}».")
            )
        if topic.remaining_cards:
            count = min(topic.remaining_cards, 5)
            unit = "карточку" if count == 1 else "карточки" if count < 5 else "карточек"
            practice.append(task(item, "cards", f"Повтори {count} {unit} по теме «{topic.title}»."))
        if item.has_quiz and (not topic.tested or topic.mistakes):
            action = "Пересдай" if topic.tested else "Пройди"
            practice.append(
                task(item, "quiz", f"{action} тест «{topic.title}».", str(item.attempt))
            )
    # A new goal or retake date deserves a fresh check, but reordered topics do not.
    goal = " ".join(plan.goal.casefold().split())
    last = Task(
        id=uuid5(plan.id, f"recap:{plan.exam_date}:{goal}"),
        kind="recap",
        title=f"Проверь, достигнута ли цель «{plan.goal}». Объясни главное без конспекта.",
        lecture_id=ordered[0].id,
    )
    return [*errors, *practice, last]


def schedule(plan: SmartPlan, items: list[Lesson], marks: list[Task], today: date) -> Schedule:
    """Fit five-minute activities into the existing exam calendar, reserving exam day."""
    done = {task.id for task in marks}
    spent = sum(task.minutes for task in marks if task.completed_on == today)
    exam_day = plan.exam_date == today
    budget = min(plan.minutes_per_day, 10) if exam_day else plan.minutes_per_day
    result = Schedule(
        today=today,
        days=[],
        completed=marks,
        lecture_count=len(items),
        mistakes=sum(item.errors for item in items),
        unscheduled=0,
        remaining_today=max(0, budget - spent) if plan.exam_date >= today else 0,
    )
    if plan.exam_date < today or not items:
        return result
    pending = [task for task in _activities(plan, items, exam_day=exam_day) if task.id not in done]
    if not pending:
        return result
    # Reuse the earlier exam planner's spacing. Split its grouped mistakes into
    # separate sessions when the student's time budget requires additional days.
    calendar = study_plan([item.topic for item in items], today, plan.exam_date)
    dates = [day.date for day in calendar]
    slots = budget // SESSION_MINUTES
    used = spent // SESSION_MINUTES
    span = max(1, (plan.exam_date - today).days)
    total = used + len(pending)
    if total > slots * len(dates) or total < len(dates):
        sessions = min(total, span)
        dates = [
            today + timedelta(days=i * (span - 1) // max(1, sessions - 1)) for i in range(sessions)
        ]
    # Keep today's completed slots in the distribution. A checkmark should
    # not cause new work to be pulled into a day that was just completed.
    position = 0
    for index, current in enumerate(dates):
        remaining = len(dates) - index
        count = min(slots, (len(pending) - position + used + remaining - 1) // remaining)
        take = max(0, count - used)
        used = 0
        batch = pending[position : position + take]
        if batch:
            result.days.append(Day(date=current, tasks=batch))
            position += len(batch)
    # On exam day the short warm-up is the entire programme. There is no backlog.
    if not exam_day:
        result.unscheduled = len(pending) - position
    return result


async def current_schedule(session: AsyncSession, plan: SmartPlan, today: date) -> Schedule:
    items = await lessons(session, plan)
    current = {item.id for item in items}
    rows = await session.scalars(
        select(SmartPlanCompletion)
        .where(
            SmartPlanCompletion.plan_id == plan.id,
            SmartPlanCompletion.completed_on.is_not(None),
        )
        .order_by(SmartPlanCompletion.completed_on.desc(), SmartPlanCompletion.task_id)
    )
    marks = [
        Task(
            id=row.task_id,
            lecture_id=row.lecture_id if row.lecture_id in current else None,
            title=row.title,
            kind=row.kind,
            minutes=row.minutes,
            completed_on=row.completed_on,
        )
        for row in rows
    ]
    return schedule(plan, items, marks, today)
