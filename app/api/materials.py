"""Owner-only documents, edited notes, translations and flashcard exports."""

from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.api.deps import CurrentUser, SessionDep, SettingsDep
from app.api.lectures import store_lecture, upload_schema
from app.api.limits import limit_chat, limit_upload
from app.material_models import MaterialEdit
from app.models import AudioFile, Flashcard, LectureStatus, Summary
from app.schemas import MaterialAccess, MaterialNotes, UploadResponse
from app.services.ai import AIService, AIUnavailable
from app.services.materials import anki_tsv, material_access, material_notes
from app.services.rate_limit import get_rate_limiter

router = APIRouter(prefix="/materials", tags=["Study materials"])
LANGUAGES = {
    "ru": "Russian",
    "en": "English",
    "de": "German",
    "fr": "French",
    "es": "Spanish",
    "it": "Italian",
    "pt": "Portuguese",
    "zh": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
    "tr": "Turkish",
    "ar": "Arabic",
    "uk": "Ukrainian",
    "kk": "Kazakh",
}


class Version(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = Field(min_length=1, max_length=73)


class EditRequest(Version):
    text: str = Field(min_length=1, max_length=100000, pattern=r"^[^\x00]*$")

    @field_validator("text")
    @classmethod
    def check_content(cls, text: str) -> str:
        if not text.strip():
            raise ValueError("Пустой конспект")
        return text


class TranslationRequest(Version):
    language: str = Field(min_length=2, max_length=2)


@router.get("/access")
async def access(user: CurrentUser, session: SessionDep, settings: SettingsDep) -> MaterialAccess:
    return await material_access(session, settings, user.id)


@router.post(
    "/upload",
    status_code=202,
    dependencies=[Depends(limit_upload)],
    openapi_extra=upload_schema(include_subject=True, include_language=False),
)
async def upload(
    request: Request, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> UploadResponse:
    """Process a private PDF, DOCX, PPTX, TXT, JPEG, PNG or WebP as study material."""
    return await store_lecture(request, session, settings, user_id=user.id, material=True)


async def _saved(
    session: SessionDep, owner: UUID, file_id: UUID, version: str, *, lock: bool = False
) -> tuple[AudioFile, Summary, MaterialEdit | None, MaterialNotes]:
    statement = (
        select(AudioFile)
        .where(AudioFile.id == file_id, AudioFile.user_id == owner)
        .options(selectinload(AudioFile.summary))
    )
    if lock:
        statement = statement.with_for_update()
    lecture = await session.scalar(statement)
    if not lecture:
        raise HTTPException(404, "Материал не найден.")
    if lecture.status != LectureStatus.completed or not lecture.summary:
        raise HTTPException(409, "Дождись завершения обработки.")
    edit = await session.get(MaterialEdit, file_id)
    notes = material_notes(lecture.summary, edit)
    if notes.version != version:
        raise HTTPException(409, "Конспект изменился. Обнови страницу и сравни версии.")
    return lecture, lecture.summary, edit, notes


@router.put("/{file_id}/notes")
async def save_notes(
    file_id: UUID, body: EditRequest, user: CurrentUser, session: SessionDep
) -> MaterialNotes:
    _, summary, edit, notes = await _saved(session, user.id, file_id, body.version, lock=True)
    if body.text == notes.text:
        return notes
    if not edit:
        edit = MaterialEdit(file_id=file_id)
        session.add(edit)
    edit.text = body.text
    # AudioFile.updated_at marks processing for Telegram and legacy review schedules.
    # An edit has its own version and must not look like a newly processed lecture.
    edit.version = uuid4()
    result = material_notes(summary, edit)
    await session.commit()
    return result


@router.post("/{file_id}/translation", dependencies=[Depends(limit_chat)])
async def translate(
    file_id: UUID,
    body: TranslationRequest,
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
) -> dict[str, str]:
    _, _, _, notes = await _saved(session, user.id, file_id, body.version)
    if not (await material_access(session, settings, user.id)).translate:
        raise HTTPException(403, "Перевод доступен с тарифа Student.")
    if body.language not in LANGUAGES:
        raise HTTPException(422, "Выбери язык перевода.")
    await session.rollback()
    try:
        text = await AIService(settings).translate_notes(notes.text, LANGUAGES[body.language])
    except AIUnavailable:
        raise HTTPException(503, "Не удалось получить перевод. Повтори позже.") from None
    return {"text": text, "version": notes.version}


@router.get("/{file_id}/anki", response_class=Response)
async def download_anki(
    file_id: UUID, request: Request, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> Response:
    if settings.rate_limit_enabled:
        await get_rate_limiter(request).check("export", str(user.id), 20, 60)
    cards = list(
        await session.scalars(
            select(Flashcard)
            .join(Summary)
            .join(AudioFile)
            .where(
                AudioFile.id == file_id,
                AudioFile.user_id == user.id,
                AudioFile.status == LectureStatus.completed,
            )
            .order_by(Flashcard.id)
        )
    )
    if not cards:
        raise HTTPException(404, "Карточки не найдены.")
    return Response(
        anki_tsv(cards),
        media_type="text/tab-separated-values",
        headers={
            "Content-Disposition": 'attachment; filename="LectureAI-Anki.txt"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
