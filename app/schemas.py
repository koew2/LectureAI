"""Validated request/response contracts exposed in OpenAPI."""

import re
import unicodedata
from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.models import LectureStatus
from app.services.anchors import match_points


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class RegisterRequest(BaseModel):
    email: EmailStr
    referral_code: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{32}$")
    username: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=80, pattern=r"^[^\x00-\x1f\x7f]+$"
        ),
    ]
    password: SecretStr = Field(min_length=10, max_length=128)
    password_confirmation: SecretStr = Field(min_length=10, max_length=128)

    @field_validator("password", "password_confirmation")
    @classmethod
    def password_is_utf8(cls, value: SecretStr) -> SecretStr:
        try:
            value.get_secret_value().encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("Password must be valid Unicode") from None
        return value

    @model_validator(mode="after")
    def passwords_match(self) -> Self:
        if self.password != self.password_confirmation:
            raise ValueError("Passwords do not match")
        return self


class RegisterConfirmRequest(RegisterRequest):
    code: str = Field(pattern=r"^[0-9]{6}$", min_length=6, max_length=6)


class UserResponse(ORMModel):
    id: UUID
    email: EmailStr
    username: str | None
    is_active: bool
    created_at: datetime


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    is_admin: bool = False


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=1, max_length=4096)


class FlashcardData(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=4000)
    answer: str = Field(min_length=1, max_length=8000)


def _summary_markdown(value: str) -> str:
    """Recover line breaks in generated notes, including previously saved results."""
    if not value.startswith("#") or "\n" in value or "`" in value:
        return value
    text = re.sub(r"<br\s*/?>", "\n", value, flags=re.IGNORECASE).strip()
    # Some providers drop the escape before a newline in a Russian bullet list.
    text = re.sub(r"(?<=[а-яА-ЯёЁ.!?])n(?=-\s+[А-ЯЁ])", "\n", text)
    if "\n" not in text and re.search(r"\w\{$", text):
        text = text[:-1]
    return text


SummaryMarkdown = Annotated[str, AfterValidator(_summary_markdown)]


class StudyNotes(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    structured_markdown: SummaryMarkdown = Field(min_length=1, max_length=100000)
    key_points_json: list[Annotated[str, StringConstraints(min_length=1)]] = Field(
        min_length=1, max_length=100
    )
    flashcards: list[FlashcardData] = Field(min_length=1, max_length=50)

    @field_validator("key_points_json")
    @classmethod
    def unique_key_points(cls, points: list[str]) -> list[str]:
        unique: dict[str, str] = {}
        for point in points:
            normalized = " ".join(point.casefold().split()).removesuffix(".")
            unique.setdefault(normalized, point)
        return list(unique.values())


class FlashcardResponse(ORMModel):
    id: UUID
    question: str
    answer: str
    studied: bool


class TranscriptionResponse(ORMModel):
    raw_text: str
    clean_text: str
    timestamps_json: list[dict[str, str | float]]


class SummaryResponse(ORMModel):
    structured_markdown: SummaryMarkdown
    key_points_json: list[str]
    flashcards: list[FlashcardResponse]


class SubjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80, pattern=r"^[^\x00-\x1f\x7f]+$")

    @field_validator("name", mode="before")
    @classmethod
    def normalize_name(cls, value: object) -> object:
        if isinstance(value, str):
            return unicodedata.normalize("NFC", " ".join(value.split()))
        return value


class SubjectResponse(BaseModel):
    id: UUID
    name: str
    lecture_count: int


class LectureSubjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject_id: UUID | None


class MaterialAccess(BaseModel):
    photos: bool
    maps: bool
    translate: bool
    speech: bool
    documents_left: int | None


class MaterialNotes(BaseModel):
    text: str
    version: str
    edited: bool
    original: str


class LectureListItem(ORMModel):
    source_kind: Literal["audio", "document", "photo"] = "audio"
    summary_match: str | None = None
    transcript_match: str | None = None
    id: UUID
    subject_id: UUID | None = None
    filename: str | None
    duration: float | None
    original_duration: float | None = None
    status: LectureStatus
    created_at: datetime
    updated_at: datetime
    language: str
    requested_language: str | None
    detected_language: str | None
    language_probability: float | None
    stalled: bool = False


class LectureRetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: str | None = Field(default=None, min_length=2, max_length=4)
    confirm_language: bool = False

    @model_validator(mode="after")
    def single_action(self) -> Self:
        if self.language and self.confirm_language:
            raise ValueError("Choose a language or confirm the current transcript")
        return self


class LectureResponse(LectureListItem):
    notes: MaterialNotes | None = None
    features: MaterialAccess | None = None
    quiz_available: bool = False
    error_message: str | None
    processing_step: Literal["notes", "payment"] | None = None
    review_sample: str | None = None
    transcription: TranscriptionResponse | None
    summary: SummaryResponse | None
    point_segments: list[int | None] = Field(default_factory=list)

    @model_validator(mode="after")
    def locate_points(self) -> Self:
        if self.summary and self.transcription and self.status == LectureStatus.completed:
            self.point_segments = match_points(
                self.summary.key_points_json, self.transcription.timestamps_json
            )
        return self


class TrialResponse(LectureResponse):
    trial_expires_at: datetime


class AdminProcessingItem(BaseModel):
    lecture_id: UUID
    filename: str | None
    username: str | None
    user_email: str
    successful: bool
    finished_at: datetime | None
    uploaded_at: datetime
    error_message: str | None


class AdminProcessingPage(BaseModel):
    items: list[AdminProcessingItem]
    next_before: int | None
    successful_count: int
    failed_count: int


class AdminEventItem(BaseModel):
    id: int
    created_at: datetime
    level: Literal["info", "error"]
    event: str
    username: str | None
    user_email: str | None
    lecture_id: UUID | None
    error_type: str | None
    status_code: int | None


class AdminEventPage(BaseModel):
    items: list[AdminEventItem]
    next_before: int | None


class UploadResponse(BaseModel):
    id: UUID
    status: LectureStatus


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=4000, pattern=r"\S")


class ChatResponse(BaseModel):
    answer: str
