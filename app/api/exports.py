"""Private study notes and a fixed catalogue of ready-made public downloads."""

import json
import re
from functools import cache, lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import quote
from uuid import UUID

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import TypeAdapter
from sqlalchemy import select

from app.api.deps import CurrentUser, SessionDep, SettingsDep
from app.material_models import MaterialEdit
from app.models import AudioFile, LectureStatus, Summary
from app.schemas import SummaryMarkdown
from app.services.exports import export_summary
from app.services.rate_limit import get_rate_limiter

router = APIRouter(tags=["Lectures"])
ExportFormat = Literal["pdf", "docx"]
_MIME = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
_LIMIT = CapacityLimiter(2)
_MARKDOWN = TypeAdapter(SummaryMarkdown)
DOWNLOAD_RESPONSES: dict[int | str, dict[str, object]] = {
    200: {
        "content": {
            mime: {"schema": {"type": "string", "format": "binary"}} for mime in _MIME.values()
        }
    }
}


def _attachment(title: str, data: bytes, format: ExportFormat, *, public: bool = False) -> Response:
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*\u202a-\u202e]', "", title).strip(" .")[:96]
    filename = quote(f"{name or 'LectureAI'} — конспект.{format}", safe="")
    return Response(
        data,
        media_type=_MIME[format],
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
            "Cache-Control": "public, max-age=3600" if public else "private, no-store",
            "Cross-Origin-Resource-Policy": "same-origin",
            "X-Content-Type-Options": "nosniff",
        },
    )


async def summary_response(
    title: str | None, markdown: str, key_points: list[str], format: ExportFormat
) -> Response:
    """Call only after verifying ownership of the lecture or the temporary preview."""
    title = (
        re.sub(r"(?i)\.(mp3|wav|m4a|ogg|pdf|docx|pptx|txt|png|jpe?g|webp)$", "", title or "")
        or "Лекция"
    )
    data = await to_thread.run_sync(
        export_summary, title, markdown, key_points, format, limiter=_LIMIT
    )
    return _attachment(title, data, format)


@router.get(
    "/lectures/{file_id}/summary.{format}", response_class=Response, responses=DOWNLOAD_RESPONSES
)
async def download_summary(
    file_id: UUID,
    format: ExportFormat,
    request: Request,
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
) -> Response:
    """Download a finished lecture's notes without loading its audio or transcript."""
    if settings.rate_limit_enabled:
        await get_rate_limiter(request).check("export", str(user.id), 20, 60)
    row = (
        await session.execute(
            select(
                AudioFile.filename,
                AudioFile.status,
                Summary.structured_markdown,
                MaterialEdit.text,
                Summary.key_points_json,
            )
            .outerjoin(MaterialEdit, MaterialEdit.file_id == AudioFile.id)
            .outerjoin(Summary, Summary.file_id == AudioFile.id)
            .where(AudioFile.id == file_id, AudioFile.user_id == user.id)
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Lecture not found")
    if row.status != LectureStatus.completed or not row.structured_markdown:
        raise HTTPException(status_code=409, detail="Summary is not ready")
    await session.rollback()
    # Only legacy model output needs newline repair. Literal edits belong to the author.
    body = row.text if row.text is not None else _MARKDOWN.validate_python(row.structured_markdown)
    return await summary_response(row.filename, body, row.key_points_json, format)


@cache
def _examples() -> dict[str, tuple[str, str, list[str]]]:
    path = Path(__file__).resolve().parents[1] / "web" / "assets" / "demo-lectures.json"
    return {
        item["slug"]: (item["title"], item["markdown"], item["key_points"])
        for item in json.loads(path.read_text(encoding="utf-8"))
    }


@lru_cache(maxsize=12)
def _public_export(slug: str, format: ExportFormat) -> tuple[str, bytes]:
    example = _examples().get(slug)
    if example is None:
        raise HTTPException(status_code=404, detail="Example not found")
    return example[0], export_summary(*example, format)


@router.get(
    "/examples/{slug}/summary.{format}", response_class=Response, responses=DOWNLOAD_RESPONSES
)
async def download_example(slug: str, format: ExportFormat) -> Response:
    """Download a built-in example, never content from the lecture database."""
    title, data = await to_thread.run_sync(_public_export, slug, format, limiter=_LIMIT)
    return _attachment(title, data, format, public=True)
