"""Short-lived speech jobs. A stale delivery can neither replace an answer nor count a grade."""

import asyncio
import re
import subprocess
import tempfile
import wave
from array import array
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.services.ai import AIUnavailable
from app.services.event_log import add_event
from app.services.exam_jobs import SourcesChanged, selected_summaries
from app.services.smart_oral import (
    Examiner,
    Grade,
    InsufficientEvidence,
    StoredGrade,
    allowance,
    evidence,
    lock_student,
)
from app.services.transcription import SAMPLE_RATE, FasterWhisperTranscriber, InvalidAudio
from app.smart_oral_models import SmartOralExam

Factory = async_sessionmaker[AsyncSession]
MAX_SECONDS = 180
MAX_BYTES = 12 * 1024 * 1024
EXHAUSTED = "Попытки на этом тарифе закончились."
OUTDATED = "Материалы лекции изменились. Возьми новый билет."
RELEASE = {"audio": None, "job_id": None, "processing": False, "expires_at": None}


class Exhausted(Exception):
    """The student no longer has a free grading slot."""


def transcribe_answer(data: bytes, settings: Settings) -> str:
    """WebM from MediaRecorder may have no duration tag. Bound actual decoded samples."""
    with tempfile.TemporaryDirectory(prefix="oral-") as directory:
        source = Path(directory) / "input"
        source.write_bytes(data)
        limit = min(MAX_SECONDS, settings.max_audio_seconds) * SAMPLE_RATE
        try:
            pcm = subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-xerror",
                    "-threads",
                    "1",
                    "-filter_threads",
                    "1",
                    "-protocol_whitelist",
                    "file",
                    "-format_whitelist",
                    "matroska,webm,mov,wav,ogg,mp3",
                    "-i",
                    str(source),
                    "-map",
                    "0:a:0",
                    "-vn",
                    "-sn",
                    "-dn",
                    "-af",
                    f"aresample={SAMPLE_RATE},atrim=end_sample={limit + 1}",
                    "-ac",
                    "1",
                    "-f",
                    "s16le",
                    "pipe:1",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=45,
                check=True,
            ).stdout
        except subprocess.SubprocessError:
            raise InvalidAudio("Cannot decode voice answer") from None
        if not SAMPLE_RATE <= len(pcm) <= limit * 2:
            raise InvalidAudio("Answer outside duration limits")
        # Reject near-digital silence before loading Whisper. Its VAD then filters non-speech.
        if not any(abs(sample) > 40 for sample in array("h", pcm)):
            raise InvalidAudio("Empty voice answer")
        path = Path(directory) / "answer.wav"
        with wave.open(str(path), "wb") as target:
            target.setparams((1, 2, SAMPLE_RATE, 0, "NONE", ""))
            target.writeframes(pcm)
        text = FasterWhisperTranscriber(settings).transcribe(path).raw_text.strip()
        if not re.search(r"\w", text) or len(text) > 10000 or "\x00" in text:
            raise InvalidAudio("No usable speech")
        return text


async def expire_oral_jobs(factory: Factory) -> None:
    """Release audio and allow retry even after a broker restore or worker crash."""
    async with factory.begin() as session:
        await session.execute(
            update(SmartOralExam)
            .where(SmartOralExam.expires_at <= datetime.now(UTC))
            .values(**RELEASE, error_message="Время ожидания истекло. Повтори отправку.")
        )


def _message(exc: Exception) -> str:
    if isinstance(exc, Exhausted):
        return EXHAUSTED
    if isinstance(exc, SourcesChanged):
        return OUTDATED
    if isinstance(exc, InvalidAudio):
        return "Не удалось разобрать речь. Проверь длительность и запиши ответ ещё раз."
    if isinstance(exc, InsufficientEvidence):
        return "В лекции недостаточно данных для оценки. Попытка не списана. Выбери другой билет."
    if isinstance(exc, AIUnavailable):
        return "ИИ не смог проверить ответ. Расшифровка сохранена, повтори проверку."
    return "Не удалось обработать ответ. Попробуй ещё раз."


async def process_oral(exam_id: UUID, job_id: UUID, factory: Factory, settings: Settings) -> None:
    match = (SmartOralExam.id == exam_id, SmartOralExam.job_id == job_id)
    async with factory() as session:
        claimed = (
            await session.execute(
                update(SmartOralExam)
                .where(*match, SmartOralExam.processing.is_(False))
                .values(processing=True)
                .returning(SmartOralExam, SmartOralExam.audio)
            )
        ).first()
        if not claimed:
            return
        exam, audio = claimed
        owner = exam.user_id
        await session.commit()
        try:
            if audio is not None:
                answer = await asyncio.to_thread(transcribe_answer, audio, settings)
                field = "second_answer" if exam.followup else "answer"
                # Checkpoint before calling the language model. On AI failure the
                # same answer can be rechecked without a new upload or recognition.
                checkpoint = await session.scalar(
                    update(SmartOralExam)
                    .where(*match)
                    .values({field: answer, "audio": None})
                    .returning(SmartOralExam.id)
                )
                if checkpoint is None:
                    return
            material = await evidence(session, exam, settings.ai_chunk_chars)
            await session.commit()
            result = await Examiner(settings).evaluate(exam, material)
            # Same lock order as billing. No locks during Whisper or the LLM request.
            versions = await selected_summaries(
                session, owner, exam.subject_id, [exam.lecture_id], lock=True
            )
            if versions != [str(exam.summary_id)]:
                raise SourcesChanged
            await lock_student(session, owner)
            now = datetime.now(UTC)
            quota = await allowance(session, settings, owner, now)
            if not quota.allowed:
                raise Exhausted
            publish = update(SmartOralExam).where(*match).values(**RELEASE)
            if isinstance(result, Grade):
                publish = publish.values(
                    feedback=StoredGrade.resolve(result, material).model_dump(exclude_unset=True),
                    completed_at=now,
                    plan=quota.plan,
                )
            else:
                publish = publish.values(followup=result.question)
            await session.execute(publish)
            await session.commit()
        except Exception as exc:
            await session.rollback()
            affected = await session.scalar(
                update(SmartOralExam)
                .where(*match)
                .values(**RELEASE, error_message=_message(exc))
                .returning(SmartOralExam.id)
            )
            if affected is not None:
                if not isinstance(exc, (InvalidAudio, SourcesChanged, Exhausted)):
                    add_event(session, "oral_exam_failed", user_id=owner, error=exc)
                await session.commit()
