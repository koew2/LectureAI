"""Student exam API, worker recovery, real progress and bounded AI requests."""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.billing_models import SandboxAccount
from app.core.config import Settings
from app.db import get_session
from app.exam_models import Exam, ExamAttempt
from app.main import app
from app.models import (
    AudioFile,
    Flashcard,
    LectureStatus,
    Quiz,
    QuizAttempt,
    Subject,
    Summary,
    Transcription,
    User,
)
from app.recovery import recover_exams
from app.services.ai import AIService, AITruncated, AIUnavailable
from app.services.billing import activate_plan
from app.services.exam_jobs import process_exam
from app.services.exam_materials import ExamAI, ExamSection, Topic, study_plan
from app.services.quizzes import QuizContent
from tests.conftest import register_and_login
from tests.test_postgres import postgres_factory as postgres_factory

Factory = async_sessionmaker[AsyncSession]
PATH = "/api/v1/exams"
ONE = {
    "question": "Сколько длится год?",
    "options": ["Месяц", "Один оборот Земли вокруг Солнца"],
    "correct_index": 1,
    "explanation": "Движение вокруг Солнца определяет год.",
    "recommendation": "Повторите определение года.",
}
TWO = {
    "question": "Сколько длится оборот Земли вокруг оси?",
    "options": ["Сутки", "Год"],
    "correct_index": 0,
    "explanation": "Земля делает оборот вокруг оси за сутки.",
    "recommendation": "Сравните обороты вокруг Солнца и оси.",
}
SECTION = {
    "structured_markdown": "## Время\nСутки и год связаны с движением Земли.",
    "terms": [{"term": "Сутки", "definition": "Период вращения Земли вокруг оси."}],
    "questions": ["Чем отличаются год и сутки?"],
}


@pytest.fixture
def publish(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Mock:
    # Allow fixture users to exercise creation independently of checkout.
    settings.exam_min_plan = "free"
    queue = Mock()
    monkeypatch.setattr("app.recovery.enqueue_exam", queue)
    return queue


@pytest.fixture
def completion(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    def output(*args: object, schema: type, **kwargs: object) -> str:
        if schema is QuizContent:
            return json.dumps({"questions": [TWO]})
        assert schema is ExamSection
        return json.dumps(SECTION)

    mock = AsyncMock(side_effect=output)
    monkeypatch.setattr(AIService, "_completion", mock)
    return mock


async def _seed(factory: Factory) -> dict:
    async with factory.begin() as session:
        student = await session.scalar(select(User).where(User.email == "student@example.com"))
        subject = Subject(user_id=student.id, name="Астрономия", name_key="астрономия")
        session.add(subject)
        await session.flush()
        first = AudioFile(
            user_id=student.id,
            subject_id=subject.id,
            file_path="year.wav",
            status=LectureStatus.completed,
            detected_language="ru",
            summary=Summary(
                structured_markdown="# Год\n" + "Длинная запись. " * 170 + "Конец первой.",
                key_points_json=["Год соответствует одному обороту Земли вокруг Солнца."],
                flashcards=[
                    Flashcard(question="Что такое год?", answer=ONE["explanation"], studied=True)
                ],
            ),
        )
        second = AudioFile(
            user_id=student.id,
            subject_id=subject.id,
            file_path="day.wav",
            status=LectureStatus.completed,
            detected_language="ru",
            transcription=Transcription(
                raw_text="Исходная запись",
                clean_text="Длинная расшифровка. " * 160 + "Конец расшифровки.",
                timestamps_json=[],
            ),
            summary=Summary(
                structured_markdown="# Сутки\nВращение Земли определяет смену дня и ночи.",
                key_points_json=["Последняя мысль второй лекции."],
            ),
        )
        session.add_all([first, second])
        await session.flush()
        quiz = Quiz(lecture_id=first.id, summary_id=first.summary.id, questions=[ONE])
        session.add(quiz)
        await session.flush()
        session.add(
            QuizAttempt(
                quiz_id=quiz.id,
                answers=[0],
                correct_count=0,
                total_count=1,
                score=0,
                created_at=datetime.now(UTC) - timedelta(days=1),
            )
        )
        return {
            "subject_id": str(subject.id),
            "lecture_ids": [str(first.id), str(second.id)],
            "exam_date": (datetime.now(UTC).date() + timedelta(days=3)).isoformat(),
        }


@pytest.fixture
async def selection(factory: Factory, tokens: dict[str, str]) -> dict:
    return await _seed(factory)


async def _start(client: AsyncClient, headers: dict, selection: dict) -> UUID:
    created = await client.post(PATH, headers=headers, json=selection)
    assert created.status_code == 202, created.text
    result = created.json()
    assert result["subject_name"] == "Астрономия"
    assert result["status"] == "pending" and result["processed_count"] == 0
    return UUID(result["id"])


async def test_exam_full_collection_progress_and_reopen(
    client: AsyncClient,
    auth_headers: dict,
    settings: Settings,
    factory: Factory,
    selection: dict,
    publish: Mock,
    completion: AsyncMock,
) -> None:
    settings.ai_chunk_chars = 1000
    key = await _start(client, auth_headers, selection)
    assert await _start(client, auth_headers, selection) == key
    publish.assert_called_once_with(key)
    url = f"{PATH}/{key}"
    pending = await client.get(url, headers=auth_headers)
    assert pending.headers["cache-control"] == "private, no-store"
    assert pending.json()["materials"] is None
    attempt = {"attempt_id": str(uuid4()), "answers": [1, 1]}
    submit = url + "/attempts"
    assert (await client.post(submit, headers=auth_headers, json=attempt)).status_code == 409
    await process_exam(key, factory, settings)
    calls = completion.await_count
    await process_exam(key, factory, settings)
    assert calls == completion.await_count
    chunks = [c.args[1] for c in completion.await_args_list if c.kwargs["schema"] is ExamSection]
    transcript = json.loads(completion.await_args_list[0].args[1])["transcript"]
    assert transcript.endswith("Конец расшифровки.")
    assert "Год соответствует" in chunks[0] and "Последняя мысль второй лекции." in chunks[0]
    assert calls == 1 + len(chunks) and len(chunks) > 1
    assert max(map(len, chunks)) <= 1000
    assert "Конец первой." in "".join(chunks)
    assert "".join(chunks).endswith("Последняя мысль второй лекции.")
    exam = (await client.get(url, headers=auth_headers)).json()
    assert exam["status"] == "completed" and exam["processed_count"] == 2, exam
    materials = exam["materials"]
    assert "Последняя мысль второй лекции." in materials["structured_markdown"]
    assert materials["terms"] == SECTION["terms"]
    assert materials["questions"] == SECTION["questions"]
    assert sorted(c["studied"] for c in materials["cards"]) == [False, True]
    assert materials["review_topics"] == [ONE["recommendation"]]
    assert len(materials["plan"]) == 3
    assert ONE["recommendation"] in materials["plan"][0]["tasks"][0]
    assert materials["quiz"]["latest"] is None
    assert materials["quiz"]["questions"] == [
        {"question": q["question"], "options": q["options"]} for q in [ONE, TWO]
    ]
    for invalid in ([1], [1, 1, 0], [1, 2], [1, True], [1, "0"]):
        response = await client.post(
            submit, headers=auth_headers, json={**attempt, "answers": invalid}
        )
        assert response.status_code == 422
    result = (await client.post(submit, headers=auth_headers, json=attempt)).json()
    retry = await client.post(submit, headers=auth_headers, json=attempt)
    assert retry.json() == result
    replay = await client.post(submit, headers=auth_headers, json={**attempt, "answers": [1, 0]})
    assert replay.status_code == 409
    updated = result["materials"]
    assert updated["review_topics"] == [TWO["recommendation"]]
    assert TWO["recommendation"] in updated["plan"][0]["tasks"][0]
    assert updated["quiz"]["attempts"] == 1
    latest = updated["quiz"]["latest"]
    assert latest["score"] == 50 and latest["correct_count"] == 1
    assert latest["review"] == [{**ONE, "selected_index": 1}, {**TWO, "selected_index": 1}]
    progress = (await client.get("/api/v1/progress", headers=auth_headers)).json()
    assert progress["completed_quizzes"] == 2 and progress["attempts"] == 3
    assert progress["average_score"] == 50
    card = next(c for c in updated["cards"] if not c["studied"])
    lecture = f"/api/v1/lectures/{card['lecture_id']}"
    marked = await client.put(
        f"{lecture}/cards/{card['id']}", headers=auth_headers, json={"studied": True}
    )
    assert marked.status_code == 200
    # An individual quiz retake must replace its stale recommendations in this guide.
    quiz = (await client.get(f"{lecture}/quiz", headers=auth_headers)).json()
    assert quiz["latest"]["score"] == 0
    retake = await client.post(
        f"{lecture}/quiz/attempts",
        headers=auth_headers,
        json={"quiz_id": quiz["id"], "attempt_id": str(uuid4()), "answers": [0]},
    )
    assert retake.status_code == 200
    reopened = (await client.get(url, headers=auth_headers)).json()["materials"]
    assert reopened["quiz"]["latest"] == latest
    assert reopened["review_topics"] == []
    assert all(c["studied"] for c in reopened["cards"])
    assert (await client.get(PATH, headers=auth_headers)).json()["items"][0]["id"] == str(key)
    assert calls == completion.await_count


async def test_disabled_billing_does_not_grant_pro(
    client: AsyncClient, auth_headers: dict, selection: dict
) -> None:
    catalog = (await client.get(PATH, headers=auth_headers)).json()
    assert not catalog["can_create"] and not catalog["plans_enabled"]
    assert (await client.post(PATH, headers=auth_headers, json=selection)).status_code == 403


async def test_selection_owner_state_and_subscription(
    client: AsyncClient,
    auth_headers: dict,
    settings: Settings,
    factory: Factory,
    selection: dict,
    publish: Mock,
    completion: AsyncMock,
) -> None:
    ids = selection["lecture_ids"]
    for update in [
        {"lecture_ids": [ids[0], ids[0]]},
        {"lecture_ids": [ids[0]]},
        {"exam_date": "2021-01-01"},
    ]:
        result = await client.post(PATH, headers=auth_headers, json={**selection, **update})
        assert result.status_code == 422
    for update in [{"subject_id": None}, {"lecture_ids": [ids[0], str(uuid4())]}]:
        result = await client.post(PATH, headers=auth_headers, json={**selection, **update})
        assert result.status_code == 404
    async with factory.begin() as session:
        user = await session.scalar(select(User))
        account = SandboxAccount(user_id=user.id, existing=True)
        session.add(account)
        lecture = await session.get(AudioFile, UUID(ids[1]))
        lecture.status = LectureStatus.processing
    assert (await client.post(PATH, headers=auth_headers, json=selection)).status_code == 404
    settings.billing_mode = "demo"
    settings.exam_min_plan = "pro"
    async with factory.begin() as session:
        lecture = await session.get(AudioFile, UUID(ids[1]))
        lecture.status = LectureStatus.completed
    for plan in ["free", "student"]:
        if plan == "student":
            async with factory.begin() as session:
                await activate_plan(session, settings, user.id, plan, uuid4())
        assert not (await client.get(PATH, headers=auth_headers)).json()["can_create"]
        assert (await client.post(PATH, headers=auth_headers, json=selection)).status_code == 403
    publish.assert_not_called()
    async with factory.begin() as session:
        account = await session.get(SandboxAccount, user.id)
        account.plan = "pro"
    key = await _start(client, auth_headers, selection)
    url = f"{PATH}/{key}"
    await process_exam(key, factory, settings)
    async with factory.begin() as session:
        account = await session.get(SandboxAccount, user.id)
        account.plan = "free"
    assert (await client.get(url, headers=auth_headers)).json()["materials"] is not None
    assert (await client.post(url + "/retry", headers=auth_headers)).status_code == 403
    settings.billing_mode = "off"
    settings.exam_min_plan = "free"
    other = await register_and_login(client, "other@example.com")
    headers = {"Authorization": f"Bearer {other['access_token']}"}
    assert (await client.get(PATH)).status_code == 401
    assert (await client.get(PATH, headers=headers)).json()["items"] == []
    assert (await client.post(PATH, headers=headers, json=selection)).status_code == 404
    assert (await client.get(url, headers=headers)).status_code == 404
    assert (await client.post(url + "/retry", headers=headers)).status_code == 404
    body = {"attempt_id": str(uuid4()), "answers": [0, 0]}
    assert (await client.post(url + "/attempts", headers=headers, json=body)).status_code == 404


async def test_recovery_reuses_saved_quizzes_and_rejects_stale_sources(
    client: AsyncClient,
    auth_headers: dict,
    settings: Settings,
    factory: Factory,
    selection: dict,
    publish: Mock,
    completion: AsyncMock,
) -> None:
    publish.side_effect = OSError("private broker URL")
    key = await _start(client, auth_headers, selection)
    url = f"{PATH}/{key}"
    queued = await client.get(url, headers=auth_headers)
    assert "автоматически" in queued.json()["error_message"] and "private" not in queued.text
    publish.side_effect = None
    await recover_exams(
        factory,
        settings,
        checked_at=datetime.now(UTC) + timedelta(days=1),
        queued=frozenset(),
        worker_available=True,
    )
    assert publish.call_count == 2
    completion.side_effect = [json.dumps({"questions": [TWO]}), AIUnavailable("secret-key")]
    await process_exam(key, factory, settings)
    failed = await client.get(url, headers=auth_headers)
    assert failed.json()["status"] == "failed" and "secret-key" not in failed.text
    assert failed.json()["materials"] is None and failed.json()["processed_count"] == 2
    async with factory.begin() as session:
        assert await session.scalar(select(func.count()).select_from(Quiz)) == 2
        assert await session.scalar(select(func.count()).select_from(Flashcard)) == 2
    assert (await client.post(url + "/retry", headers=auth_headers)).status_code == 202
    assert (await client.post(url + "/retry", headers=auth_headers)).status_code == 409

    async def change(*args: object, **kwargs: object) -> str:
        async with factory.begin() as session:
            lecture = await session.get(AudioFile, UUID(selection["lecture_ids"][1]))
            lecture.status = LectureStatus.processing
        return json.dumps(SECTION)

    completion.side_effect = change
    await process_exam(key, factory, settings)
    failed = (await client.get(url, headers=auth_headers)).json()
    assert failed["status"] == "failed" and "изменились" in failed["error_message"]
    assert (await client.post(url + "/retry", headers=auth_headers)).status_code == 404
    async with factory.begin() as session:
        lecture = await session.get(AudioFile, UUID(selection["lecture_ids"][1]))
        lecture.status = LectureStatus.completed
    assert (await client.post(url + "/retry", headers=auth_headers)).status_code == 202
    completion.side_effect = [AITruncated(), json.dumps(SECTION)]
    await process_exam(key, factory, settings)
    assert (await client.get(url, headers=auth_headers)).json()["status"] == "completed"
    assert sum(c.kwargs["schema"] is QuizContent for c in completion.await_args_list) == 1


async def test_excess_input_fails_without_partial_notes_or_ai_calls(
    client: AsyncClient,
    auth_headers: dict,
    settings: Settings,
    factory: Factory,
    selection: dict,
    publish: Mock,
    completion: AsyncMock,
) -> None:
    settings.ai_chunk_chars = 1000
    settings.ai_max_chunks = 1
    key = await _start(client, auth_headers, selection)
    await process_exam(key, factory, settings)
    result = (await client.get(f"{PATH}/{key}", headers=auth_headers)).json()
    assert result["status"] == "failed" and result["materials"] is None
    assert "лимит" in result["error_message"]
    completion.assert_not_awaited()


async def test_heading_only_exam_retries_without_requesting_more_headings(
    settings: Settings, completion: AsyncMock
) -> None:
    completion.side_effect = [
        json.dumps({**SECTION, "structured_markdown": "# Заголовок"}),
        json.dumps(SECTION),
    ]
    source = "Первая лекция и вторая лекция"
    result = await ExamAI(settings).section(source)
    first, retry = completion.await_args_list
    assert first.args[1] == retry.args[1] == source
    assert "с подзаголовками" in first.args[0]
    assert "с подзаголовками" not in retry.args[0]
    assert "без заголовков" in retry.args[0]
    assert result == ExamSection.model_validate(SECTION)


async def test_invalid_exam_response_is_never_saved(
    settings: Settings, completion: AsyncMock
) -> None:
    completion.side_effect = [
        json.dumps({**SECTION, "structured_markdown": "# Заголовок"}),
        json.dumps({**SECTION, "questions": ["Символ \0"]}),
    ]
    with pytest.raises(AIUnavailable):
        await ExamAI(settings).section("Тема")


def test_plan_for_today_distant_and_past_dates() -> None:
    topics = [Topic("Год", [], True, 0), Topic("Сутки", [TWO["recommendation"]], True, 2)]
    today = date(2030, 1, 1)
    plan = study_plan(topics, today, today)
    assert len(plan) == 1 and plan[0].date == today
    assert TWO["recommendation"] in plan[0].tasks[0]
    tip = "Повтори тему «Сутки»."
    assert study_plan([Topic("Сутки", [tip], True, 0)], today, today)[0].tasks[0] == tip
    assert study_plan(topics, today, today - timedelta(days=1)) == []
    distant = study_plan(topics, today, date.max)
    assert len(distant) < 10 and distant[-1].date == date.max - timedelta(days=1)
    assert all(day.tasks for day in distant)


@pytest.mark.postgres
async def test_concurrent_preparation_and_submission(
    client: AsyncClient,
    postgres_factory: Factory,
    settings: Settings,
    publish: Mock,
    completion: AsyncMock,
) -> None:
    async def override() -> AsyncIterator[AsyncSession]:
        async with postgres_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override
    tokens = await register_and_login(client)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    selection = await _seed(postgres_factory)
    first, second = await asyncio.gather(*(_start(client, headers, selection) for _ in range(2)))
    assert first == second and publish.call_count == 1
    await asyncio.gather(*(process_exam(first, postgres_factory, settings) for _ in range(2)))
    assert completion.await_count == 2
    body = {"attempt_id": str(uuid4()), "answers": [1, 1]}
    path = f"{PATH}/{first}/attempts"
    results = await asyncio.gather(
        *(client.post(path, headers=headers, json=body) for _ in range(2))
    )
    assert all(r.status_code == 200 for r in results)
    assert results[0].json() == results[1].json()
    async with postgres_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Exam)) == 1
        assert await session.scalar(select(func.count()).select_from(ExamAttempt)) == 1
        assert await session.scalar(select(func.count()).select_from(QuizAttempt)) == 3
