"""Use unfinished lecture rows as a durable dispatch queue, including after a Redis restore."""

import asyncio
import json
import logging
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta
from typing import Protocol, cast
from uuid import UUID

from fastapi.concurrency import run_in_threadpool
from redis.asyncio import Redis
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.db import create_database_engine
from app.exam_models import Exam
from app.models import AudioFile, LectureProcessingResult, LectureStatus
from app.services.checkout import finish_lecture, reconcile_payments
from app.services.event_log import add_event
from app.services.mail import notify_lecture_owner
from app.services.smart_oral_jobs import expire_oral_jobs
from app.services.trials import expire_trials
from app.worker import (
    PRIORITY_SEPARATOR,
    STANDARD_PRIORITY,
    celery_app,
    enqueue_exam,
    enqueue_lecture,
    lecture_lock_id,
)

logger = logging.getLogger(__name__)
QUEUE_DELAY = "Task queue delivery is delayed. Automatic recovery is scheduled."
QUEUE_ERROR = "Task queue did not start processing. Retry the saved lecture."
IN_PROGRESS = (LectureStatus.pending, LectureStatus.processing)


def schedule_lecture(lecture: AudioFile, settings: Settings) -> None:
    """Commit this schedule together with the user's upload or explicit retry."""
    lecture.status = LectureStatus.pending
    lecture.error_message = None
    lecture.processing_token = None
    lecture.recovery_attempts = 0
    lecture.updated_at = datetime.now(UTC)
    lecture.next_dispatch_at = lecture.updated_at + timedelta(
        seconds=settings.lecture_stall_seconds
    )


def is_stalled(lecture: AudioFile, settings: Settings) -> bool:
    if lecture.awaiting_capture or lecture.status not in IN_PROGRESS:
        return False
    updated = lecture.updated_at.replace(tzinfo=lecture.updated_at.tzinfo or UTC)
    return (
        lecture.error_message == QUEUE_DELAY
        or (datetime.now(UTC) - updated).total_seconds() >= settings.lecture_stall_seconds
    )


class _Enqueue(Protocol):
    def __call__(self, file_id: UUID, *, priority: bool = False) -> None: ...


async def publish(
    file_id: UUID,
    session: AsyncSession,
    settings: Settings,
    enqueue: _Enqueue,
) -> LectureStatus:
    """A missing broker acknowledgement is ambiguous. Keep the durable task pending."""
    # Read the persisted priority for both the first dispatch and every recovery.
    lecture = await session.get(AudioFile, file_id) if settings.billing_mode != "off" else None
    try:
        if lecture is not None and lecture.billing_priority:
            await run_in_threadpool(enqueue, file_id, priority=True)
        else:
            await run_in_threadpool(enqueue, file_id)
    except Exception as exc:
        delayed = await session.scalar(
            update(AudioFile)
            .where(AudioFile.id == file_id, AudioFile.status == LectureStatus.pending)
            .values(error_message=QUEUE_DELAY)
            .returning(AudioFile)
            .execution_options(populate_existing=True)
        )
        if delayed is None:
            current = await session.scalar(select(AudioFile.status).where(AudioFile.id == file_id))
            return current or LectureStatus.pending
        if not delayed.recovery_attempts:
            delayed.next_dispatch_at = datetime.now(UTC) + timedelta(
                seconds=min(settings.lecture_watch_interval_seconds, settings.lecture_stall_seconds)
            )
        add_event(session, "queue_failed", user_id=delayed.user_id, lecture_id=file_id, error=exc)
        await session.commit()
        logger.warning("Lecture %s queued for automatic recovery (%s)", file_id, type(exc).__name__)
    return LectureStatus.pending


async def recover_due(
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    force: bool = False,
    queued: frozenset[str] = frozenset(),
    worker_available: bool = False,
    checked_at: datetime | None = None,
) -> int:
    """Reserve work in PostgreSQL before publishing. Competing API instances skip locked rows."""
    now = datetime.now(UTC)
    interval = timedelta(seconds=settings.lecture_stall_seconds)
    statement = select(AudioFile).where(
        AudioFile.status.in_(IN_PROGRESS), AudioFile.awaiting_capture.is_(False)
    )
    if not force:
        statement = statement.where(
            or_(
                AudioFile.next_dispatch_at <= (checked_at or now),
                AudioFile.next_dispatch_at.is_(None),
            )
        ).limit(50)
    statement = statement.order_by(AudioFile.next_dispatch_at).with_for_update(skip_locked=True)
    # Keep these rows in the identity map across commit so publish can read their
    # priority without a separate query and an open transaction for every message.
    ready: list[AudioFile] = []
    failed: list[AudioFile] = []
    async with factory() as session:
        for lecture in (await session.scalars(statement)).all():
            if session.get_bind().dialect.name == "postgresql":
                available = await session.scalar(
                    text("SELECT pg_try_advisory_xact_lock(:key)"),
                    {"key": lecture_lock_id(lecture.id)},
                )
                if not available:
                    # A live worker owns the lock during Whisper and AI. Long jobs are legitimate.
                    if lecture.status == LectureStatus.processing:
                        lecture.updated_at = now
                    lecture.next_dispatch_at = now + interval
                    continue
            waiting = lecture.status == LectureStatus.pending and str(lecture.id) in queued
            if waiting and (worker_available or force):
                # This is real backlog, not a lost publication. Never expire a waiting
                # student's upload just because another lecture takes a long time.
                lecture.next_dispatch_at = now + interval
                continue
            lecture.processing_token = None
            if not force and lecture.recovery_attempts >= settings.lecture_recovery_limit:
                lecture.status = LectureStatus.failed
                lecture.error_message = QUEUE_ERROR
                lecture.updated_at = now
                lecture.next_dispatch_at = None
                session.add(
                    LectureProcessingResult(
                        lecture_id=lecture.id,
                        successful=False,
                        error_message=QUEUE_ERROR,
                        finished_at=now,
                    )
                )
                add_event(
                    session,
                    "queue_timeout",
                    user_id=lecture.user_id,
                    lecture_id=lecture.id,
                    level="error",
                )
                failed.append(lecture)
                continue
            lecture.status = LectureStatus.pending
            lecture.error_message = QUEUE_DELAY
            lecture.recovery_attempts = 0 if force else lecture.recovery_attempts + 1
            delay = 2 ** min(lecture.recovery_attempts, 2)
            lecture.next_dispatch_at = now + interval * delay
            if waiting:
                # Redis holds the original task. Only the worker needs to come back.
                continue
            add_event(session, "lecture_requeued", user_id=lecture.user_id, lecture_id=lecture.id)
            ready.append(lecture)
        # Two monitors may have locked different lectures by the same set of users.
        # Lock their accounts in a stable order and release only terminal failures.
        for lecture in sorted(failed, key=lambda row: str(row.user_id)):
            if lecture.user_id is not None:
                await finish_lecture(session, settings, lecture, success=False)
        failed_ids = [lecture.id for lecture in failed]
        await session.commit()

        for lecture in ready:
            await publish(lecture.id, session, settings, enqueue_lecture)
        for file_id in failed_ids:
            current = await session.get(AudioFile, file_id, populate_existing=True)
            if current is not None and current.status == LectureStatus.failed:
                await notify_lecture_owner(session, settings, current)
    return len(ready)


async def publish_exam(exam_id: UUID, session: AsyncSession, settings: Settings) -> None:
    try:
        await run_in_threadpool(enqueue_exam, exam_id)
    except Exception as exc:
        # A publish timeout can still mean Redis accepted the task.
        delay = min(settings.lecture_watch_interval_seconds, settings.lecture_stall_seconds)
        pending = await session.scalar(
            update(Exam)
            .where(Exam.id == exam_id, Exam.status == "pending")
            .values(
                error_message="Очередь временно недоступна. Повторим отправку автоматически.",
                next_dispatch_at=datetime.now(UTC) + timedelta(seconds=delay),
            )
            .returning(Exam)
            .execution_options(populate_existing=True)
        )
        if pending is not None:
            add_event(session, "exam_queue_failed", user_id=pending.user_id, error=exc)
            await session.commit()


async def recover_exams(
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    checked_at: datetime,
    queued: frozenset[str],
    worker_available: bool,
) -> None:
    due = (
        select(Exam)
        .where(Exam.next_dispatch_at <= checked_at, Exam.status.in_(IN_PROGRESS))
        .order_by(Exam.next_dispatch_at)
        .limit(50)
        .with_for_update(skip_locked=True)
    )
    ready = []
    async with factory() as session:
        for exam in (await session.scalars(due)).all():
            exam.next_dispatch_at = datetime.now(UTC) + timedelta(
                seconds=settings.lecture_stall_seconds
            )
            if session.get_bind().dialect.name == "postgresql" and not await session.scalar(
                text("SELECT pg_try_advisory_xact_lock(:key)"),
                {"key": lecture_lock_id(exam.id)},
            ):
                continue
            waiting = exam.status == "pending" and str(exam.id) in queued
            if waiting and worker_available:
                continue
            if exam.recovery_attempts >= settings.lecture_recovery_limit:
                exam.status = "failed"
                exam.error_message = "Обработка не началась. Повтори подготовку."
                exam.next_dispatch_at = None
                continue
            exam.recovery_attempts += 1
            exam.status = "pending"
            if not waiting:
                ready.append(exam.id)
        await session.commit()
        for exam_id in ready:
            await publish_exam(exam_id, session, settings)


def _worker_responds() -> bool:
    return bool(celery_app.control.inspect(timeout=1.0).ping())


async def _queued_ids(settings: Settings) -> frozenset[str]:
    """Include both Redis priority lists when distinguishing backlog from lost jobs."""
    default = str(celery_app.conf.task_default_queue)
    tasks: set[str] = set()
    async with Redis.from_url(
        settings.redis_url, socket_connect_timeout=2, socket_timeout=2
    ) as redis:
        for queue in (default, f"{default}{PRIORITY_SEPARATOR}{STANDARD_PRIORITY}"):
            count = await cast(Awaitable[int], redis.llen(queue))
            for start in range(0, count, 200):
                batch = await cast(Awaitable[list[bytes]], redis.lrange(queue, start, start + 199))
                for entry in batch:
                    try:
                        headers = json.loads(entry)["headers"]
                        if headers["task"] in {"eduflow.process_lecture", "eduflow.process_exam"}:
                            tasks.add(str(headers["id"]))
                    except (ValueError, KeyError, TypeError):
                        continue
    return frozenset(tasks)


async def watch_lectures(factory: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    """Recover without a separate scheduler, keeping liveness distinct from API readiness."""
    async with asyncio.TaskGroup() as monitors:
        monitors.create_task(_watch_queue(factory, settings))
        if settings.billing_mode != "off":
            monitors.create_task(_watch_payments(factory, settings))


async def _watch_payments(factory: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    # A slow provider must never delay stalled worker detection or guest expiry.
    while True:
        try:
            await reconcile_payments(factory, settings)
        except Exception as exc:
            logger.warning("Payment reconciliation failed (%s)", type(exc).__name__)
        await asyncio.sleep(settings.lecture_watch_interval_seconds)


async def _watch_queue(factory: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    last_reply: datetime | None = None
    while True:
        try:
            await expire_trials(factory, settings)
        except Exception as exc:
            logger.warning("Guest expiry failed (%s)", type(exc).__name__)
        try:
            await expire_oral_jobs(factory)
        except Exception as exc:
            logger.warning("Oral answer expiry failed (%s)", type(exc).__name__)
        try:
            checked_at = datetime.now(UTC)
            async with factory() as session:
                oldest, deadline = (
                    await session.execute(
                        select(
                            func.min(AudioFile.updated_at), func.min(AudioFile.next_dispatch_at)
                        ).where(AudioFile.status == LectureStatus.pending)
                    )
                ).one()
                exam_due = await session.scalar(
                    select(Exam.id).where(Exam.next_dispatch_at <= checked_at).limit(1)
                )
            queued: frozenset[str] = frozenset()
            available = False
            if oldest is not None or exam_due:
                try:
                    if exam_due or deadline is None or deadline.replace(tzinfo=UTC) <= checked_at:
                        queued = await _queued_ids(settings)
                    available = await asyncio.to_thread(_worker_responds)
                except Exception as exc:
                    # Redis and Celery wrap transport failures in different exception types.
                    logger.warning("Could not check the lecture queue (%s)", type(exc).__name__)
                if available:
                    last_reply = datetime.now(UTC)
                else:
                    logger.warning(
                        "Worker unavailable. Last reply %s, oldest queued %s", last_reply, oldest
                    )
            await recover_due(
                factory, settings, queued=queued, worker_available=available, checked_at=checked_at
            )
            if exam_due:
                await recover_exams(
                    factory,
                    settings,
                    checked_at=checked_at,
                    queued=queued,
                    worker_available=available,
                )
        except Exception as exc:
            logger.warning("Lecture queue monitor failed (%s)", type(exc).__name__)
        await asyncio.sleep(settings.lecture_watch_interval_seconds)


async def _restore() -> int:
    settings = get_settings()
    engine = create_database_engine(settings)
    try:
        return await recover_due(
            async_sessionmaker(engine, expire_on_commit=False),
            settings,
            force=True,
            queued=await _queued_ids(settings),
        )
    finally:
        await engine.dispose()


def main() -> None:
    print(f"Scheduled {asyncio.run(_restore())} unfinished lecture task(s).")


if __name__ == "__main__":
    main()
