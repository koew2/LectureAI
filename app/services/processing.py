"""Resumable transcription, language review and atomic note publication."""

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.models import (
    AudioFile,
    Flashcard,
    LectureProcessingResult,
    LectureStatus,
    Summary,
    Transcription,
)
from app.services.ai import AIService, AITruncated, AIUnavailable
from app.services.checkout import REVIEW_HOLD, finish_lecture
from app.services.event_log import add_event
from app.services.mail import notify_lecture_owner
from app.services.material_extract import MaterialError, extract_material
from app.services.storage import discard_upload
from app.services.transcription import LANGUAGE_REVIEW_THRESHOLD, InvalidAudio, Transcriber
from app.services.trials import decode_preview, preview_path, write_preview

logger = logging.getLogger(__name__)


async def _current_attempt(session: AsyncSession, file_id: UUID, token: UUID) -> AudioFile | None:
    # A worker may survive losing its PostgreSQL connection and advisory lock. Never let
    # an obsolete attempt write over a replacement worker's transcript or final outcome.
    current: AudioFile | None = await session.scalar(
        select(AudioFile)
        .where(
            AudioFile.id == file_id,
            AudioFile.status == LectureStatus.processing,
            or_(AudioFile.user_id.is_not(None), AudioFile.trial_expires_at > datetime.now(UTC)),
            AudioFile.processing_token == token,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return current


async def _clear_summary(session: AsyncSession, file_id: UUID) -> None:
    summaries = select(Summary.id).where(Summary.file_id == file_id)
    await session.execute(delete(Flashcard).where(Flashcard.summary_id.in_(summaries)))
    await session.execute(delete(Summary).where(Summary.file_id == file_id))


def _failure_message(exc: Exception) -> str:
    if isinstance(exc, InvalidAudio | MaterialError):
        return str(exc)
    if isinstance(exc, AITruncated):
        return "AI output limit reached while generating study notes."
    if isinstance(exc, AIUnavailable):
        return "AI processing failed. Check provider configuration or limits."
    return "Lecture processing failed. Contact the project maintainer."


def _finish(lecture: AudioFile, status: LectureStatus) -> None:
    lecture.status = status
    lecture.updated_at = datetime.now(UTC)
    lecture.processing_token = None
    lecture.next_dispatch_at = None


async def process_lecture(
    file_id: UUID,
    factory: async_sessionmaker[AsyncSession],
    transcriber: Transcriber,
    ai: AIService,
    settings: Settings,
) -> None:
    """Claim a queued attempt once. The caller also holds a PostgreSQL advisory lock."""
    token = uuid4()
    now = datetime.now(UTC)
    timeout = timedelta(seconds=settings.lecture_stall_seconds)
    async with factory() as session:
        lecture = await session.scalar(
            update(AudioFile)
            .where(
                AudioFile.id == file_id,
                AudioFile.status == LectureStatus.pending,
                AudioFile.awaiting_capture.is_(False),
                or_(AudioFile.user_id.is_not(None), AudioFile.trial_expires_at > now),
            )
            .values(
                status=LectureStatus.processing,
                processing_token=token,
                updated_at=now,
                next_dispatch_at=now + timeout,
                error_message=None,
            )
            .returning(AudioFile)
        )
        if lecture is None:
            return
        saved = await session.scalar(select(Transcription).where(Transcription.file_id == file_id))
        await session.commit()
        try:
            if lecture.user_id is None and lecture.original_duration is None:
                # Checkpoint before Whisper. A redelivery can only reuse the bounded WAV.
                source = Path(lecture.file_path)
                try:
                    original, samples = await asyncio.to_thread(
                        decode_preview, settings, file_id, source
                    )
                except InvalidAudio:
                    await discard_upload(source, file_id)
                    raise
                current = await _current_attempt(session, file_id, token)
                if current is None:
                    return
                # Only the current attempt may write the WAV, while holding the row lock.
                preview = preview_path(settings, file_id)
                clipped = await asyncio.to_thread(write_preview, preview, samples)
                del samples
                current.file_path = str(preview)
                current.original_duration = original
                current.duration = clipped
                current.updated_at = datetime.now(UTC)
                await session.commit()
                await discard_upload(source, file_id)
            if saved is not None and (
                lecture.requested_language is None or lecture.source_kind != "audio"
            ):
                clean_text = saved.clean_text
            elif lecture.source_kind != "audio":
                clean_text = await asyncio.to_thread(extract_material, Path(lecture.file_path))
                current = await _current_attempt(session, file_id, token)
                if current is None:
                    return
                session.add(
                    Transcription(
                        file_id=file_id,
                        raw_text=clean_text,
                        clean_text=clean_text,
                        timestamps_json=[],
                    )
                )
                current.updated_at = datetime.now(UTC)
                current.next_dispatch_at = current.updated_at + timeout
                await session.commit()
            else:
                language = lecture.requested_language or lecture.language
                transcript = await asyncio.to_thread(
                    transcriber.transcribe, Path(lecture.file_path), language=language
                )
                clean_text = re.sub(r"\s+", " ", transcript.raw_text).strip()
                current = await _current_attempt(session, file_id, token)
                if current is None:
                    return
                if saved is None:
                    saved = Transcription(file_id=file_id)
                    session.add(saved)
                saved.raw_text = transcript.raw_text
                saved.clean_text = clean_text
                saved.timestamps_json = transcript.timestamps
                current.language = language
                current.requested_language = None
                current.detected_language = transcript.detected_language
                current.language_probability = transcript.language_probability
                # Keep the decoded duration used for the quote, including across language
                # changes. The container duration reported by Whisper can include padding.
                if current.duration is None:
                    current.duration = transcript.duration
                current.updated_at = datetime.now(UTC)
                current.next_dispatch_at = current.updated_at + timeout
                if (
                    language == "auto"
                    and transcript.language_probability is not None
                    and transcript.language_probability < LANGUAGE_REVIEW_THRESHOLD
                ):
                    _finish(current, LectureStatus.needs_review)
                    if settings.billing_mode != "off" and current.user_id is not None:
                        current.next_dispatch_at = current.updated_at + REVIEW_HOLD
                    add_event(
                        session, "language_review", user_id=current.user_id, lecture_id=file_id
                    )
                    await session.commit()
                    await notify_lecture_owner(session, settings, current)
                    return
                # Never hold a transaction across AI calls, even if the provider is offline.
                await session.commit()

            language_code = (
                lecture.detected_language if lecture.language == "auto" else lecture.language
            )
            notes = await ai.generate_notes(clean_text, language=language_code)
            current = await _current_attempt(session, file_id, token)
            if current is None:
                return
            # Keep the previous notes available until the replacement can be
            # published in the same transaction, including during language review.
            await _clear_summary(session, file_id)
            session.add(
                Summary(
                    file_id=file_id,
                    structured_markdown=notes.structured_markdown,
                    key_points_json=notes.key_points_json,
                    flashcards=[
                        Flashcard(question=c.question, answer=c.answer) for c in notes.flashcards
                    ],
                )
            )
            _finish(current, LectureStatus.completed)
            if current.user_id is not None:
                await finish_lecture(session, settings, current, success=True)
            if current.awaiting_capture:
                # The payment monitor will publish and notify only after capture.
                await session.commit()
                return
            session.add(
                LectureProcessingResult(
                    lecture_id=file_id, successful=True, finished_at=current.updated_at
                )
            )
            add_event(session, "lecture_completed", user_id=current.user_id, lecture_id=file_id)
            await session.commit()
        except Exception as exc:
            await session.rollback()
            failed = await _current_attempt(session, file_id, token)
            if failed is not None:
                _finish(failed, LectureStatus.failed)
                failed.error_message = _failure_message(exc)
                session.add(
                    LectureProcessingResult(
                        lecture_id=file_id,
                        successful=False,
                        error_message=failed.error_message,
                        finished_at=failed.updated_at,
                    )
                )
                add_event(
                    session,
                    "lecture_failed",
                    user_id=failed.user_id,
                    lecture_id=file_id,
                    error=exc,
                )
                if failed.user_id is not None:
                    await finish_lecture(session, settings, failed, success=False)
                await session.commit()
                await notify_lecture_owner(session, settings, failed)
            logger.error("Lecture %s failed (%s)", file_id, type(exc).__name__)
            raise
        await notify_lecture_owner(session, settings, current)
