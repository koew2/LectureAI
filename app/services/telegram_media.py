"""Telegram cloud downloads with an independent byte bound and no local file paths."""

import asyncio
import re
from io import BytesIO
from pathlib import PureWindowsPath

import httpx
from fastapi import HTTPException
from starlette.datastructures import UploadFile
from telegram import Bot, Message
from telegram.error import BadRequest

from app.services.storage import ALLOWED_EXTENSIONS

_SUFFIX = {
    "audio/ogg": ".ogg",
    "audio/opus": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
}


def _file_info(message: Message, limit: int) -> tuple[str, str]:
    attachment = message.voice or message.audio or message.document
    if not attachment:
        raise HTTPException(415)
    if attachment.file_size and attachment.file_size > limit:
        raise HTTPException(413)
    name = None if message.voice else getattr(attachment, "file_name", None)
    mime = (attachment.mime_type or "").lower().split(";", 1)[0].strip()
    path = PureWindowsPath(name or "")
    suffix = path.suffix.lower() or _SUFFIX.get(mime)
    if suffix in (".oga", ".opus") or (message.voice and not mime):
        suffix = ".ogg"
    if suffix not in ALLOWED_EXTENSIONS:
        raise HTTPException(415)
    # Never use this name for storage. Clean display control characters too.
    stem = "".join(ch for ch in path.stem if ch.isprintable()).strip()[:240]
    if not stem:
        title = "Голосовое" if message.voice else "Лекция"
        stem = f"{title} {message.date:%d.%m.%Y %H-%M}"
    return attachment.file_id, f"{stem}{suffix}"


async def download(
    message: Message, bot: Bot, http: httpx.AsyncClient, limit: int
) -> tuple[UploadFile, int]:
    file_id, name = _file_info(message, limit)
    try:
        remote = await bot.get_file(file_id)
    except BadRequest as exc:
        if "too big" in str(exc).lower():
            raise HTTPException(413) from None
        raise
    if remote.file_size and remote.file_size > limit:
        raise HTTPException(413)
    # python-telegram-bot expands getFile.file_path to the cloud download URL.
    # Do not let untrusted filenames, redirects or a local Bot API read other sources.
    url = remote.file_path
    if not url or not re.fullmatch(r"https://api\.telegram\.org/file/bot[^/?#]+/[^?#]+", url):
        raise HTTPException(503)
    buffer = BytesIO()
    async with (
        asyncio.timeout(90),
        http.stream(
            "GET", url, headers={"Accept-Encoding": "identity"}, follow_redirects=False, timeout=30
        ) as response,
    ):
        response.raise_for_status()
        if response.headers.get("content-encoding", "identity") != "identity":
            raise HTTPException(422)
        async for part in response.aiter_bytes(chunk_size=65536):
            if buffer.tell() + len(part) > limit:
                raise HTTPException(413)
            buffer.write(part)
    size = buffer.tell()
    if not size or (remote.file_size is not None and size != remote.file_size):
        raise HTTPException(422)
    buffer.seek(0)
    return UploadFile(buffer, filename=name, size=size), size
