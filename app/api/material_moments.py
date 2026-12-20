"""Bookmarks and normalized snapshots anchored to the audio clock."""

import hashlib
from pathlib import Path
from typing import Annotated
from uuid import UUID

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, func, select

from app.api.deps import CurrentUser, SessionDep, SettingsDep
from app.api.lectures import upload_schema
from app.checkout_models import Quote
from app.material_models import MaterialBookmark, MaterialPhoto
from app.models import AudioFile, LectureStatus
from app.services.checkout import check_ready
from app.services.material_extract import (
    MAX_PHOTO_BYTES,
    PHOTO_EXTENSIONS,
    MaterialError,
    extract_photo_text,
    normalize_photo,
)
from app.services.materials import material_access
from app.services.quotes import check_storage, storage_lock
from app.services.rate_limit import get_rate_limiter
from app.services.storage import open_audio_upload

router = APIRouter(prefix="/materials", tags=["Study materials"])
_OCR = CapacityLimiter(2)
MAX_PHOTOS = 20
MAX_BOOKMARKS = 300


class BookmarkRequest(BaseModel):
    model_config = ConfigDict(from_attributes=True, str_strip_whitespace=True)

    seconds: float = Field(ge=0, allow_inf_nan=False)
    label: str = Field(max_length=120, pattern=r"^[^\x00-\x1f]*$")


class Bookmark(BookmarkRequest):
    id: UUID


class Photo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    seconds: float
    text: str


class Moments(BaseModel):
    bookmarks: list[Bookmark]
    photos: list[Photo]


async def _audio(
    session: SessionDep, owner: UUID, file_id: UUID, *, lock: bool = False, pending: bool = False
) -> AudioFile | Quote:
    statement = select(AudioFile).where(AudioFile.id == file_id, AudioFile.user_id == owner)
    if lock:
        statement = statement.with_for_update()
    lecture = await session.scalar(statement)
    if pending and not lecture:
        # A recorded lecture can still be waiting for its owner's checkout confirmation.
        quote_query = select(Quote).where(Quote.id == file_id, Quote.user_id == owner)
        quote = await session.scalar(quote_query.with_for_update() if lock else quote_query)
        if quote:
            if quote.state == "ready":
                check_ready(quote)
                return quote
            # A checkout can complete before we take the quote lock. Avoid taking
            # the lecture lock after the quote lock. The storage lock serializes photos.
            lecture = await session.scalar(
                select(AudioFile).where(AudioFile.id == file_id, AudioFile.user_id == owner)
            )
    if not lecture or lecture.source_kind != "audio":
        raise HTTPException(404, "Запись не найдена.")
    if not pending and lecture.status != LectureStatus.completed:
        raise HTTPException(409, "Дождись завершения обработки.")
    return lecture


@router.get("/{file_id}/moments")
async def moments(
    file_id: UUID, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> Moments:
    audio = await _audio(session, user.id, file_id)
    marks = await session.scalars(
        select(MaterialBookmark)
        .where(MaterialBookmark.file_id == file_id)
        .order_by(MaterialBookmark.seconds, MaterialBookmark.id)
    )
    photos: list[Photo] = []
    if (await material_access(session, settings, user.id)).photos:
        rows = await session.scalars(
            select(MaterialPhoto)
            .where(MaterialPhoto.file_id == file_id)
            .order_by(MaterialPhoto.seconds, MaterialPhoto.id)
        )
        photos = [Photo.model_validate(row) for row in rows]
        # With billing off photos can arrive before decoding determines the duration.
        if audio.duration is not None:
            for photo in photos:
                photo.seconds = min(photo.seconds, audio.duration)
    return Moments(bookmarks=[Bookmark.model_validate(row) for row in marks], photos=photos)


@router.post("/{file_id}/bookmarks", status_code=201)
async def add_bookmark(
    file_id: UUID, body: BookmarkRequest, user: CurrentUser, session: SessionDep
) -> Bookmark:
    audio = await _audio(session, user.id, file_id, lock=True)
    if audio.duration is None or body.seconds > audio.duration:
        raise HTTPException(422, "Выбери момент внутри записи.")
    total = await session.scalar(
        select(func.count(MaterialBookmark.id)).where(MaterialBookmark.file_id == file_id)
    )
    if (total or 0) >= MAX_BOOKMARKS:
        raise HTTPException(409, "В записи уже 300 закладок.")
    mark = MaterialBookmark(file_id=file_id, seconds=body.seconds, label=body.label)
    session.add(mark)
    await session.commit()
    return Bookmark.model_validate(mark)


@router.delete("/{file_id}/bookmarks/{bookmark_id}", status_code=204)
async def remove_bookmark(
    file_id: UUID, bookmark_id: UUID, user: CurrentUser, session: SessionDep
) -> None:
    await _audio(session, user.id, file_id, lock=True)
    removed = await session.scalar(
        delete(MaterialBookmark)
        .where(MaterialBookmark.file_id == file_id, MaterialBookmark.id == bookmark_id)
        .returning(MaterialBookmark.id)
    )
    if not removed:
        raise HTTPException(404, "Закладка не найдена.")
    await session.commit()


def _prepare_photo(data: bytes) -> tuple[bytes, str]:
    picture = normalize_photo(data)
    try:
        recognized = extract_photo_text(picture)
    except MaterialError:
        # A diagram can be valuable even when it contains no readable text.
        recognized = ""
    return picture, recognized[:12000]


@router.post(
    "/{file_id}/photo",
    status_code=201,
    openapi_extra=upload_schema(include_subject=False, include_language=False),
)
async def attach(
    file_id: UUID,
    seconds: Annotated[float, Query(ge=0, allow_inf_nan=False)],
    request: Request,
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
) -> Photo:
    owner = user.id
    audio = await _audio(session, owner, file_id, pending=True)
    if not (await material_access(session, settings, owner)).photos:
        raise HTTPException(403, "Фотографии доступны с тарифа Student.")
    if seconds > (audio.duration if audio.duration is not None else settings.max_audio_seconds):
        raise HTTPException(422, "Момент фото за пределами записи.")
    if settings.rate_limit_enabled:
        await get_rate_limiter(request).check(
            "material-photo", str(owner), settings.uploads_per_hour * MAX_PHOTOS, 3600
        )
    await session.rollback()
    limits = settings.model_copy(
        update={"max_upload_bytes": min(MAX_PHOTO_BYTES, settings.max_upload_bytes)}
    )
    async with open_audio_upload(request, limits) as (upload, _, _, _):
        if not (upload.filename or "").lower().endswith(tuple(PHOTO_EXTENSIONS)):
            raise HTTPException(415, "Выбери JPEG, PNG или WebP.")
        data = await upload.read()
    try:
        picture, recognized = await to_thread.run_sync(_prepare_photo, data, limiter=_OCR)
    except MaterialError as exc:
        raise HTTPException(422, str(exc)) from None
    digest = hashlib.sha256(picture).hexdigest()
    await storage_lock(session)
    audio = await _audio(session, owner, file_id, pending=True, lock=True)
    if not (await material_access(session, settings, owner, lock=True)).photos:
        raise HTTPException(403, "Фотографии доступны с тарифа Student.")
    if audio.duration is not None and seconds > audio.duration:
        raise HTTPException(422, "Момент фото за пределами записи.")
    parent = MaterialPhoto.quote_id if isinstance(audio, Quote) else MaterialPhoto.file_id
    existing = await session.scalar(
        select(MaterialPhoto).where(
            parent == file_id, MaterialPhoto.seconds == seconds, MaterialPhoto.digest == digest
        )
    )
    if existing:
        return Photo.model_validate(existing)
    count = await session.scalar(select(func.count(MaterialPhoto.id)).where(parent == file_id))
    if (count or 0) >= MAX_PHOTOS:
        raise HTTPException(409, "К одной записи можно прикрепить до 20 фото.")
    await check_storage(session, settings, owner, len(picture))
    photo = MaterialPhoto(
        file_id=file_id if isinstance(audio, AudioFile) else None,
        quote_id=file_id if isinstance(audio, Quote) else None,
        seconds=seconds,
        image=picture,
        text=recognized,
        digest=digest,
    )
    session.add(photo)
    await session.commit()
    return Photo.model_validate(photo)


def _read_image(path: Path, expected_directory: Path, file_id: UUID) -> bytes:
    if (
        path.suffix not in PHOTO_EXTENSIONS
        or path != expected_directory.resolve() / f"{file_id}{path.suffix}"
    ):
        raise HTTPException(404, "Фото не найдено.")
    try:
        if path.is_symlink() or not path.is_file():
            raise HTTPException(404, "Фото не найдено.")
        with path.open("rb") as stream:
            return normalize_photo(stream.read(MAX_PHOTO_BYTES + 1))
    except (OSError, MaterialError):
        raise HTTPException(404, "Фото не найдено.") from None


def _private_jpeg(image: bytes) -> Response:
    return Response(
        image,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Cross-Origin-Resource-Policy": "same-origin",
        },
    )


@router.get("/{file_id}/image", response_class=Response)
async def source_image(
    file_id: UUID, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> Response:
    path = await session.scalar(
        select(AudioFile.file_path).where(
            AudioFile.id == file_id, AudioFile.source_kind == "photo", AudioFile.user_id == user.id
        )
    )
    if not path:
        raise HTTPException(404, "Фото не найдено.")
    if not (await material_access(session, settings, user.id)).photos:
        raise HTTPException(403, "Фотографии доступны с тарифа Student.")
    await session.rollback()
    data = await to_thread.run_sync(
        _read_image, Path(path), settings.upload_dir, file_id, limiter=_OCR
    )
    return _private_jpeg(data)


@router.get("/{file_id}/photos/{photo_id}", response_class=Response)
async def photo_image(
    file_id: UUID, photo_id: UUID, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> Response:
    await _audio(session, user.id, file_id)
    if not (await material_access(session, settings, user.id)).photos:
        raise HTTPException(403, "Фотографии доступны с тарифа Student.")
    image = await session.scalar(
        select(MaterialPhoto.image).where(
            MaterialPhoto.id == photo_id, MaterialPhoto.file_id == file_id
        )
    )
    if not image:
        raise HTTPException(404, "Фото не найдено.")
    return _private_jpeg(image)
