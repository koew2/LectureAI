"""An unguessable, path-scoped HttpOnly credential protects each temporary lecture."""

from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from sqlalchemy import select, text
from sqlalchemy.orm import selectinload

from app.api.audio import audio_response
from app.api.auth import browser_request
from app.api.deps import CurrentUser, SessionDep, SettingsDep
from app.api.exports import DOWNLOAD_RESPONSES, ExportFormat, summary_response
from app.api.lectures import UPLOAD_SCHEMA, schedule_retry, store_lecture
from app.api.limits import limit_trial, limit_trial_export
from app.models import AudioFile, LectureStatus, Summary
from app.recovery import is_stalled
from app.schemas import LectureRetryRequest, SummaryResponse, TrialResponse, UploadResponse
from app.services.billing import reward_for_lecture
from app.services.event_log import add_event
from app.services.quotes import account_paths
from app.services.storage import check_account_upload_quota
from app.services.trials import TRIAL_LIFETIME, preview_path

router = APIRouter(prefix="/trials", tags=["Free trial"])
COOKIE = "lectureai_trial"


def require_browser(request: Request) -> None:
    if not browser_request(request):
        raise HTTPException(403, "Browser header required")


def _cookie_path(file_id: UUID) -> str:
    return f"/api/v1/trials/{file_id}"


async def _trial(
    request: Request,
    file_id: UUID,
    session: SessionDep,
    *,
    lock: bool = False,
    results: bool = False,
) -> AudioFile:
    token = request.cookies.get(COOKIE, "")
    stmt = select(AudioFile).where(
        AudioFile.id == file_id,
        AudioFile.user_id.is_(None),
        AudioFile.trial_expires_at > datetime.now(UTC),
        AudioFile.trial_digest == sha256(token.encode()).hexdigest(),
    )
    if lock:
        stmt = stmt.with_for_update()
    if results:
        stmt = stmt.options(
            selectinload(AudioFile.transcription),
            selectinload(AudioFile.summary).selectinload(Summary.flashcards),
        )
    trial: AudioFile | None = await session.scalar(stmt) if token else None
    if trial is None:
        raise HTTPException(404, "Trial not found")
    return trial


@router.post(
    "/upload",
    status_code=202,
    openapi_extra=UPLOAD_SCHEMA,
    dependencies=[Depends(require_browser), Depends(limit_trial)],
)
async def start_trial(
    request: Request, response: Response, session: SessionDep, settings: SettingsDep
) -> UploadResponse:
    token = token_urlsafe(32)
    result = await store_lecture(
        request, session, settings, user_id=None, trial_digest=sha256(token.encode()).hexdigest()
    )
    response.set_cookie(
        COOKIE,
        token,
        path=_cookie_path(result.id),
        max_age=int(TRIAL_LIFETIME.total_seconds()),
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
    )
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.get("/{file_id}")
async def trial_result(
    file_id: UUID, request: Request, response: Response, session: SessionDep, settings: SettingsDep
) -> TrialResponse:
    trial = await _trial(request, file_id, session, results=True)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    result = TrialResponse.model_validate(trial)
    result.stalled = is_stalled(trial, settings)
    return result


@router.head("/{file_id}/audio", include_in_schema=False)
@router.get("/{file_id}/audio", response_class=FileResponse)
async def trial_audio(
    file_id: UUID, request: Request, session: SessionDep, settings: SettingsDep
) -> FileResponse:
    trial = await _trial(request, file_id, session)
    # The incoming file must never be readable, including while the worker is preparing it.
    if trial.original_duration is None or Path(trial.file_path) != preview_path(settings, file_id):
        raise HTTPException(404, "Audio not found")
    path = trial.file_path
    await session.rollback()
    return await audio_response(request, settings, file_id, path)


@router.get(
    "/{file_id}/summary.{format}",
    dependencies=[Depends(limit_trial_export)],
    response_class=Response,
    responses=DOWNLOAD_RESPONSES,
)
async def trial_summary(
    file_id: UUID, format: ExportFormat, request: Request, session: SessionDep
) -> Response:
    trial = await _trial(request, file_id, session, results=True)
    if trial.status != LectureStatus.completed or trial.summary is None:
        raise HTTPException(409, "Summary not ready")
    summary = SummaryResponse.model_validate(trial.summary)
    title = trial.filename or "Лекция"
    await session.rollback()
    return await summary_response(
        title, summary.structured_markdown, summary.key_points_json, format
    )


@router.post(
    "/{file_id}/retry",
    status_code=202,
    dependencies=[Depends(require_browser), Depends(limit_trial)],
)
async def retry_trial(
    file_id: UUID,
    request: Request,
    body: LectureRetryRequest,
    session: SessionDep,
    settings: SettingsDep,
) -> UploadResponse:
    trial = await _trial(request, file_id, session, lock=True)
    if trial.original_duration is None:
        raise HTTPException(409, "Upload another recording")
    response = await schedule_retry(trial, body, session, settings)
    assert isinstance(response, UploadResponse)  # Guest previews never enter checkout.
    return response


@router.post("/{file_id}/claim", dependencies=[Depends(require_browser)])
async def save_trial(
    file_id: UUID,
    request: Request,
    response: Response,
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
) -> UploadResponse:
    """Transfer an existing result once, preserving the clipped audio and all study material."""
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(1063985410, 1)"))
    trial = await _trial(request, file_id, session, lock=True)
    preview = preview_path(settings, file_id)
    if (
        trial.status != LectureStatus.completed
        or trial.original_duration is None
        or Path(trial.file_path) != preview
    ):
        raise HTTPException(409, "Trial is not ready")
    paths = await account_paths(session, user.id)
    try:
        size = (await run_in_threadpool(preview.stat)).st_size
    except OSError:
        raise HTTPException(404, "Audio not found") from None
    await check_account_upload_quota(paths, size, settings.upload_quota_bytes)
    trial.user_id = user.id
    trial.trial_digest = None
    trial.trial_expires_at = None
    await reward_for_lecture(session, settings, trial)
    add_event(session, "trial_saved", user_id=user.id, lecture_id=file_id)
    await session.commit()
    response.delete_cookie(
        COOKIE,
        path=_cookie_path(file_id),
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
    )
    response.headers["Cache-Control"] = "private, no-store"
    return UploadResponse(id=file_id, status=trial.status)
