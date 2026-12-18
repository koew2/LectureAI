"""Subjects, assignments and library filters are scoped to one student."""

from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.main import app
from app.models import AudioFile, Flashcard, LectureStatus, Summary, Transcription
from app.services.rate_limit import RateLimiter
from tests.conftest import register_and_login

SUBJECTS = "/api/v1/subjects"
LECTURES = "/api/v1/lectures"


async def create(client: AsyncClient, headers: dict[str, str], name: str) -> str:
    response = await client.post(SUBJECTS, headers=headers, json={"name": name})
    assert response.status_code == 201
    assert response.json()["lecture_count"] == 0
    return response.json()["id"]


async def upload(client: AsyncClient, headers: dict[str, str], name: str, **fields: str) -> str:
    response = await client.post(
        LECTURES + "/upload", headers=headers, files={"file": (name, b"recording")}, data=fields
    )
    assert response.status_code == 202
    return response.json()["id"]


async def test_subject_names_are_valid_and_unique_per_user(
    client: AsyncClient, auth_headers: dict[str, str]
) -> None:
    assert (await client.get(SUBJECTS)).status_code == 401
    assert (await client.post(SUBJECTS, json={"name": "Курс"})).status_code == 401
    assert (await client.get(SUBJECTS, headers=auth_headers)).json() == []
    for name in ("", "   ", "a" * 81, "unsafe\x00"):
        invalid = await client.post(SUBJECTS, headers=auth_headers, json={"name": name})
        assert invalid.status_code == 422
    first = await create(client, auth_headers, "  История    России  ")
    second = await create(client, auth_headers, "Физика")
    conflict = {"name": "история россии"}
    assert (await client.post(SUBJECTS, headers=auth_headers, json=conflict)).status_code == 409
    path = f"{SUBJECTS}/{second}"
    assert (await client.patch(path, headers=auth_headers, json=conflict)).status_code == 409
    assert (await client.get(SUBJECTS, headers=auth_headers)).json() == [
        {"id": first, "name": "История России", "lecture_count": 0},
        {"id": second, "name": "Физика", "lecture_count": 0},
    ]


async def test_move_existing_lecture_preserves_all_materials(
    client: AsyncClient,
    auth_headers: dict[str, str],
    factory: async_sessionmaker[AsyncSession],
    queue: Mock,
    settings: Settings,
) -> None:
    file_id = await upload(client, auth_headers, "Биология.wav")
    async with factory() as session:
        lecture = await session.get(AudioFile, UUID(file_id))
        assert lecture and lecture.subject_id is None
        lecture.status = LectureStatus.completed
        lecture.duration = 17
        lecture.transcription = Transcription(
            raw_text="Текст", clean_text="Текст", timestamps_json=[]
        )
        lecture.summary = Summary(
            structured_markdown="# Клетка",
            key_points_json=["Строение"],
            flashcards=[Flashcard(question="Вопрос", answer="Ответ")],
        )
        await session.commit()
    path = f"{LECTURES}/{file_id}"
    original = (await client.get(path, headers=auth_headers)).json()
    assert original["subject_id"] is None
    assert original["summary"]["flashcards"][0]["answer"] == "Ответ"
    first = await create(client, auth_headers, "Естествознание")
    second = await create(client, auth_headers, "Курс 2")
    assert (await client.patch(path + "/subject", headers=auth_headers, json={})).status_code == 422
    for folder in (first, second, second, None):
        response = await client.patch(
            path + "/subject", headers=auth_headers, json={"subject_id": folder}
        )
        assert response.status_code == 200 and response.json()["subject_id"] == folder
        if folder == second:
            renamed = await client.patch(
                f"{SUBJECTS}/{second}", headers=auth_headers, json={"name": "Биология"}
            )
            assert renamed.json() == {"id": second, "name": "Биология", "lecture_count": 1}
        result = await client.get(path, headers=auth_headers)
        assert result.json() == {**original, "subject_id": folder}
        subjects = (await client.get(SUBJECTS, headers=auth_headers)).json()
        assert {s["id"]: s["lecture_count"] for s in subjects} == {
            first: int(folder == first),
            second: int(folder == second),
        }
        unassigned = await client.get(LECTURES + "?subject_id=none", headers=auth_headers)
        assert [row["id"] for row in unassigned.json()] == ([file_id] if folder is None else [])
    assert (settings.upload_dir / f"{file_id}.wav").read_bytes() == b"recording"
    queue.assert_called_once()


async def test_upload_and_search_apply_filters_before_pagination(
    client: AsyncClient,
    auth_headers: dict[str, str],
    factory: async_sessionmaker[AsyncSession],
) -> None:
    folder = await create(client, auth_headers, "Математика")
    match = await upload(client, auth_headers, "Алгебра [1].wav", language="ru", subject_id=folder)
    await upload(client, auth_headers, "Алгебра [1].mp3", subject_id=folder)
    await upload(client, auth_headers, "Алгебра 1.wav", subject_id=folder)
    other = await upload(client, auth_headers, "Алгебра [1].wav")
    async with factory() as session:
        for file_id in (match, other):
            lecture = await session.get(AudioFile, UUID(file_id))
            assert lecture
            lecture.status = LectureStatus.completed
        await session.commit()

    async def find(**params: object) -> list[str]:
        response = await client.get(LECTURES, headers=auth_headers, params=params)
        assert response.status_code == 200
        return [item["id"] for item in response.json()]

    assert len(await find()) == 4
    assert len(await find(subject_id=folder)) == 3
    assert await find(subject_id="none") == [other]
    assert len(await find(q=" алгебра [1] ")) == 3
    assert await find(q=".*") == []
    assert await find(subject_id=folder, q="АЛГЕБРА", completed_only=True, limit=1) == [match]
    assert await find(subject_id=folder, completed_only=True, offset=1) == []
    result = (await client.get(f"{LECTURES}/{match}", headers=auth_headers)).json()
    assert result["subject_id"] == folder and result["language"] == "ru"
    assert (await client.get(LECTURES + "?subject_id=bad", headers=auth_headers)).status_code == 422


async def test_cannot_read_or_change_another_students_subjects_and_lectures(
    client: AsyncClient, auth_headers: dict[str, str], settings: Settings, queue: Mock
) -> None:
    folder = await create(client, auth_headers, "История")
    file_id = await upload(client, auth_headers, "Лекция.wav", subject_id=folder)
    tokens = await register_and_login(client, "other@example.com")
    other = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert (await client.get(SUBJECTS, headers=other)).json() == []
    other_folder = await create(client, other, "История")
    renamed = await client.patch(f"{SUBJECTS}/{folder}", headers=other, json={"name": "Другое"})
    assert renamed.status_code == 404
    filtered = await client.get(LECTURES, headers=other, params={"subject_id": folder})
    assert filtered.status_code == 404
    for headers, target in [(other, other_folder), (other, None), (auth_headers, other_folder)]:
        move = await client.patch(
            f"{LECTURES}/{file_id}/subject", headers=headers, json={"subject_id": target}
        )
        assert move.status_code == 404
    for target, expected in ((folder, 404), (str(uuid4()), 404), ("invalid", 422)):
        rejected = await client.post(
            LECTURES + "/upload",
            headers=other,
            files={"file": ("sample.wav", b"sample")},
            data={"subject_id": target},
        )
        assert rejected.status_code == expected
    queue.assert_called_once()
    assert len(list(settings.upload_dir.iterdir())) == 1
    assert (await client.get(SUBJECTS, headers=auth_headers)).json() == [
        {"id": folder, "name": "История", "lecture_count": 1}
    ]


async def test_subject_upload_keeps_multipart_and_guest_boundaries(
    client: AsyncClient, auth_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch, queue: Mock
) -> None:
    monkeypatch.setattr(app.state, "rate_limiter", Mock(spec=RateLimiter), raising=False)
    folder = await create(client, auth_headers, "Химия")
    trial = await client.post(
        "/api/v1/trials/upload",
        headers={"X-EduFlow-Browser": "1"},
        files={"file": ("sample.wav", b"sample")},
        data={"subject_id": folder},
    )
    assert trial.status_code == 422
    for fields in (
        {"subject_id": [folder, folder]},
        {"subject_id": "x" * 37},
        {"unknown": "x", "subject_id": folder},
        {"language": "x" * 5, "subject_id": folder},
    ):
        response = await client.post(
            LECTURES + "/upload",
            headers=auth_headers,
            files={"file": ("sample.wav", b"sample")},
            data=fields,
        )
        assert response.status_code == 400
    queue.assert_not_called()
    for route in ("lectures", "trials"):
        endpoint = app.openapi()["paths"][f"/api/v1/{route}/upload"]["post"]
        schema = endpoint["requestBody"]["content"]["multipart/form-data"]["schema"]
        assert ("subject_id" in schema["properties"]) == (route == "lectures")
