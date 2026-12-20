"""Bounded streaming uploads using server-generated file names."""

import logging
import shutil
import tempfile
from collections.abc import AsyncGenerator, AsyncIterator, Iterable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from uuid import UUID

import aiofiles
from anyio import CancelScope
from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from python_multipart.exceptions import MultipartParseError
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from app.core.config import Settings

ALLOWED_EXTENSIONS = {".mp3", ".wav", ".m4a", ".ogg"}
CHUNK_BYTES = 1024 * 1024
MAX_MULTIPART_HEADERS = 32 * 1024
logger = logging.getLogger(__name__)


class UploadTooLarge(MultiPartException):
    """Abort parsing and let the multipart parser close its temporary files."""


class UploadDiskFull(MultiPartException):
    """Insufficient free space on the multipart temporary filesystem."""


class AudioMultipartParser(MultiPartParser):
    def __init__(self, request: Request, stream: AsyncGenerator[bytes, None], limit: int):
        super().__init__(request.headers, stream, max_files=1, max_fields=2)
        self.audio_limit = limit
        self.audio_bytes = 0
        self.header_bytes = 0

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self._current_part.file is not None:
            self.audio_bytes += end - start
            if self.audio_bytes > self.audio_limit:
                raise UploadTooLarge("Audio file is too large")
        else:
            limit = 36 if self._current_part.field_name == "subject_id" else 4
            if len(self._current_part.data) + end - start > limit:
                raise MultiPartException("Invalid upload field")
        super().on_part_data(data, start, end)

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._count_header_bytes(end - start)
        super().on_header_field(data, start, end)

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._count_header_bytes(end - start)
        super().on_header_value(data, start, end)

    def _count_header_bytes(self, length: int) -> None:
        self.header_bytes += length
        if self.header_bytes > MAX_MULTIPART_HEADERS:
            raise UploadTooLarge("Multipart headers are too large")

    async def parse(self) -> FormData:
        try:
            return await super().parse()
        except BaseException:
            # Older Starlette releases only close files for MultiPartException.
            for temporary_file in self._files_to_close_on_error:
                with suppress(OSError):
                    temporary_file.close()
            raise


def has_upload_space(directory: Path, incoming_bytes: int, reserve: int) -> bool:
    return shutil.disk_usage(directory).free >= reserve + incoming_bytes


async def bounded_upload_stream(
    request: Request, settings: Settings
) -> AsyncGenerator[bytes, None]:
    # Allow for multipart framing while bounding actual bytes, including chunked requests.
    limit = settings.max_upload_bytes + CHUNK_BYTES
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_size = int(content_length)
            if declared_size < 0:
                raise ValueError
        except ValueError:
            raise MultiPartException("Invalid Content-Length") from None
        if declared_size > limit:
            raise UploadTooLarge("Upload request is too large")

    received = 0
    temporary_directory = Path(tempfile.gettempdir())
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            received += len(chunk)
            if received > limit:
                raise UploadTooLarge("Upload request is too large")
            # The parser switches an upload from memory to a temporary file at 1 MiB.
            if received > CHUNK_BYTES and not await run_in_threadpool(
                has_upload_space,
                temporary_directory,
                len(chunk) + CHUNK_BYTES,
                settings.upload_min_free_bytes,
            ):
                raise UploadDiskFull("Insufficient temporary storage")
            yield chunk
    except ClientDisconnect:
        raise MultiPartException("Upload interrupted") from None


@asynccontextmanager
async def open_audio_upload(
    request: Request, settings: Settings
) -> AsyncIterator[tuple[UploadFile, int, str | None, UUID | None]]:
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "multipart/form-data":
        raise HTTPException(status_code=422, detail="Choose an audio file")
    parser = AudioMultipartParser(
        request, bounded_upload_stream(request, settings), settings.max_upload_bytes
    )
    try:
        form = await parser.parse()
    except UploadTooLarge:
        raise HTTPException(status_code=413, detail="Audio upload is too large") from None
    except UploadDiskFull:
        raise HTTPException(status_code=507, detail="Audio storage is temporarily full") from None
    except (MultiPartException, MultipartParseError):
        raise HTTPException(status_code=400, detail="Invalid audio upload form") from None

    try:
        file = form.get("file")
        if not isinstance(file, UploadFile) or file.size is None:
            raise HTTPException(status_code=422, detail="Choose an audio file")
        language = form.get("language")
        subject = form.get("subject_id")
        if len(form.multi_items()) != 1 + (language is not None) + (subject is not None):
            raise HTTPException(status_code=400, detail="Invalid audio upload form")
        if language is not None and not isinstance(language, str):
            raise HTTPException(status_code=422, detail="Invalid transcription language")
        if subject is not None and not isinstance(subject, str):
            raise HTTPException(status_code=422, detail="Invalid subject ID")
        try:
            subject_id = UUID(subject) if subject is not None else None
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid subject ID") from None
        yield file, file.size, language, subject_id
    finally:
        with CancelScope(shield=True):
            await form.close()


def _check_account_upload_quota(
    existing_paths: Iterable[str], incoming_bytes: int, quota_bytes: int
) -> None:
    total = incoming_bytes
    for existing_path in existing_paths:
        try:
            total += Path(existing_path).stat().st_size
        except FileNotFoundError:
            continue
        if total > quota_bytes:
            break
    if total > quota_bytes:
        raise HTTPException(status_code=409, detail="Account audio storage quota exceeded")


async def check_account_upload_quota(
    existing_paths: Iterable[str], incoming_bytes: int, quota_bytes: int
) -> None:
    await run_in_threadpool(
        _check_account_upload_quota, existing_paths, incoming_bytes, quota_bytes
    )


async def discard_upload(path: Path, file_id: UUID) -> None:
    with CancelScope(shield=True):
        try:
            await run_in_threadpool(path.unlink, missing_ok=True)
        except OSError as cleanup_error:
            logger.warning(
                "Could not clean up upload %s (%s)", file_id, type(cleanup_error).__name__
            )


async def save_upload(
    upload: UploadFile, file_id: UUID, settings: Settings, *, formats: set[str] | None = None
) -> Path:
    created_file: Path | None = None
    try:
        extension = Path(upload.filename or "").suffix.lower()
        if formats is not None and extension not in formats:
            raise HTTPException(415, "Неподдерживаемый тип материала")
        if formats is None and extension not in ALLOWED_EXTENSIONS:
            raise HTTPException(status_code=415, detail="Allowed formats: mp3, wav, m4a, ogg")
        directory = settings.upload_dir.resolve()
        await run_in_threadpool(directory.mkdir, parents=True, exist_ok=True)
        if not await run_in_threadpool(
            has_upload_space, directory, upload.size or 0, settings.upload_min_free_bytes
        ):
            raise HTTPException(status_code=507, detail="Audio storage is temporarily full")
        destination = directory / f"{file_id}{extension}"
        size = 0
        async with aiofiles.open(destination, "xb") as output:
            created_file = destination
            while chunk := await upload.read(CHUNK_BYTES):
                size += len(chunk)
                if size > settings.max_upload_bytes:
                    raise HTTPException(status_code=413, detail="Audio file is too large")
                if not await run_in_threadpool(
                    has_upload_space, directory, len(chunk), settings.upload_min_free_bytes
                ):
                    raise HTTPException(status_code=507, detail="Audio storage is temporarily full")
                await output.write(chunk)
        if size == 0:
            raise HTTPException(400, "Файл пуст" if formats else "Audio file is empty")
    except BaseException as exc:
        if created_file is not None:
            await discard_upload(created_file, file_id)
        if isinstance(exc, OSError):
            logger.warning("Could not store upload %s (%s)", file_id, type(exc).__name__)
            raise HTTPException(status_code=503, detail="Unable to store audio file") from None
        raise
    finally:
        with CancelScope(shield=True):
            try:
                await upload.close()
            except OSError:
                # The form also owns this temporary resource and closes it on exit.
                logger.warning("Could not close the temporary file for upload %s", file_id)
    return destination
