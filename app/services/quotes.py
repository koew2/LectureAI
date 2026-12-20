"""Meter a temporary upload without holding global storage locks during decoding."""

import hashlib
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from uuid import UUID, uuid4

from anyio import CancelScope, CapacityLimiter, to_thread
from fastapi import HTTPException
from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from app.checkout_models import Quote
from app.core.config import Settings
from app.material_models import MaterialPhoto
from app.models import AudioFile
from app.schemas import UploadResponse
from app.services.checkout import DRAFT_LIFETIME, Offer, lock_file, offer
from app.services.event_log import add_event
from app.services.storage import check_account_upload_quota, discard_upload, save_upload
from app.services.transcription import FasterWhisperTranscriber, InvalidAudio

_DECODERS = CapacityLimiter(2)


def _measure(settings: Settings, path: Path) -> tuple[float, str]:
    with path.open("rb") as fh:
        digest = hashlib.file_digest(fh, "sha256").hexdigest()
    return FasterWhisperTranscriber(settings).measure_seconds(path), digest


async def storage_lock(session: AsyncSession) -> None:
    """Protect account quotas and the volume reserve across all API instances until commit."""
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(1063985410, 1)"))


async def account_paths(session: AsyncSession, user_id: UUID) -> list[str]:
    # During confirmation the same path can belong to both a quote and a lecture.
    files = select(AudioFile.file_path).where(AudioFile.user_id == user_id)
    drafts = select(Quote.file_path).where(Quote.user_id == user_id)
    return list(await session.scalars(files.union(drafts)))


async def check_storage(
    session: AsyncSession, settings: Settings, user_id: UUID, incoming: int
) -> None:
    # Timed photos live in PostgreSQL so rollback and quote expiry are atomic.
    photos = await session.scalar(
        select(func.sum(func.length(MaterialPhoto.image))).where(
            or_(
                MaterialPhoto.file_id.in_(select(AudioFile.id).where(AudioFile.user_id == user_id)),
                MaterialPhoto.quote_id.in_(select(Quote.id).where(Quote.user_id == user_id)),
            )
        )
    )
    await check_account_upload_quota(
        await account_paths(session, user_id), incoming + (photos or 0), settings.upload_quota_bytes
    )


async def store_quote(
    session: AsyncSession,
    settings: Settings,
    user_id: UUID,
    file: UploadFile,
    size: int,
    language: str,
    subject_id: UUID | None,
    *,
    register: Callable[[UUID], Awaitable[None]] | None = None,
) -> Offer | UploadResponse:
    """Measure once, attaching a transport receipt in the same commit when supplied."""
    file_id = uuid4()
    path = None
    committed = False
    try:
        await storage_lock(session)
        path = await save_upload(file, file_id, settings)
        await session.commit()
        duration, digest = await to_thread.run_sync(_measure, settings, path, limiter=_DECODERS)
        await storage_lock(session)
        existing_id = None
        if settings.billing_mode != "off":
            existing_id = await session.scalar(
                select(Quote.id).where(Quote.user_id == user_id, Quote.digest == digest)
            )
        if existing_id:
            lecture, existing = await lock_file(session, user_id, existing_id)
            if register:
                await register(existing.id)
            # Reupload after a lost response must not start a second paid job.
            if existing.state in {"ready", "paying"}:
                if existing.state == "ready":
                    # Preserve the subject and language chosen on the website
                    # when the same file is forwarded through the bot.
                    if not register:
                        existing.language = language
                        existing.subject_id = subject_id
                    existing.expires_at = datetime.now(UTC) + DRAFT_LIFETIME
                    if lecture and not register:
                        lecture.subject_id = subject_id
                        lecture.requested_language = (
                            language if language != lecture.language else None
                        )
                await session.commit()
                return offer(existing, settings)
            if lecture is None:
                raise HTTPException(409, "Проверь состояние записи в кабинете")
            if register:
                await session.commit()
            return UploadResponse(id=existing.id, status=lecture.status)
        await check_storage(session, settings, user_id, size)
        if register:
            await register(file_id)
        filename = PureWindowsPath(file.filename or "").name.replace("\x00", "")[:255]
        if settings.billing_mode == "off":
            # The bot validates the contents before it accepts an upload, even
            # on unmetered installations. Don't create a sandbox quote there.
            from app.recovery import publish, schedule_lecture
            from app.worker import enqueue_lecture

            lecture = AudioFile(
                id=file_id,
                user_id=user_id,
                subject_id=subject_id,
                filename=filename,
                file_path=str(path),
                language=language,
                duration=duration,
            )
            schedule_lecture(lecture, settings)
            session.add(lecture)
            await session.flush()
            add_event(session, "lecture_uploaded", user_id=user_id, lecture_id=file_id)
            await session.flush()
            committed = True
            await session.commit()
            status = await publish(file_id, session, settings, enqueue_lecture)
            return UploadResponse(id=file_id, status=status)
        quote = Quote(
            id=file_id,
            user_id=user_id,
            subject_id=subject_id,
            digest=digest,
            filename=filename,
            file_path=str(path),
            language=language,
            duration=duration,
            expires_at=datetime.now(UTC) + DRAFT_LIFETIME,
        )
        session.add(quote)
        await session.flush()
        # If the commit reply is lost, the row can already be durable.
        committed = True
        await session.commit()
        return offer(quote, settings)
    except InvalidAudio:
        raise HTTPException(
            422, "Не удалось прочитать аудио. Проверь формат и длительность."
        ) from None
    finally:
        if path and not committed:
            with CancelScope(shield=True):
                await discard_upload(path, file_id)
