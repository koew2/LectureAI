import asyncio
import json
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from httpx import AsyncClient
from openai import AsyncOpenAI
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db import get_session
from app.main import app
from app.models import AudioFile, LectureStatus, Quiz, QuizAttempt, Summary, Transcription, User
from app.services.ai import AIService, AITruncated, AIUnavailable
from app.services.quizzes import QuizContent
from tests.conftest import register_and_login
from tests.test_postgres import postgres_factory as postgres_factory

TEXT = "Земля вращается вокруг своей оси за сутки, а вокруг Солнца за год."
QUESTIONS = [
    {
        "question": "Сколько длится оборот Земли вокруг оси?",
        "options": ["Год", "Сутки", "Месяц"],
        "correct_index": 1,
        "explanation": "Земля делает оборот вокруг своей оси за сутки.",
        "recommendation": "Повторите, что такое осевое вращение.",
    },
    {
        "question": "Вокруг чего Земля совершает оборот за год?",
        "options": ["Солнца", "Луны"],
        "correct_index": 0,
        "explanation": "Год соответствует обороту вокруг Солнца.",
        "recommendation": "Сравните движение Земли по орбите и вращение вокруг оси.",
    },
]
OUTPUT = json.dumps({"questions": QUESTIONS})


async def existing_lecture(factory: async_sessionmaker[AsyncSession]) -> str:
    async with factory() as session:
        user_id = await session.scalar(select(User.id).where(User.email == "student@example.com"))
        assert user_id is not None
        lecture = AudioFile(
            user_id=user_id,
            file_path="old.wav",
            status=LectureStatus.completed,
            detected_language="ru",
            transcription=Transcription(raw_text=TEXT, clean_text=TEXT, timestamps_json=[]),
            summary=Summary(structured_markdown=TEXT, key_points_json=[TEXT]),
        )
        session.add(lecture)
        await session.commit()
        return f"/api/v1/lectures/{lecture.id}/quiz"


@pytest.fixture
async def path(factory: async_sessionmaker[AsyncSession], tokens: dict[str, str]) -> str:
    return await existing_lecture(factory)


@pytest.fixture
def completion(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(return_value=OUTPUT)
    monkeypatch.setattr(AIService, "_completion", mock)
    return mock


async def test_quiz_is_created_once_and_graded_by_server(
    client: AsyncClient,
    auth_headers: dict[str, str],
    path: str,
    completion: AsyncMock,
) -> None:
    initial = await client.get(path, headers=auth_headers)
    assert initial.json() is None
    assert initial.headers["Cache-Control"] == "private, no-store"
    completion.assert_not_awaited()
    quiz = (await client.post(path, headers=auth_headers)).json()
    assert quiz["attempts"] == [] and quiz["latest"] is None
    assert quiz["questions"] == [
        {"question": q["question"], "options": q["options"]} for q in QUESTIONS
    ]
    assert (await client.post(path, headers=auth_headers)).json() == quiz
    assert (await client.get(path, headers=auth_headers)).json() == quiz
    completion.assert_awaited_once()
    prompt, context = completion.await_args.args
    assert "по-русски" in prompt
    assert json.loads(context) == {"transcript": TEXT, "key_points": TEXT}
    assert completion.await_args.kwargs["schema"] is QuizContent

    url = f"{path}/attempts"
    body = {"quiz_id": quiz["id"], "attempt_id": str(uuid4()), "answers": [1, 1]}
    first = (await client.post(url, headers=auth_headers, json=body)).json()
    assert first["id"] == body["attempt_id"]
    assert first["correct_count"] == 1 and first["total_count"] == 2 and first["score"] == 50
    assert first["review"] == [{**q, "selected_index": 1} for q in QUESTIONS]
    assert (await client.post(url, headers=auth_headers, json=body)).json() == first
    body["answers"] = [1, 0]
    assert (await client.post(url, headers=auth_headers, json=body)).status_code == 409
    body["attempt_id"] = str(uuid4())
    second = (await client.post(url, headers=auth_headers, json=body)).json()
    assert second["score"] == 100
    reloaded = (await client.get(path, headers=auth_headers)).json()
    assert reloaded["latest"] == second
    assert [a["id"] for a in reloaded["attempts"]] == [second["id"], first["id"]]
    assert (await client.get(f"{url}/{first['id']}", headers=auth_headers)).json() == first
    assert (await client.get(f"{url}/{uuid4()}", headers=auth_headers)).status_code == 404
    completion.assert_awaited_once()


async def test_quiz_rejects_bad_answers_and_isolates_accounts(
    client: AsyncClient,
    auth_headers: dict[str, str],
    path: str,
    completion: AsyncMock,
) -> None:
    assert (await client.get(path)).status_code == 401
    assert (await client.post(path)).status_code == 401
    quiz = (await client.post(path, headers=auth_headers)).json()
    url = f"{path}/attempts"
    body = {"quiz_id": quiz["id"], "attempt_id": str(uuid4()), "answers": [1, 0]}
    for data in (
        {"answers": []},
        {"answers": [1]},
        {"answers": [1, 0, 0]},
        {"answers": [0, 2]},
        {"answers": [-1, 1]},
        {"answers": [True, 1]},
        {"answers": ["0", 1]},
        {"score": 100},
    ):
        response = await client.post(url, headers=auth_headers, json={**body, **data})
        assert response.status_code == 422
    assert (await client.get(path, headers=auth_headers)).json()["attempts"] == []
    assert (await client.post(url, headers=auth_headers, json=body)).status_code == 200
    other = await register_and_login(client, "other@example.com")
    headers = {"Authorization": f"Bearer {other['access_token']}"}
    assert (await client.get(path, headers=headers)).status_code == 404
    assert (await client.post(path, headers=headers)).status_code == 404
    assert (await client.post(url, headers=headers, json=body)).status_code == 404
    assert (await client.get(f"{url}/{body['attempt_id']}", headers=headers)).status_code == 404
    completion.assert_awaited_once()


async def test_quiz_retry_after_ai_failure_or_bad_payload(
    client: AsyncClient,
    auth_headers: dict[str, str],
    path: str,
    completion: AsyncMock,
    factory: async_sessionmaker[AsyncSession],
) -> None:
    completion.side_effect = [
        AIUnavailable("secret-provider-error"),
        "{}",
        "bad json",
        AITruncated(),
        OUTPUT,
    ]
    for _ in range(2):
        response = await client.post(path, headers=auth_headers)
        assert response.status_code == 503 and "secret-provider-error" not in response.text
        assert (await client.get(path, headers=auth_headers)).json() is None
    assert (await client.post(path, headers=auth_headers)).status_code == 200
    assert completion.await_count == 5
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(Quiz)) == 1
        assert await session.scalar(select(func.count()).select_from(QuizAttempt)) == 0
        assert await session.scalar(select(AudioFile.status)) == LectureStatus.completed


async def test_changed_materials_reject_stale_generation_and_attempt(
    client: AsyncClient,
    auth_headers: dict[str, str],
    path: str,
    completion: AsyncMock,
    factory: async_sessionmaker[AsyncSession],
) -> None:
    async def replace_summary(*args: object, **kwargs: object) -> str:
        async with factory() as session:
            summary = await session.scalar(select(Summary))
            assert summary is not None
            summary.id = uuid4()
            await session.commit()
        return OUTPUT

    completion.side_effect = replace_summary
    assert (await client.post(path, headers=auth_headers)).status_code == 409
    assert (await client.get(path, headers=auth_headers)).json() is None
    completion.side_effect = None
    quiz = (await client.post(path, headers=auth_headers)).json()
    body = {"quiz_id": quiz["id"], "attempt_id": str(uuid4()), "answers": [1, 1]}
    url = f"{path}/attempts"
    assert (await client.post(url, headers=auth_headers, json=body)).status_code == 200
    await replace_summary()
    assert (await client.get(path, headers=auth_headers)).json() is None
    assert (await client.post(url, headers=auth_headers, json=body)).status_code == 409
    assert (await client.post(path, headers=auth_headers)).json()["attempts"] == []
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(QuizAttempt)) == 1
        lecture = await session.scalar(select(AudioFile))
        assert lecture is not None
        lecture.status = LectureStatus.processing
        await session.commit()
    assert (await client.get(path, headers=auth_headers)).status_code == 409
    assert (await client.post(path, headers=auth_headers)).status_code == 409
    assert (await client.post(url, headers=auth_headers, json=body)).status_code == 409


@pytest.mark.parametrize(
    "change",
    [
        {"question": ""},
        {"question": QUESTIONS[1]["question"]},
        {"explanation": "\x00"},
        {"recommendation": "   "},
        {"options": ["один", " Один. "]},
        {"options": ["один", "  "]},
        {"options": ["один"]},
        {"correct_index": 3},
        {"correct_index": True},
    ],
)
def test_quiz_validation_rejects_unusable_content(change: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        QuizContent.model_validate({"questions": [{**QUESTIONS[0], **change}, QUESTIONS[1]]})


async def test_quiz_uses_its_own_openrouter_schema_and_includes_end_of_long_lecture(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.ai_provider = "openrouter"
    service = AIService(settings)

    def openrouter(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        schema = payload["response_format"]["json_schema"]
        assert schema["strict"] and schema["schema"] == QuizContent.model_json_schema()
        assert payload["provider"] == {"require_parameters": True}
        assert TEXT in json.loads(payload["messages"][-1]["content"])["transcript"]
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": OUTPUT}}]}
        )

    client = AsyncOpenAI(
        api_key="test-key",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(openrouter)),
    )
    monkeypatch.setattr(service, "_client", lambda: client)
    quiz = await service.generate_quiz("Начало. " * 6000 + TEXT, [], language="ru")
    assert quiz.grade([1, 0]) == (2, 100)


@pytest.mark.postgres
async def test_concurrent_quiz_generation_and_submission(
    client: AsyncClient,
    postgres_factory: async_sessionmaker[AsyncSession],
    completion: AsyncMock,
) -> None:
    async def session_override() -> AsyncIterator[AsyncSession]:
        async with postgres_factory() as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    tokens = await register_and_login(client)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    path = await existing_lecture(postgres_factory)
    responses = await asyncio.gather(*(client.post(path, headers=headers) for _ in range(2)))
    assert responses[0].json() == responses[1].json()
    completion.assert_awaited_once()
    body = {"quiz_id": responses[0].json()["id"], "attempt_id": str(uuid4()), "answers": [1, 1]}
    submitted = await asyncio.gather(
        *(client.post(f"{path}/attempts", headers=headers, json=body) for _ in range(2))
    )
    assert all(r.status_code == 200 for r in submitted)
    assert submitted[0].json() == submitted[1].json()
    assert len((await client.get(path, headers=headers)).json()["attempts"]) == 1
