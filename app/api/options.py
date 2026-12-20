"""Public upload constraints. Never expose provider credentials or internal URLs."""

from fastapi import APIRouter
from pydantic import BaseModel

from app.api.deps import SettingsDep
from app.services.ai import LOCAL_DEMO_MODEL
from app.services.transcription import SUPPORTED_LANGUAGES

router = APIRouter(tags=["Lectures"])


class LectureOptions(BaseModel):
    max_upload_bytes: int
    max_audio_seconds: int
    default_language: str
    languages: list[str]
    local_ai: bool
    simulated_ai: bool


@router.get("/lecture-options")
async def lecture_options(settings: SettingsDep) -> LectureOptions:
    return LectureOptions(
        max_upload_bytes=settings.max_upload_bytes,
        max_audio_seconds=settings.max_audio_seconds,
        default_language=settings.whisper_language or "auto",
        languages=sorted(SUPPORTED_LANGUAGES),
        local_ai=bool(settings.ai_base_url),
        simulated_ai=bool(settings.ai_base_url) and settings.ai_model == LOCAL_DEMO_MODEL,
    )
