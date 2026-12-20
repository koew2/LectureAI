"""Celery entrypoint and a PostgreSQL lock preventing duplicate processing."""

import asyncio
from uuid import UUID

from celery import Celery
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection, async_sessionmaker
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.db import create_database_engine
from app.models import AudioFile, LectureStatus
from app.services.ai import AIService
from app.services.exam_jobs import process_exam
from app.services.processing import process_lecture
from app.services.transcription import FasterWhisperTranscriber

# Kombu's Redis transport consumes the lowest-numbered nonempty list first.
# Keep the unsuffixed list for Pro and old deployments' in-flight messages.
PRO_PRIORITY = 0
STANDARD_PRIORITY = 6
PRIORITY_SEPARATOR = ":"

# Configuration is loaded lazily so importing routes does not connect to Redis or PostgreSQL.
celery_app = Celery("eduflow")
celery_app.conf.update(
    imports=("app.smart_oral_tasks",),
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    task_ignore_result=True,
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    broker_connection_retry_on_startup=True,
    broker_connection_timeout=5,
    broker_transport_options={
        "visibility_timeout": 43200,
        "socket_timeout": 5,
        "priority_steps": [PRO_PRIORITY, STANDARD_PRIORITY],
        "sep": PRIORITY_SEPARATOR,
    },
    task_publish_retry=False,
    # A wedged decoder cannot hold a lecture's advisory lock indefinitely.
    task_time_limit=12 * 60 * 60,
)


class LectureTaskFailed(RuntimeError):
    """Celery may log this exception without exposing audio paths or provider payloads."""


@celery_app.on_after_configure.connect  # type: ignore[untyped-decorator]
def configure_broker(sender: Celery, **kwargs: object) -> None:
    sender.conf.broker_url = get_settings().redis_url


def enqueue_lecture(file_id: UUID, *, priority: bool = False) -> None:
    """Publish only the identifier, never credentials or raw lecture text."""
    settings = get_settings()
    celery_app.conf.broker_url = settings.redis_url
    celery_app.send_task(
        "eduflow.process_lecture",
        args=[str(file_id)],
        task_id=str(file_id),
        priority=PRO_PRIORITY if priority or settings.billing_mode == "off" else STANDARD_PRIORITY,
    )


def lecture_lock_id(file_id: UUID) -> int:
    return int.from_bytes(file_id.bytes[:8], byteorder="big", signed=True)


async def _claim_lock(connection: AsyncConnection, file_id: UUID) -> bool:
    # A student can confirm or retry while the previous task is still sending mail.
    # Wait briefly only for a new pending attempt, never for a duplicate in progress.
    for delay in (0, 0.25, 0.5, 1, 2, 4, 8):
        if delay:
            await asyncio.sleep(delay)
        acquired = await connection.scalar(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": lecture_lock_id(file_id)}
        )
        if acquired:
            await connection.commit()
            return True
        status = await connection.scalar(select(AudioFile.status).where(AudioFile.id == file_id))
        await connection.commit()
        if status != LectureStatus.pending:
            return False
    # The pending row retains its recovery deadline if the lock is still occupied.
    return False


async def run_lecture(file_id: UUID) -> None:
    settings = get_settings()
    # Celery invokes asyncio.run for each task: no pooled connections cross event loops.
    engine = create_database_engine(settings, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    lock_id = lecture_lock_id(file_id)
    try:
        async with engine.connect() as connection:
            if not await _claim_lock(connection, file_id):
                return
            try:
                await process_lecture(
                    file_id,
                    factory,
                    FasterWhisperTranscriber(settings),
                    AIService(settings),
                    settings,
                )
            finally:
                await connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": lock_id})
                await connection.commit()
    finally:
        await engine.dispose()


@celery_app.task(name="eduflow.process_lecture")  # type: ignore[untyped-decorator]
def process_lecture_task(file_id: str) -> None:
    """Worker jobs can be re-delivered safely; completed lectures are skipped."""
    try:
        asyncio.run(run_lecture(UUID(file_id)))
    except Exception as exc:
        raise LectureTaskFailed(f"Lecture processing failed ({type(exc).__name__})") from None


def enqueue_exam(exam_id: UUID) -> None:
    celery_app.conf.broker_url = get_settings().redis_url
    celery_app.send_task(
        "eduflow.process_exam", args=[str(exam_id)], task_id=str(exam_id), priority=PRO_PRIORITY
    )


async def run_exam(exam_id: UUID) -> None:
    settings = get_settings()
    engine = create_database_engine(settings, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        # NullPool closes the connection and releases the session lock on every exit.
        async with engine.connect() as connection:
            acquired = await connection.scalar(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": lecture_lock_id(exam_id)}
            )
            await connection.commit()
            if acquired:
                await process_exam(exam_id, factory, settings)
    finally:
        await engine.dispose()


@celery_app.task(name="eduflow.process_exam")  # type: ignore[untyped-decorator]
def process_exam_task(exam_id: str) -> None:
    try:
        asyncio.run(run_exam(UUID(exam_id)))
    except Exception as exc:
        raise LectureTaskFailed(f"Exam processing failed ({type(exc).__name__})") from None
