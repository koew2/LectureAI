"""Lecture upload, status and a context-grounded AI tutor."""

import re
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal
from uuid import UUID, uuid4

from anyio import CancelScope
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError

from app.api.deps import CurrentUser, SessionDep, SettingsDep, owned_lecture
from app.api.limits import limit_chat, limit_upload
from app.api.subjects import owned_subject
from app.checkout_models import Quote
from app.core.config import Settings
from app.models import AudioFile, LectureStatus
from app.recovery import is_stalled, publish, schedule_lecture
from app.schemas import (
    ChatRequest,
    ChatResponse,
    LectureListItem,
    LectureResponse,
    LectureRetryRequest,
    LectureSubjectRequest,
    UploadResponse,
)
from app.services.ai import AIService, AIUnavailable
from app.services.billing import reserve_question, settle_question
from app.services.checkout import Offer, prepare_retry
from app.services.event_log import add_event, record_event
from app.services.quotes import store_quote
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


def _upload_schema(*, include_subject: bool) -> dict[str, object]:
    # Keep multipart documented while parsing explicitly after route dependencies.
    properties: dict[str, object] = {
        "file": {"type": "string", "format": "binary"},
        "language": {"type": "string", "maxLength": 4},
    }
    if include_subject:
        properties["subject_id"] = {"type": "string", "format": "uuid"}
    schema = {"type": "object", "required": ["file"], "properties": properties}
    return {
        "requestBody": {
            "required": True,
            "content": {"multipart/form-data": {"schema": schema}},
        }
    }


UPLOAD_SCHEMA = _upload_schema(include_subject=False)


def _validate_language(language: str) -> str:
    if language != "auto" and language not in SUPPORTED_LANGUAGES:
        raise HTTPException(status_code=422, detail="Unsupported transcription language")
    return language


def _list_item(lecture: AudioFile, settings: Settings) -> LectureListItem:
    item = LectureListItem.model_validate(lecture)
    item.stalled = is_stalled(lecture, settings)
    return item


@router.get("", response_model=list[LectureListItem])
async def list_lectures(
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    subject_id: UUID | Literal["none"] | None = None,
    completed_only: bool = False,
    q: Annotated[str, Query(max_length=255, pattern=r"^[^\x00]*$")] = "",
) -> list[LectureListItem]:
    """Return the user's lectures, newest first. Use subject_id=none for unassigned ones."""
    statement = select(AudioFile).where(AudioFile.user_id == user.id)
    if subject_id == "none":
        statement = statement.where(AudioFile.subject_id.is_(None))
    elif subject_id is not None:
        await owned_subject(subject_id, user.id, session)
        statement = statement.where(AudioFile.subject_id == subject_id)
    if completed_only:
        statement = statement.where(AudioFile.status == LectureStatus.completed)
    if term := q.strip():
        # Literal, case-insensitive search including Cyrillic on PostgreSQL and SQLite.
        statement = statement.where(AudioFile.filename.regexp_match("(?i)" + re.escape(term)))
    statement = statement.order_by(AudioFile.created_at.desc(), AudioFile.id.desc())
    lectures = await session.scalars(statement.offset(offset).limit(limit))
    return [_list_item(lecture, settings) for lecture in lectures]


@router.post(
    "/upload",
    response_model=UploadResponse | Offer,
    status_code=202,
    dependencies=[Depends(limit_upload)],
    responses={
        409: {"description": "Account audio storage quota exceeded"},
        413: {"description": "Upload is too large"},
        404: {"description": "Subject not found"},
        422: {"description": "Missing audio file, invalid language or invalid subject ID"},
        507: {"description": "Insufficient audio storage"},
    },
    openapi_extra=_upload_schema(include_subject=True),
)
async def upload_lecture(
    request: Request, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> UploadResponse | Offer:
    """Accept mp3/wav/m4a/ogg for background validation, transcription and study generation."""
    if settings.billing_mode != "off":
        async with open_audio_upload(request, settings) as (file, size, language, subject_id):
            selected = _validate_language(language or settings.whisper_language or "auto")
            if subject_id is not None:
                await owned_subject(subject_id, user.id, session)
            return await store_quote(session, settings, user.id, file, size, selected, subject_id)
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
        async with open_audio_upload(request, settings) as (file, size, language, subject_id):
            selected = _validate_language(language or settings.whisper_language or "auto")
            if subject_id is not None:
                if user_id is None:
                    raise HTTPException(status_code=422, detail="A trial cannot have a subject")
                await owned_subject(subject_id, user_id, session)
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
            subject_id=subject_id,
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


async def _locked_lecture(file_id: UUID, user_id: UUID, session: SessionDep) -> AudioFile:
    lecture = await session.scalar(
        select(AudioFile)
        .where(AudioFile.id == file_id, AudioFile.user_id == user_id)
        .with_for_update()
    )
    if lecture is None:
        raise HTTPException(status_code=404, detail="Lecture not found")
    return lecture


@router.patch("/{file_id}/subject")
async def move_lecture(
    file_id: UUID,
    body: LectureSubjectRequest,
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
) -> LectureListItem:
    """Assign a subject or pass null to move the lecture out of its folder."""
    lecture = await _locked_lecture(file_id, user.id, session)
    if body.subject_id is not None:
        await owned_subject(body.subject_id, user.id, session)
    lecture.subject_id = body.subject_id
    await session.commit()
    return _list_item(lecture, settings)


@router.post(
    "/{file_id}/retry",
    response_model=UploadResponse | Offer,
    status_code=202,
    dependencies=[Depends(limit_upload)],
)
async def retry_lecture(
    file_id: UUID,
    body: LectureRetryRequest,
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
) -> UploadResponse | Offer:
    """Retry a failed stage, confirm a low-confidence transcript or change its language."""
    lecture = await _locked_lecture(file_id, user.id, session)
    return await schedule_retry(lecture, body, session, settings)


async def schedule_retry(
    lecture: AudioFile, body: LectureRetryRequest, session: SessionDep, settings: Settings
) -> UploadResponse | Offer:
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
    if proposal := await prepare_retry(session, settings, lecture):
        return proposal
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
    if settings.billing_mode != "off" and lecture.status != LectureStatus.completed:
        quote = await session.get(Quote, lecture.id)
        if quote and quote.state != "done":
            # Do not expose a checkpoint or an unpublished result after an expired hold.
            result.summary = None
            if lecture.awaiting_capture:
                result.processing_step = "payment"
            elif result.transcription and lecture.status == LectureStatus.needs_review:
                result.review_sample = result.transcription.clean_text[:300]
            elif result.transcription and lecture.status == LectureStatus.processing:
                result.processing_step = "notes"
            result.transcription = None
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
    question_id = await reserve_question(session, settings, user_id)
    await session.commit()
    successful = False
    try:
        answer = await AIService(settings).answer_question(clean_text, body.question)
        successful = True
    except AIUnavailable as exc:
        await record_event(
            session, "chat_failed", user_id=user_id, lecture_id=file_id, error=exc, status_code=503
        )
        raise HTTPException(status_code=503, detail="AI provider is unavailable") from None
    finally:
        if question_id:
            with CancelScope(shield=True):
                await settle_question(session, settings, user_id, question_id, success=successful)
                await session.commit()
    return ChatResponse(answer=answer)
