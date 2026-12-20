from pathlib import Path
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import BROWSER_COOKIE
from app.core.config import Settings
from app.models import AudioFile, LectureStatus, Summary, Transcription
from app.services.anchors import match_points
from tests.conftest import register_and_login


async def upload(client: AsyncClient, auth_headers: dict[str, str], extension: str = "wav") -> str:
    response = await client.post(
        "/api/v1/lectures/upload",
        headers=auth_headers,
        files={"file": (f"Private recording.{extension}", b"0123456789")},
    )
    assert response.status_code == 202, response.text
    return f"/api/v1/lectures/{response.json()['id']}"


@pytest.mark.parametrize(
    "extension,mime", [("wav", "audio/wav"), ("m4a", "audio/mp4"), ("mp3", "audio/mpeg")]
)
async def test_seek_private_audio(
    client: AsyncClient, auth_headers: dict[str, str], extension: str, mime: str
) -> None:
    url = await upload(client, auth_headers, extension) + "/audio"
    metadata = await client.head(url, headers=auth_headers)
    assert metadata.status_code == 200 and not metadata.content
    assert metadata.headers["content-length"] == "10"
    assert metadata.headers["content-type"] == mime
    assert metadata.headers["cache-control"] == "private, no-store"
    assert metadata.headers["cross-origin-resource-policy"] == "same-origin"
    assert metadata.headers["x-content-type-options"] == "nosniff"
    assert "private recording" not in str(metadata.headers).lower()
    full = await client.get(url, headers=auth_headers)
    assert full.content == b"0123456789" and full.headers["accept-ranges"] == "bytes"
    for ranges, expected in (("2-4", b"234"), ("7-", b"789"), ("-4", b"6789")):
        part = await client.get(url, headers={**auth_headers, "Range": f"bytes={ranges}"})
        assert part.status_code == 206 and part.content == expected
        assert part.headers["content-range"].endswith("/10")
        assert part.headers["cache-control"] == "private, no-store"
    for ranges in ("40-", "1-4,6-8"):
        invalid = await client.get(url, headers={**auth_headers, "Range": f"bytes={ranges}"})
        assert invalid.status_code == 416


async def test_native_player_validates_live_owner_on_every_seek(
    client: AsyncClient, auth_headers: dict[str, str]
) -> None:
    url = await upload(client, auth_headers) + "/audio"
    assert (await client.get(url)).status_code == 401
    other = await register_and_login(client, "other@example.com")
    other_headers = {"Authorization": f"Bearer {other['access_token']}"}
    assert (await client.get(url, headers=other_headers)).status_code == 404
    browser = {"X-EduFlow-Browser": "1"}
    login = await client.post(
        "/api/v1/auth/login",
        headers=browser,
        data={"username": "student@example.com", "password": "StrongPassword123!"},
    )
    assert login.status_code == 200
    cookie = client.cookies[BROWSER_COOKIE]
    seek = {"Range": "bytes=3-", "Sec-Fetch-Site": "same-origin"}
    assert (await client.get(url, headers=seek)).content == b"3456789"
    assert (await client.get(url, headers=other_headers)).status_code == 404
    assert (await client.get(url, headers={"Authorization": "Bearer invalid"})).status_code == 401
    assert (await client.get(url, headers={"Sec-Fetch-Site": "same-site"})).status_code == 403
    assert (await client.post("/api/v1/auth/logout", headers=browser)).status_code == 204
    client.cookies.set(BROWSER_COOKIE, cookie)
    assert (await client.get(url, headers=seek)).status_code == 401


async def test_no_access_to_stale_foreign_or_non_media_paths(
    client: AsyncClient,
    auth_headers: dict[str, str],
    settings: Settings,
    factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    path = await upload(client, auth_headers)
    file_id = UUID(path.split("/")[-1])
    for unexpected in (
        tmp_path / f"{file_id}.wav",
        settings.upload_dir / f"{uuid4()}.wav",
        settings.upload_dir / f"{file_id}.html",
        settings.upload_dir / f"{file_id}.mp3",
    ):
        if unexpected.suffix != ".mp3":
            unexpected.write_bytes(b"other file")
        async with factory() as session:
            lecture = await session.get(AudioFile, file_id)
            assert lecture
            lecture.file_path = str(unexpected)
            await session.commit()
        response = await client.get(f"{path}/audio", headers=auth_headers)
        assert response.status_code == 404
        assert str(tmp_path) not in response.text and "other file" not in response.text


def test_link_only_real_continuous_spoken_phrases() -> None:
    cues = [
        {"start": 2.5, "end": 4.0, "text": "Итак, вращение Земли"},
        {"start": 4.2, "end": 6.0, "text": "определяет смену дня и ночи."},
        {"text": "Ложная метка", "start": -1, "end": 6.2},
        {"text": "Нет конца", "start": 6.3},
        {"text": "Оборот вокруг Солнца занимает 365 дней.", "start": 7, "end": 12},
        {"text": "Световой год — единица длины.", "start": 82, "end": 88},
        {"text": "Растения, ну, поглощают свет.", "start": 89, "end": 94},
    ]
    points = [
        "Вращение Земли определяет смену дня и ночи.",
        "Определяет смену дня и ночи!",
        "Ложная метка",
        "Нет конца",
        "Оборот вокруг Солнца занимает 367 дней.",
        "Оборот вокруг Солнца НЕ занимает 365 дней.",
        "365 дней. Световой год",
        "СВЕТОВОЙ ГОД — единица длины",
        "Растения поглощают свет.",
        "Единица времени и расстояния.",
    ]
    assert match_points(points, cues) == [0, 1, None, None, None, None, None, 5, 6, None]
    assert match_points(points, []) == [None] * len(points)


async def test_old_summaries_only_link_after_successful_transcription(
    client: AsyncClient,
    auth_headers: dict[str, str],
    factory: async_sessionmaker[AsyncSession],
) -> None:
    path = await upload(client, auth_headers)
    file_id = UUID(path.split("/")[-1])
    text = "Земля вращается вокруг своей оси."
    async with factory() as session:
        lecture = await session.get(AudioFile, file_id)
        assert lecture
        session.add(
            Transcription(
                file_id=file_id,
                raw_text=text,
                clean_text=text,
                timestamps_json=[{"text": text, "start": 5.2, "end": 8.3}],
            )
        )
        session.add(
            Summary(
                file_id=file_id, structured_markdown=text, key_points_json=[text, "Другой текст"]
            )
        )
        lecture.status = LectureStatus.needs_review
        await session.commit()
        previous = await client.get(path, headers=auth_headers)
        assert previous.json()["point_segments"] == []
        lecture.status = LectureStatus.completed
        await session.commit()
    current = await client.get(path, headers=auth_headers)
    assert current.json()["point_segments"] == [0, None]
