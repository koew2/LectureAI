"""Dispatch only an exam ID and a one-use job ID, never a recording or transcript."""

import asyncio
from uuid import UUID

from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.db import create_database_engine
from app.services.smart_oral_jobs import process_oral
from app.worker import PRO_PRIORITY, STANDARD_PRIORITY, LectureTaskFailed, celery_app


def enqueue_oral(exam_id: UUID, job_id: UUID, priority: bool) -> None:
    celery_app.conf.broker_url = get_settings().redis_url
    celery_app.send_task(
        "eduflow.smart_oral",
        args=[str(exam_id), str(job_id)],
        task_id=str(job_id),
        priority=PRO_PRIORITY if priority else STANDARD_PRIORITY,
    )


async def _run(exam_id: UUID, job_id: UUID) -> None:
    settings = get_settings()
    engine = create_database_engine(settings, poolclass=NullPool)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        await process_oral(exam_id, job_id, factory, settings)
    finally:
        await engine.dispose()


@celery_app.task(name="eduflow.smart_oral", time_limit=900)  # type: ignore[untyped-decorator]
def process_oral_task(exam_id: str, job_id: str) -> None:
    try:
        asyncio.run(_run(UUID(exam_id), UUID(job_id)))
    except Exception as exc:
        raise LectureTaskFailed(f"Oral exam worker failed ({type(exc).__name__})") from None
