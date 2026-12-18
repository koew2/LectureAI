"""Temporary uploads have separate capabilities, bounded audio, and one-way ownership."""

import os
import shutil
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.trials import COOKIE
from app.core.config import Settings
from app.main import app
from app.models import AudioFile, Flashcard, LectureStatus, Summary, Transcription
from app.services.ai import AIService
from app.services.processing import process_lecture
from app.services.rate_limit import RateLimiter
from app.services.transcription import (
    SAMPLE_RATE,
    FasterWhisperTranscriber,
    InvalidAudio,
    Transcript,
)
from app.services.trials import TRIAL_LIFETIME, expire_trials, incoming_directory, preview_path
from tests.conftest import register_and_login
from tests.test_processing import study_notes

BROWSER = {"X-EduFlow-Browser": "1"}
TRIALS = "/api/v1/trials"
LECTURES = "/api/v1/lectures"
Factory = async_sessionmaker[AsyncSession]


@pytest.fixture(autouse=True)
def limiter(monkeypatch: pytest.MonkeyPatch) -> Mock:
    limiter = Mock(spec=RateLimiter)
    monkeypatch.setattr(app.state, "rate_limiter", limiter, raising=False)
    return limiter


async def upload(client: AsyncClient, filename: str = "Запись.m4a") -> UUID:
    response = await client.post(
        TRIALS + "/upload", headers=BROWSER, files={"file": (filename, b"private recording")}
    )
    assert response.status_code == 202
    cookie = response.headers["set-cookie"]
    assert COOKIE in cookie and "HttpOnly" in cookie and "SameSite=strict" in cookie
    assert "Max-Age=86400" in cookie and f"Path={TRIALS}/{response.json()['id']}" in cookie
    return UUID(response.json()["id"])


@pytest.fixture
async def ready(
    client: AsyncClient,
    settings: Settings,
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> UUID:
    file_id = await upload(client)
    source = incoming_directory(settings) / f"{file_id}.m4a"
    assert source.read_bytes() == b"private recording"
    assert (await client.get(f"{TRIALS}/{file_id}/audio")).status_code == 404
    decode = Mock(return_value=(801.0, b"\x01\x00" * SAMPLE_RATE))
    monkeypatch.setattr(FasterWhisperTranscriber, "decode_preview", decode)
    transcriber = Mock()
    transcriber.transcribe.return_value = Transcript(
        "A useful fact", 1, [{"text": "A useful fact", "start": 0.1, "end": 0.96}]
    )
    ai = Mock(spec=AIService)
    ai.generate_notes = AsyncMock(return_value=study_notes())
    settings.smtp_host = "smtp.example.com"
    settings.smtp_from = "test@example.com"
    send = Mock()
    monkeypatch.setattr("app.services.mail._send_email", send)
    await process_lecture(file_id, factory, transcriber, ai, settings)
    send.assert_not_called()
    decode.assert_called_once_with(source)
    assert not source.exists()
    transcriber.transcribe.assert_called_once_with(preview_path(settings, file_id), language="auto")
    return file_id


async def test_trial_requires_cookie_until_single_authenticated_claim(
    ready: UUID, client: AsyncClient, auth_headers: dict[str, str], factory: Factory
) -> None:
    url, owned = f"{TRIALS}/{ready}", f"{LECTURES}/{ready}"
    response = await client.get(url)
    assert response.headers["cache-control"] == "private, no-store"
    data = response.json()
    assert data["status"] == "completed" and data["point_segments"] == [0]
    assert data["duration"] == 1 and data["original_duration"] == 801
    assert data["summary"]["flashcards"][0]["question"] == "What?"
    assert "file_path" not in data and "trial_digest" not in data and "user_id" not in data
    cookie = client.cookies[COOKIE]
    assert cookie not in response.text
    async with factory() as session:
        lecture = await session.get(AudioFile, ready)
        assert lecture and lecture.trial_digest and lecture.trial_digest != cookie
        assert lecture.user_id is None and lecture.trial_expires_at
        ttl = lecture.trial_expires_at.replace(tzinfo=UTC) - datetime.now(UTC)
        assert TRIAL_LIFETIME - timedelta(minutes=1) < ttl <= TRIAL_LIFETIME
    for suffix in ("", "/audio", "/summary.pdf"):
        assert (await client.get(url + suffix, headers={"Cookie": ""})).status_code == 404
        assert (await client.get(owned + suffix, headers=auth_headers)).status_code == 404
    part = await client.get(url + "/audio", headers={"Range": "bytes=0-3"})
    assert part.status_code == 206 and part.content == b"RIFF"
    assert (await client.get(LECTURES, headers=auth_headers)).json() == []
    headers = {**auth_headers, **BROWSER}
    assert (await client.post(url + "/claim", headers=BROWSER)).status_code == 401
    assert (await client.post(url + "/claim", headers=auth_headers)).status_code == 403
    wrong = {**headers, "Cookie": f"{COOKIE}=wrong"}
    assert (await client.post(url + "/claim", headers=wrong)).status_code == 404
    assert (await client.post(url + "/claim", headers=headers)).status_code == 200
    replay = {**headers, "Cookie": f"{COOKIE}={cookie}"}
    assert (await client.post(url + "/claim", headers=replay)).status_code == 404
    assert (await client.get(url + "/audio", headers=replay)).status_code == 404
    saved = (await client.get(owned, headers=headers)).json()
    assert saved["summary"] == data["summary"] and "trial_expires_at" not in saved
    assert (await client.get(owned + "/audio", headers=headers)).content.startswith(b"RIFF")
    other = await register_and_login(client, "other@example.com")
    outsider = {"Authorization": f"Bearer {other['access_token']}"}
    assert (await client.get(owned, headers=outsider)).status_code == 404


async def test_over_quota_claim_preserves_preview(
    ready: UUID, client: AsyncClient, settings: Settings, auth_headers: dict[str, str]
) -> None:
    url = f"{TRIALS}/{ready}"
    settings.upload_quota_bytes = 12
    response = await client.post(url + "/claim", headers={**auth_headers, **BROWSER})
    assert response.status_code == 409
    assert (await client.get(url)).status_code == 200
    assert (await client.get(LECTURES, headers=auth_headers)).json() == []


async def test_expiry_blocks_reads_before_sweep_and_removes_only_trial_files(
    ready: UUID,
    client: AsyncClient,
    settings: Settings,
    factory: Factory,
    auth_headers: dict[str, str],
) -> None:
    url = f"{TRIALS}/{ready}"
    keep = await upload(client, "Other.mp3")
    directory = incoming_directory(settings)
    stale = directory / f"{uuid4()}.wav"
    stale.write_bytes(b"interrupted upload")
    os.utime(stale, (1, 1))
    other_file = settings.upload_dir / "untouched.wav"
    other_file.write_bytes(b"safe")
    async with factory() as session:
        lecture = await session.get(AudioFile, ready)
        assert lecture
        lecture.trial_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    assert (await client.get(url)).status_code == 404
    assert (await client.get(url + "/audio")).status_code == 404
    assert (
        await client.post(url + "/claim", headers={**auth_headers, **BROWSER})
    ).status_code == 404
    await expire_trials(factory, settings)
    assert not preview_path(settings, ready).exists() and not stale.exists()
    assert other_file.read_bytes() == b"safe"
    assert (directory / f"{keep}.mp3").is_file()
    async with factory() as session:
        assert await session.get(AudioFile, ready) is None
        for model in (Transcription, Summary, Flashcard):
            assert await session.scalar(select(model)) is None


async def test_bad_audio_is_not_published_or_accepted_for_claim(
    client: AsyncClient,
    settings: Settings,
    factory: Factory,
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file_id = await upload(client)
    url = f"{TRIALS}/{file_id}"
    headers = {**BROWSER, **auth_headers}
    assert (await client.post(url + "/claim", headers=headers)).status_code == 409
    bad = Mock(side_effect=InvalidAudio("Unable to decode the audio file"))
    monkeypatch.setattr(FasterWhisperTranscriber, "decode_preview", bad)
    ai, transcriber = Mock(), Mock()
    with pytest.raises(InvalidAudio):
        await process_lecture(file_id, factory, transcriber, ai, settings)
    assert (await client.get(url)).json()["status"] == "failed"
    assert (await client.get(url + "/audio")).status_code == 404
    assert (await client.post(url + "/retry", headers=BROWSER, json={})).status_code == 409
    assert not list(incoming_directory(settings).iterdir())
    ai.generate_notes.assert_not_called()
    transcriber.transcribe.assert_not_called()


async def test_public_limits_apply_before_upload_even_without_account_limits(
    client: AsyncClient, settings: Settings, limiter: Mock, queue: Mock
) -> None:
    files = {"file": ("sample.wav", b"sample")}
    assert (await client.post(TRIALS + "/upload", files=files)).status_code == 403
    limiter.check.side_effect = HTTPException(429, "Too many requests")
    result = await client.post(
        TRIALS + "/upload", files=files, headers={**BROWSER, "X-Forwarded-For": "203.0.113.1"}
    )
    assert result.status_code == 429
    limiter.check.assert_awaited_once_with(
        "trial", "127.0.0.1", settings.trial_uploads_per_hour, 3600
    )
    queue.assert_not_called()
    assert not settings.upload_dir.exists()
    limiter.check.side_effect = None
    settings.trial_max_active = 1
    await upload(client)
    limiter.check.assert_awaited_with("trial-global", "all", settings.trial_global_per_hour, 3600)
    assert (await client.post(TRIALS + "/upload", files=files, headers=BROWSER)).status_code == 503
    assert queue.call_count == 1


async def test_retry_uses_the_prepared_clip(
    ready: UUID, client: AsyncClient, factory: Factory, settings: Settings
) -> None:
    url = f"{TRIALS}/{ready}/retry"
    assert (await client.post(url, json={"language": "en"}, headers=BROWSER)).status_code == 202
    async with factory() as session:
        lecture = await session.get(AudioFile, ready)
        assert lecture and lecture.status == LectureStatus.pending
        assert lecture.file_path == str(preview_path(settings, ready))
        assert lecture.requested_language == "en" and lecture.user_id is None


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs FFmpeg")
@pytest.mark.parametrize("seconds", [1, 301])
def test_decode_real_preview_bounds_pcm_samples(
    tmp_path: Path, settings: Settings, seconds: int
) -> None:
    source = tmp_path / "input.wav"
    with wave.open(str(source), "wb") as target:
        target.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        target.writeframes(b"\x01\x00" * (min(300, seconds) * SAMPLE_RATE))
        if seconds > 300:
            target.writeframes(b"\x7f\x7f" * SAMPLE_RATE)
    original, samples = FasterWhisperTranscriber(settings).decode_preview(source)
    assert original == seconds
    assert samples == b"\x01\x00" * (min(300, seconds) * SAMPLE_RATE)
