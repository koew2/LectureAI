"""Lecture upload, status and a context-grounded AI tutor."""

from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from typing import Annotated
from uuid import UUID, uuid4

from anyio import CancelScope
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError

from app.api.deps import CurrentUser, SessionDep, SettingsDep, owned_lecture
from app.api.limits import limit_chat, limit_upload
from app.core.config import Settings
from app.models import AudioFile, LectureStatus
from app.recovery import is_stalled, publish, schedule_lecture
from app.schemas import (
    ChatRequest,
    ChatResponse,
    LectureListItem,
    LectureResponse,
    LectureRetryRequest,
    UploadResponse,
)
from app.services.ai import AIService, AIUnavailable
from app.services.event_log import add_event, record_event
from app.services.storage import (
    check_account_upload_quota,
    discard_upload,
    open_audio_upload,
    save_upload,
)
from app.services.transcription import SUPPORTED_LANGUAGES
from app.services.trials import TRIAL_LIFETIME, incoming_directory
from app.worker import enqueue_lecture

router = APIRouter(prefix="/lectures", tags=["Lectures"])

# Keep multipart documented while parsing explicitly after route dependencies.
UPLOAD_SCHEMA = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {
                        "file": {"type": "string", "format": "binary"},
                        "language": {"type": "string", "maxLength": 4},
                    },
                }
            }
        },
    }
}


def _validate_language(language: str) -> str:
    if language != "auto" and language not in SUPPORTED_LANGUAGES:
        raise HTTPException(status_code=422, detail="Unsupported transcription language")
    return language


@router.get("", response_model=list[LectureListItem])
async def list_lectures(
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
) -> list[LectureListItem]:
    """Return the signed-in user's lectures, newest first, without loading their results."""
    statement = (
        select(AudioFile)
        .where(AudioFile.user_id == user.id)
        .order_by(AudioFile.created_at.desc(), AudioFile.id.desc())
        .offset(offset)
        .limit(limit)
    )
    items = []
    for lecture in (await session.scalars(statement)).all():
        item = LectureListItem.model_validate(lecture)
        item.stalled = is_stalled(lecture, settings)
        items.append(item)
    return items


@router.post(
    "/upload",
    response_model=UploadResponse,
    status_code=202,
    dependencies=[Depends(limit_upload)],
    responses={
        409: {"description": "Account audio storage quota exceeded"},
        413: {"description": "Upload is too large"},
        422: {"description": "Missing audio file or invalid language"},
        507: {"description": "Insufficient audio storage"},
    },
    openapi_extra=UPLOAD_SCHEMA,
)
async def upload_lecture(
    request: Request, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> UploadResponse:
    """Accept mp3/wav/m4a for background validation, transcription and study generation."""
    return await store_lecture(request, session, settings, user_id=user.id)


async def store_lecture(
    request: Request,
    session: SessionDep,
    settings: Settings,
    *,
    user_id: UUID | None,
    trial_digest: str | None = None,
) -> UploadResponse:
    file_id = uuid4()
    path: Path | None = None
    commit_started = False
    try:
        async with open_audio_upload(request, settings) as (file, size, language):
            selected = _validate_language(language or settings.whisper_language or "auto")
            if session.get_bind().dialect.name == "postgresql":
                # All API instances sharing the PostgreSQL DB share the audio volume.
                # A transaction lock protects the reserve across accounts until commit.
                await session.execute(text("SELECT pg_advisory_xact_lock(1063985410, 1)"))
            if user_id is None:
                active = await session.scalar(
                    select(func.count(AudioFile.id)).where(AudioFile.user_id.is_(None))
                )
                if (active or 0) >= settings.trial_max_active:
                    raise HTTPException(status_code=503, detail="Guest storage is full")
                storage = settings.model_copy(update={"upload_dir": incoming_directory(settings)})
            else:
                paths = await session.scalars(
                    select(AudioFile.file_path).where(AudioFile.user_id == user_id)
                )
                await check_account_upload_quota(paths.all(), size, settings.upload_quota_bytes)
                storage = settings
            path = await save_upload(file, file_id, storage)
            filename = PureWindowsPath(file.filename or "").name.replace("\x00", "")[:255]
        lecture = AudioFile(
            id=file_id,
            user_id=user_id,
            trial_digest=trial_digest,
            trial_expires_at=datetime.now(UTC) + TRIAL_LIFETIME if user_id is None else None,
            file_path=str(path),
            filename=filename,
            language=selected,
        )
        schedule_lecture(lecture, settings)
        session.add(lecture)
        await session.flush()
        add_event(session, "lecture_uploaded", user_id=user_id, lecture_id=file_id)
        await session.flush()
        commit_started = True
        await session.commit()
    except BaseException as exc:
        with CancelScope(shield=True):
            if path is not None and not commit_started:
                await discard_upload(path, file_id)
            # A failed commit reply can mean PostgreSQL already committed the row.
            with suppress(SQLAlchemyError):
                await session.rollback()
        if isinstance(exc, HTTPException):
            await record_event(
                session,
                "upload_failed" if exc.status_code >= 500 else "upload_rejected",
                user_id=user_id,
                level="error",
                status_code=exc.status_code,
            )
            raise
        if not isinstance(exc, (SQLAlchemyError, OSError)):
            raise
        await record_event(session, "upload_failed", user_id=user_id, error=exc, status_code=503)
        raise HTTPException(status_code=503, detail="Unable to store lecture") from None
    status = await publish(file_id, session, settings, enqueue_lecture)
    return UploadResponse(id=file_id, status=status)


@router.post(
    "/{file_id}/retry",
    response_model=UploadResponse,
    status_code=202,
    dependencies=[Depends(limit_upload)],
)
async def retry_lecture(
    file_id: UUID,
    body: LectureRetryRequest,
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
) -> UploadResponse:
    """Retry a failed stage, confirm a low-confidence transcript or change its language."""
    lecture = await session.scalar(
        select(AudioFile)
        .where(AudioFile.id == file_id, AudioFile.user_id == user.id)
        .with_for_update()
    )
    if lecture is None:
        raise HTTPException(status_code=404, detail="Lecture not found")
    return await schedule_retry(lecture, body, session, settings)


async def schedule_retry(
    lecture: AudioFile, body: LectureRetryRequest, session: SessionDep, settings: Settings
) -> UploadResponse:
    file_id = lecture.id
    if lecture.status in (LectureStatus.pending, LectureStatus.processing):
        raise HTTPException(status_code=409, detail="Lecture is already queued")
    if body.language is not None:
        # Keep the previous transcript and language intact if the replacement fails.
        lecture.requested_language = _validate_language(body.language)
    elif body.confirm_language:
        if lecture.status != LectureStatus.needs_review:
            raise HTTPException(status_code=409, detail="No language review is pending")
    elif lecture.status != LectureStatus.failed:
        raise HTTPException(status_code=409, detail="Choose a language or confirm the transcript")
    schedule_lecture(lecture, settings)
    add_event(session, "lecture_retried", user_id=lecture.user_id, lecture_id=file_id)
    await session.commit()
    status = await publish(file_id, session, settings, enqueue_lecture)
    return UploadResponse(id=file_id, status=status)


@router.get("/{file_id}", response_model=LectureResponse)
async def get_lecture(
    file_id: UUID, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> LectureResponse:
    """Return a lecture's status and results; other users' IDs return 404."""
    lecture = await owned_lecture(file_id, user.id, session)
    result = LectureResponse.model_validate(lecture)
    result.stalled = is_stalled(lecture, settings)
    return result


@router.post("/{file_id}/chat", response_model=ChatResponse, dependencies=[Depends(limit_chat)])
async def chat(
    file_id: UUID,
    body: ChatRequest,
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
) -> ChatResponse:
    """Ask one independent question using the completed lecture as context."""
    lecture = await owned_lecture(file_id, user.id, session)
    if lecture.status != LectureStatus.completed or lecture.transcription is None:
        raise HTTPException(status_code=409, detail="Lecture processing is not completed")
    clean_text = lecture.transcription.clean_text
    user_id = user.id
    await session.rollback()
    try:
        answer = await AIService(settings).answer_question(clean_text, body.question)
    except AIUnavailable as exc:
        await record_event(
            session, "chat_failed", user_id=user_id, lecture_id=file_id, error=exc, status_code=503
        )
        raise HTTPException(status_code=503, detail="AI provider is unavailable") from None
    return ChatResponse(answer=answer)
