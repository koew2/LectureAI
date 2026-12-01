from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from fastapi import HTTPException, Request
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.types import Message

from app.core.config import Settings
from app.main import app
from app.models import AudioFile, LectureStatus
from app.services.rate_limit import RateLimiter
from app.services.storage import CHUNK_BYTES, UploadTooLarge, bounded_upload_stream
from tests.conftest import register_and_login


@pytest.mark.parametrize("authorized", [False, True])
async def test_rejected_upload_does_not_consume_request_body(
    client: AsyncClient,
    auth_headers: dict[str, str],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    authorized: bool,
) -> None:
    settings.rate_limit_enabled = True
    limiter = Mock(spec=RateLimiter)
    limiter.check = AsyncMock(side_effect=HTTPException(status_code=429, detail="Limit reached"))
    monkeypatch.setattr(app.state, "rate_limiter", limiter, raising=False)
    read_body = False

    async def content() -> AsyncIterator[bytes]:
        nonlocal read_body
        read_body = True
        yield (
            b'--audio\r\nContent-Disposition: form-data; name="file"; filename="sample.wav"'
            b"\r\n\r\nsample bytes\r\n--audio--\r\n"
        )

    response = await client.post(
        "/api/v1/lectures/upload",
        headers={
            **(auth_headers if authorized else {}),
            "Content-Type": "multipart/form-data; boundary=audio",
        },
        content=content(),
    )
    assert response.status_code == (429 if authorized else 401)
    assert not read_body


async def test_stream_limit_counts_bytes_without_content_length(settings: Settings) -> None:
    messages = iter(
        [
            {"type": "http.request", "body": b"x" * CHUNK_BYTES, "more_body": True},
            {"type": "http.request", "body": b"x" * (settings.max_upload_bytes + 1)},
        ]
    )

    async def receive() -> Message:
        return next(messages)

    request = Request({"type": "http", "headers": []}, receive)
    chunks = []
    with pytest.raises(UploadTooLarge):
        async for chunk in bounded_upload_stream(request, settings):
            chunks.append(len(chunk))
    assert chunks == [CHUNK_BYTES]


async def test_quota_counts_failed_audio_and_keeps_other_accounts_separate(
    client: AsyncClient,
    auth_headers: dict[str, str],
    settings: Settings,
    factory: async_sessionmaker[AsyncSession],
    queue: Mock,
) -> None:
    settings.upload_quota_bytes = 12
    upload_url = "/api/v1/lectures/upload"
    first = await client.post(
        upload_url, headers=auth_headers, files={"file": ("sample.wav", b"sample!!")}
    )
    assert first.status_code == 202
    async with factory() as session:
        lecture = await session.get(AudioFile, UUID(first.json()["id"]))
        assert lecture is not None
        lecture.status = LectureStatus.failed
        await session.commit()

    blocked = await client.post(
        upload_url, headers=auth_headers, files={"file": ("next.mp3", b"sample")}
    )
    assert blocked.status_code == 409
    assert len(list(settings.upload_dir.iterdir())) == 1
    assert queue.call_count == 1

    other = await register_and_login(client, "other@example.com")
    accepted = await client.post(
        upload_url,
        headers={"Authorization": f"Bearer {other['access_token']}"},
        files={"file": ("next.mp3", b"sample")},
    )
    assert accepted.status_code == 202
    assert len(list(settings.upload_dir.iterdir())) == 2


async def test_low_disk_space_rejects_upload_before_saving(
    client: AsyncClient,
    auth_headers: dict[str, str],
    settings: Settings,
    factory: async_sessionmaker[AsyncSession],
    queue: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.services.storage.has_upload_space", lambda *_args: False)
    response = await client.post(
        "/api/v1/lectures/upload", headers=auth_headers, files={"file": ("sample.wav", b"sample")}
    )
    assert response.status_code == 507
    assert not list(settings.upload_dir.iterdir())
    queue.assert_not_called()
    async with factory() as session:
        assert await session.scalar(select(AudioFile)) is None


def test_upload_remains_documented_as_a_required_multipart_file() -> None:
    request_body = app.openapi()["paths"]["/api/v1/lectures/upload"]["post"]["requestBody"]
    assert request_body["required"]
    schema = request_body["content"]["multipart/form-data"]["schema"]
    assert schema["required"] == ["file"]
    assert schema["properties"]["file"] == {"type": "string", "format": "binary"}
