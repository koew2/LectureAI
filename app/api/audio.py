"""Private, seekable audio for a lecture owner or an authorized preview."""

import stat
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from sqlalchemy import select

from app.api.deps import (
    SessionDep,
    SettingsDep,
    cookie_user,
    docs_bearer,
    get_current_user,
    unauthorized,
)
from app.core.config import Settings
from app.models import AudioFile

router = APIRouter(prefix="/lectures", tags=["Lectures"])
MEDIA_TYPES = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
}


def _recording(settings: Settings, file_id: UUID, file_path: str | Path) -> FileResponse:
    # Never use the original client filename. Even a stale database path must only
    # address this lecture's own regular file on the configured upload volume.
    path = Path(file_path)
    mime = MEDIA_TYPES.get(path.suffix)
    try:
        expected = settings.upload_dir.resolve() / f"{file_id}{path.suffix}"
        if not mime or path.absolute() != expected:
            raise HTTPException(404, "Audio not found")
        info = expected.lstat()
    except (OSError, ValueError, RuntimeError):
        raise HTTPException(404, "Audio not found") from None
    if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
        raise HTTPException(404, "Audio not found")
    return FileResponse(
        expected,
        media_type=mime,
        stat_result=info,
        headers={
            "Cache-Control": "private, no-store",
            "Cross-Origin-Resource-Policy": "same-origin",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


async def audio_response(
    request: Request, settings: Settings, file_id: UUID, file_path: str | Path
) -> FileResponse:
    """Call only after ownership checks. For trials pass the clipped file exclusively."""
    if request.headers.get("sec-fetch-site", "none") not in {"none", "same-origin"}:
        raise HTTPException(403, "Same-origin playback required")
    # Browsers seek with one byte range. Avoid parsing arbitrary multipart ranges.
    ranges = request.headers.getlist("range")
    if len(ranges) > 1 or any(len(value) > 128 or "," in value for value in ranges):
        raise HTTPException(416, "Request one audio range at a time")
    return await run_in_threadpool(_recording, settings, file_id, file_path)


@router.head("/{file_id}/audio", include_in_schema=False)
@router.get("/{file_id}/audio", response_class=FileResponse)
async def lecture_audio(
    file_id: UUID,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    access_token: Annotated[str | None, Depends(docs_bearer)],
) -> FileResponse:
    """Read the owner's recording, supporting byte ranges for native media controls."""
    # An HTML audio element cannot attach a bearer token. Revalidate the live
    # browser session on each seek instead of putting credentials in a URL.
    if "authorization" not in request.headers:
        user = await cookie_user(request, session, settings, browser=True)
    elif access_token is not None:
        user = await get_current_user(access_token, session, settings, request)
    else:
        raise unauthorized()
    if user is None:
        raise unauthorized()
    request.state.event_user_id = user.id
    path = await session.scalar(
        select(AudioFile.file_path).where(AudioFile.id == file_id, AudioFile.user_id == user.id)
    )
    if path is None:
        raise HTTPException(404, "Lecture not found")
    # Release the database connection before streaming a potentially long file.
    await session.rollback()
    return await audio_response(request, settings, file_id, path)
