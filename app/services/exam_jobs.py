"""Prepare a saved exam without holding a database transaction during inference."""

import re
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.exam_models import Exam
from app.models import AudioFile, Flashcard, LectureStatus, Quiz, Summary, Transcription, User
from app.services.ai import AIUnavailable, relevant_context
from app.services.event_log import add_event
from app.services.exam_materials import (
    CollectionTooLarge,
    ExamAI,
    Source,
    assemble,
    collection_chunks,
)
from app.services.quizzes import QuizContent


class SourcesChanged(Exception):
    """Some selected lecture is unavailable or has been reprocessed."""


def schedule_exam(exam: Exam, settings: Settings) -> None:
    exam.status = "pending"
    exam.error_message = None
    exam.processed_count = 0
    exam.recovery_attempts = 0
    exam.next_dispatch_at = datetime.now(UTC) + timedelta(seconds=settings.lecture_stall_seconds)


async def selected_summaries(
    session: AsyncSession,
    user_id: UUID,
    subject_id: UUID | None,
    lecture_ids: list[UUID],
    *,
    lock: bool = False,
) -> list[str]:
    statement = (
        select(AudioFile.id, Summary.id)
        .join(Summary, Summary.file_id == AudioFile.id)
        .where(
            AudioFile.id.in_(lecture_ids),
            AudioFile.user_id == user_id,
            AudioFile.subject_id == subject_id,
            AudioFile.status == LectureStatus.completed,
        )
        .order_by(AudioFile.id)
    )
    if lock:
        statement = statement.with_for_update(of=AudioFile)
    versions = dict((await session.execute(statement)).tuples().all())
    if len(versions) != len(lecture_ids):
        raise SourcesChanged
    return [str(versions[key]) for key in lecture_ids]


async def _sources(session: AsyncSession, exam: Exam) -> list[Source]:
    rows = await session.execute(
        select(AudioFile, Summary, Quiz.id)
        .join(User, User.id == AudioFile.user_id)
        .join(Summary, Summary.file_id == AudioFile.id)
        .outerjoin(Quiz, (Quiz.summary_id == Summary.id) & (Quiz.lecture_id == AudioFile.id))
        .where(
            User.id == exam.user_id,
            User.is_active.is_(True),
            AudioFile.subject_id == exam.subject_id,
            AudioFile.status == LectureStatus.completed,
            Summary.id.in_([UUID(v) for v in exam.summary_ids]),
        )
    )
    indexed = {str(lecture.id): (lecture, summary, quiz) for lecture, summary, quiz in rows}
    sources: list[Source] = []
    for index, key in enumerate(exam.lecture_ids):
        if key not in indexed:
            raise SourcesChanged
        lecture, summary, quiz_id = indexed[key]
        if str(summary.id) != exam.summary_ids[index]:
            raise SourcesChanged
        heading = re.search(r"^#{1,6}[ \t]+(.+)$", summary.structured_markdown, re.MULTILINE)
        title = heading.group(1).strip() if heading else ""
        if not title or len(title) > 160:
            title = lecture.filename or f"Лекция {index + 1}"
        sources.append(
            Source(
                lecture_id=lecture.id,
                summary_id=summary.id,
                title=title,
                notes=summary.structured_markdown,
                points=summary.key_points_json,
                language=(
                    lecture.detected_language if lecture.language == "auto" else lecture.language
                ),
                quiz_id=quiz_id,
            )
        )
    return sources


async def _lecture_quiz(exam: Exam, source: Source, session: AsyncSession, ai: ExamAI) -> UUID:
    generated = None
    if source.quiz_id is None:
        # Fetch one recording at a time. Some legacy lectures retain only their notes.
        transcript = await session.scalar(
            select(Transcription.clean_text)
            .join(AudioFile, AudioFile.id == Transcription.file_id)
            .join(Summary, Summary.file_id == AudioFile.id)
            .where(
                AudioFile.id == source.lecture_id,
                AudioFile.user_id == exam.user_id,
                AudioFile.status == LectureStatus.completed,
                Summary.id == source.summary_id,
            )
        )
        await session.commit()
        # Quiz creation samples the whole transcript, including the end.
        # The guide itself always consumes all chunks, not a sampled context.
        size = ai.settings.ai_chunk_chars
        context = relevant_context(transcript or source.content, "", chunk_chars=size // 8)
        points = relevant_context("\n".join(source.points), "", chunk_chars=min(1400, size // 16))
        generated = await ai.generate_quiz(context, [points], language=source.language)

    # Re-check after inference under the same lecture lock used by quiz creation
    # and card updates. A concurrent student request may have published a quiz.
    versions = await selected_summaries(
        session, exam.user_id, exam.subject_id, [source.lecture_id], lock=True
    )
    if versions != [str(source.summary_id)]:
        raise SourcesChanged
    quiz = await session.scalar(
        select(Quiz).where(
            Quiz.summary_id == source.summary_id, Quiz.lecture_id == source.lecture_id
        )
    )
    if quiz is None:
        if generated is None:
            raise SourcesChanged
        quiz = Quiz(
            lecture_id=source.lecture_id,
            summary_id=source.summary_id,
            questions=generated.model_dump()["questions"],
        )
        session.add(quiz)
    # Legacy summaries may have no flashcards. Preserve existing cards and marks.
    card = await session.scalar(
        select(Flashcard.id).where(Flashcard.summary_id == source.summary_id).limit(1)
    )
    if card is None:
        for item in QuizContent.model_validate({"questions": quiz.questions}).questions:
            session.add(
                Flashcard(
                    summary_id=source.summary_id,
                    question=item.question,
                    answer=f"{item.options[item.correct_index]}. {item.explanation}",
                )
            )
    exam.processed_count += 1
    await session.commit()
    return quiz.id


def _failure(exc: Exception) -> str:
    if isinstance(exc, CollectionTooLarge):
        return "Материал превышает лимит ИИ. Создай подборку с меньшим числом лекций."
    if isinstance(exc, SourcesChanged):
        return "Материалы лекций изменились. Проверь предмет и повтори подготовку."
    if isinstance(exc, AIUnavailable):
        return "ИИ не смог подготовить материалы. Сохранённые тесты доступны. Повтори позже."
    return "Не удалось подготовить материалы. Повтори позже."


async def process_exam(
    exam_id: UUID, factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """Claim once, checkpoint each lecture's quiz and publish one complete guide."""
    async with factory() as session:
        exam = await session.scalar(
            update(Exam)
            .where(Exam.id == exam_id, Exam.status == "pending")
            .values(status="processing", error_message=None, processed_count=0)
            .returning(Exam)
        )
        if exam is None:
            return
        await session.commit()
        try:
            sources = await _sources(session, exam)
            await session.commit()
            chunks = collection_chunks(sources, settings.ai_chunk_chars, settings.ai_max_chunks)
            ai = ExamAI(settings)
            quizzes = [await _lecture_quiz(exam, source, session, ai) for source in sources]
            # For a long set, connect the lectures before presenting the detailed
            # sections. Only issue the extra request if *every* lecture fits in it.
            overview = None
            if 1 < len(chunks) < settings.ai_max_chunks and all(s.points for s in sources):
                digest = "\n\n".join(f"{s.title}\n{s.points[0]}" for s in sources)
                if len(digest) <= settings.ai_chunk_chars:
                    overview = await ai.section(digest, overview=True)
            sections = [await ai.section(chunk) for chunk in chunks]
            guide = assemble(sources, sections, quizzes, overview)
            current = await selected_summaries(
                session,
                exam.user_id,
                exam.subject_id,
                [s.lecture_id for s in sources],
                lock=True,
            )
            if current != exam.summary_ids:
                raise SourcesChanged
            exam.materials = guide.model_dump(mode="json")
            exam.status = "completed"
            exam.next_dispatch_at = None
            await session.commit()
        except Exception as exc:
            await session.rollback()
            owner = await session.scalar(
                update(Exam)
                .where(Exam.id == exam_id, Exam.status == "processing")
                .values(status="failed", next_dispatch_at=None, error_message=_failure(exc))
                .returning(Exam.user_id)
            )
            if owner is not None:
                add_event(session, "exam_failed", user_id=owner, error=exc)
                await session.commit()
