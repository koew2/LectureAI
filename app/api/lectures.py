"""Lecture upload, status and a context-grounded AI tutor."""

import re
from contextlib import suppress
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal
from uuid import UUID, uuid4, uuid5

from anyio import CancelScope, CapacityLimiter, to_thread
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import UploadFile

from app.api.deps import CurrentUser, SessionDep, SettingsDep, owned_lecture
from app.api.limits import limit_chat, limit_upload
from app.api.subjects import owned_subject
from app.checkout_models import Quote
from app.core.config import Settings
from app.material_models import MaterialEdit
from app.models import AudioFile, LectureStatus, Quiz, Summary, Transcription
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
from app.services.billing import active_plan, reserve_question, settle_question
from app.services.checkout import Offer, prepare_retry
from app.services.event_log import add_event, record_event
from app.services.material_extract import (
    DOCUMENT_EXTENSIONS,
    MAX_DOCUMENT_BYTES,
    MAX_PHOTO_BYTES,
    PHOTO_EXTENSIONS,
    MaterialError,
    normalize_photo,
)
from app.services.materials import authorize_source, material_access, material_notes, snippet
from app.services.note_text import visible_notes
from app.services.quotes import check_storage, storage_lock, store_quote
from app.services.storage import (
    discard_upload,
    open_audio_upload,
    save_upload,
)
from app.services.transcription import SUPPORTED_LANGUAGES
from app.services.trials import TRIAL_LIFETIME, incoming_directory
from app.worker import enqueue_lecture

router = APIRouter(prefix="/lectures", tags=["Lectures"])
_PHOTO_DECODERS = CapacityLimiter(2)


def upload_schema(*, include_subject: bool, include_language: bool = True) -> dict[str, object]:
    # Keep multipart documented while parsing explicitly after route dependencies.
    properties: dict[str, object] = {
        "file": {"type": "string", "format": "binary"},
    }
    if include_language:
        properties["language"] = {"type": "string", "maxLength": 4}
    if include_subject:
        properties["subject_id"] = {"type": "string", "format": "uuid"}
    schema = {"type": "object", "required": ["file"], "properties": properties}
    return {
        "requestBody": {
            "required": True,
            "content": {"multipart/form-data": {"schema": schema}},
        }
    }


UPLOAD_SCHEMA = upload_schema(include_subject=False)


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
    tutor_only: bool = False,
    q: Annotated[str, Query(max_length=255, pattern=r"^[^\x00]*$")] = "",
) -> list[LectureListItem]:
    """Return the user's lectures, newest first. Use subject_id=none for unassigned ones."""
    statement = select(AudioFile).where(AudioFile.user_id == user.id)
    if subject_id == "none":
        statement = statement.where(AudioFile.subject_id.is_(None))
    elif subject_id is not None:
        await owned_subject(subject_id, user.id, session)
        statement = statement.where(AudioFile.subject_id == subject_id)
    if completed_only or tutor_only:
        statement = statement.where(AudioFile.status == LectureStatus.completed)
    if tutor_only:
        # Older imported lectures may only have notes. The course tutor needs
        # the source transcription for every entry to verify its references.
        statement = statement.where(
            AudioFile.awaiting_capture.is_(False), AudioFile.transcription.has()
        )
    if term := q.strip():
        # Literal, case-insensitive search including Cyrillic on PostgreSQL and SQLite.
        pattern = "(?i)" + re.escape(term)
        raw_notes = func.coalesce(MaterialEdit.text, Summary.structured_markdown)
        notes = func.replace(func.replace(func.replace(raw_notes, "**", ""), "==", ""), "`", "")
        plain_term = term.replace("**", "").replace("==", "").replace("`", "")
        # A table row is read with spaces between cells. A literal query
        # spanning two cells can therefore contain a pipe in the source.
        plain_pattern = "(?i)" + re.escape(plain_term or term)
        candidate = notes.regexp_match(plain_pattern)
        if " " in plain_term:
            word = max(plain_term.split(" "), key=len)
            candidate = or_(
                candidate,
                and_(notes.contains("|"), notes.regexp_match("(?i)" + re.escape(word))),
            )
        visible = AudioFile.status == LectureStatus.completed
        matched = (
            statement.outerjoin(Summary, Summary.file_id == AudioFile.id)
            .outerjoin(MaterialEdit, MaterialEdit.file_id == AudioFile.id)
            .outerjoin(Transcription, Transcription.file_id == AudioFile.id)
            .where(
                or_(
                    AudioFile.filename.regexp_match(pattern),
                    and_(
                        visible,
                        or_(
                            raw_notes.regexp_match(pattern),
                            candidate,
                            Transcription.clean_text.regexp_match(pattern),
                        ),
                    ),
                )
            )
            .add_columns(raw_notes, Transcription.clean_text)
            .order_by(AudioFile.created_at.desc(), AudioFile.id.desc())
            .execution_options(yield_per=12)
        )
        results = []
        # SQL selects candidates without decoding all of a user's notes. Check
        # balanced markup before pagination so a false match never hides a real hit.
        rows = await session.stream(matched)
        try:
            async for lecture, original, transcript in rows:
                item = _list_item(lecture, settings)
                if lecture.status == LectureStatus.completed:
                    item.summary_match = snippet(visible_notes(original), term)
                    item.transcript_match = snippet(transcript, term)
                if not (
                    item.summary_match or item.transcript_match or snippet(item.filename, term)
                ):
                    continue
                if offset:
                    offset -= 1
                    continue
                results.append(item)
                if len(results) == limit:
                    break
        finally:
            await rows.close()
        return results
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
    openapi_extra=upload_schema(include_subject=True),
)
async def upload_lecture(
    request: Request,
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
    recording_id: Annotated[UUID | None, Header(alias="X-Recording-Id")] = None,
) -> UploadResponse | Offer:
    """Accept mp3/wav/m4a/ogg for background validation, transcription and study generation."""
    if settings.billing_mode != "off":
        async with open_audio_upload(request, settings) as (file, size, language, subject_id):
            selected = _validate_language(language or settings.whisper_language or "auto")
            if subject_id is not None:
                await owned_subject(subject_id, user.id, session)
            return await store_quote(session, settings, user.id, file, size, selected, subject_id)
    # Metered uploads already deduplicate by digest in store_quote.
    return await store_lecture(
        request, session, settings, user_id=user.id, recording_id=recording_id
    )


async def store_lecture(
    request: Request,
    session: SessionDep,
    settings: Settings,
    *,
    user_id: UUID | None,
    trial_digest: str | None = None,
    material: bool = False,
    recording_id: UUID | None = None,
) -> UploadResponse:
    # A browser can disappear between a successful commit and receipt of our response.
    # Scope the draft identity to the account, even for an identical client-supplied UUID.
    file_id = uuid5(user_id, f"recorder:{recording_id}") if user_id and recording_id else uuid4()
    source = "audio"
    if material:
        settings = settings.model_copy(
            update={"max_upload_bytes": min(MAX_DOCUMENT_BYTES, settings.max_upload_bytes)}
        )
    path: Path | None = None
    commit_started = False
    try:
        async with open_audio_upload(request, settings) as (file, size, language, subject_id):
            filename = PureWindowsPath(file.filename or "").name.replace("\x00", "")[:255]
            if material:
                extension = Path(file.filename or "").suffix.lower()
                if extension not in DOCUMENT_EXTENSIONS | PHOTO_EXTENSIONS:
                    raise HTTPException(415, "Выбери PDF, DOCX, PPTX, TXT, JPEG, PNG или WebP.")
                if not size:
                    raise HTTPException(400, "В файле нет данных.")
                source = "photo" if extension in PHOTO_EXTENSIONS else "document"
                if source == "photo":
                    if size > MAX_PHOTO_BYTES:
                        raise HTTPException(413, "Фото больше 12 МиБ.")
                    if (
                        not user_id
                        or not (await material_access(session, settings, user_id)).photos
                    ):
                        raise HTTPException(403, "Фотографии доступны с тарифа Student.")
                    # Strip location and device metadata before the first durable write.
                    try:
                        jpeg = await to_thread.run_sync(
                            normalize_photo, await file.read(), limiter=_PHOTO_DECODERS
                        )
                    except MaterialError as exc:
                        raise HTTPException(422, str(exc)) from None
                    size = len(jpeg)
                    file = UploadFile(BytesIO(jpeg), filename="photo.jpg", size=size)
                selected = "auto"
            else:
                selected = _validate_language(language or settings.whisper_language or "auto")
            if subject_id is not None:
                if user_id is None:
                    raise HTTPException(status_code=422, detail="A trial cannot have a subject")
                await owned_subject(subject_id, user_id, session)
            await storage_lock(session)
            if user_id is None:
                active = await session.scalar(
                    select(func.count(AudioFile.id)).where(AudioFile.user_id.is_(None))
                )
                if (active or 0) >= settings.trial_max_active:
                    raise HTTPException(status_code=503, detail="Guest storage is full")
                storage = settings.model_copy(update={"upload_dir": incoming_directory(settings)})
            else:
                if recording_id:
                    existing = await session.scalar(
                        select(AudioFile).where(
                            AudioFile.id == file_id, AudioFile.user_id == user_id
                        )
                    )
                    if existing:
                        return UploadResponse(id=file_id, status=existing.status)
                await check_storage(session, settings, user_id, size)
                storage = settings
            if material:
                path = await save_upload(
                    file, file_id, storage, formats=set(DOCUMENT_EXTENSIONS | PHOTO_EXTENSIONS)
                )
            else:
                path = await save_upload(file, file_id, storage)
        lecture = AudioFile(
            id=file_id,
            user_id=user_id,
            subject_id=subject_id,
            trial_digest=trial_digest,
            trial_expires_at=datetime.now(UTC) + TRIAL_LIFETIME if user_id is None else None,
            file_path=str(path),
            filename=filename,
            language=selected,
            source_kind=source,
        )
        if material and user_id is not None:
            await authorize_source(session, settings, user_id, lecture)
            plan, _ = await active_plan(session, settings, user_id)
            lecture.billing_priority = plan == "pro"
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
    if lecture.source_kind != "audio":
        if body.language or body.confirm_language or not lecture.user_id:
            raise HTTPException(422, "Выбор языка записи доступен только для аудио.")
        await authorize_source(session, settings, lecture.user_id, lecture)
    elif body.language is not None:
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
    if result.summary and lecture.summary:
        result.notes = material_notes(lecture.summary, await session.get(MaterialEdit, file_id))
        if lecture.status == LectureStatus.completed:
            result.features = await material_access(session, settings, user.id)
            result.quiz_available = bool(
                result.transcription and result.transcription.clean_text.strip()
            )
            if not result.quiz_available:
                # Legacy notes may retain a graded quiz without its source transcript.
                saved_quiz = select(Quiz.id).where(
                    Quiz.lecture_id == file_id, Quiz.summary_id == lecture.summary.id
                )
                result.quiz_available = await session.scalar(saved_quiz) is not None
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
