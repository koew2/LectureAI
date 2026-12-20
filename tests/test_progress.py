"""Progress reflects the student's current materials, independent of reads and retries."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db import get_session
from app.main import app
from app.models import AudioFile, Flashcard, LectureStatus, Quiz, QuizAttempt, Summary, User
from app.services.processing import process_lecture
from app.services.transcription import Transcript
from tests.conftest import register_and_login
from tests.test_postgres import postgres_factory as postgres_factory
from tests.test_processing import study_notes

PROGRESS = "/api/v1/progress"
LECTURES = "/api/v1/lectures"


async def _lecture(
    factory: async_sessionmaker[AsyncSession],
    *,
    email: str = "student@example.com",
    duration: float = 42.5,
    status: LectureStatus = LectureStatus.completed,
    studied: tuple[bool, ...] = (False,),
    results: tuple[int, ...] = (),
) -> tuple[UUID, UUID]:
    async with factory() as session:
        owner = await session.scalar(select(User.id).where(User.email == email))
        assert owner
        cards = [Flashcard(question="Q", answer="A", studied=mark) for mark in studied]
        summary = Summary(structured_markdown="# Test", key_points_json=["A"], flashcards=cards)
        lecture = AudioFile(
            user_id=owner, file_path="test.wav", duration=duration, status=status, summary=summary
        )
        session.add(lecture)
        await session.flush()
        if results:
            quiz = Quiz(
                lecture_id=lecture.id,
                summary_id=summary.id,
                questions=[
                    {
                        "question": f"What comes after {n}?",
                        "options": [str(n + 1), str(n - 1)],
                        "correct_index": 0,
                        "explanation": f"The next integer is {n + 1}.",
                        "recommendation": "Review integer sequences.",
                    }
                    for n in range(4)
                ],
            )
            session.add(quiz)
            await session.flush()
            started = datetime.now(UTC) - timedelta(days=1)
            for index, correct in enumerate(results):
                session.add(
                    QuizAttempt(
                        quiz_id=quiz.id,
                        answers=[0] * correct + [1] * (4 - correct),
                        correct_count=correct,
                        total_count=4,
                        score=correct * 25,
                        created_at=started + timedelta(minutes=index),
                    )
                )
        await session.commit()
        return lecture.id, cards[0].id


async def test_empty_progress_requires_login(
    client: AsyncClient, auth_headers: dict[str, str]
) -> None:
    assert (await client.get(PROGRESS)).status_code == 401
    response = await client.get(PROGRESS, headers=auth_headers)
    assert "no-store" in response.headers["cache-control"]
    assert response.json() == {
        "total_lectures": 0,
        "completed_lectures": 0,
        "processing_lectures": 0,
        "duration_seconds": 0,
        "studied_cards": 0,
        "total_cards": 0,
        "due_cards": 0,
        "completed_quizzes": 0,
        "attempts": 0,
        "average_score": None,
        "lectures": [],
    }


async def test_repeated_card_marks_persist_and_can_be_undone(
    client: AsyncClient, auth_headers: dict[str, str], factory: async_sessionmaker[AsyncSession]
) -> None:
    file_id, card_id = await _lecture(factory)
    lecture = f"{LECTURES}/{file_id}"
    path = f"{lecture}/cards/{card_id}"
    assert (await client.put(path, json={"studied": True})).status_code == 401
    for bad in ({"studied": "false"}, {"studied": True, "score": 100}, {}):
        assert (await client.put(path, headers=auth_headers, json=bad)).status_code == 422
    for mark in (False, True, True, False):
        response = await client.put(path, headers=auth_headers, json={"studied": mark})
        assert response.json() == {"id": str(card_id), "studied": mark}
        details = (await client.get(lecture, headers=auth_headers)).json()
        assert details["summary"]["flashcards"][0]["studied"] is mark
        progress = (await client.get(PROGRESS, headers=auth_headers)).json()
        assert progress["studied_cards"] == progress["lectures"][0]["studied_cards"] == int(mark)
        assert progress["total_cards"] == 1
        assert progress["due_cards"] == int(not mark)
        assert progress["average_score"] is None


async def test_progress_counts_latest_attempt_once_and_isolates_accounts(
    client: AsyncClient, auth_headers: dict[str, str], factory: async_sessionmaker[AsyncSession]
) -> None:
    first, card = await _lecture(factory, studied=(True, False, True), results=(4, 1, 3))
    second, _ = await _lecture(factory, duration=10, results=(0,))
    third, _ = await _lecture(factory, duration=1)
    failed, old_card = await _lecture(
        factory, status=LectureStatus.failed, studied=(True,), results=(4,)
    )
    other = await register_and_login(client, "other@example.com")
    other_headers = {"Authorization": f"Bearer {other['access_token']}"}
    await _lecture(factory, email="other@example.com", duration=99, results=(4,))

    for lecture_id, card_id, headers, expected in (
        (first, card, other_headers, 404),
        (second, card, auth_headers, 404),
        (first, uuid4(), auth_headers, 404),
        (failed, old_card, auth_headers, 409),
    ):
        response = await client.put(
            f"{LECTURES}/{lecture_id}/cards/{card_id}", headers=headers, json={"studied": False}
        )
        assert response.status_code == expected

    data = (await client.get(PROGRESS, headers=auth_headers)).json()
    lectures = {item["lecture_id"]: item for item in data.pop("lectures")}
    assert data == {
        "total_lectures": 4,
        "completed_lectures": 3,
        "processing_lectures": 0,
        "duration_seconds": 53.5,
        "studied_cards": 2,
        "total_cards": 5,
        "due_cards": 3,
        "completed_quizzes": 2,
        "attempts": 4,
        "average_score": 37.5,
    }
    assert set(lectures) == {str(first), str(second), str(third)}
    assert lectures[str(first)] == {
        "lecture_id": str(first),
        "studied_cards": 2,
        "total_cards": 3,
        "attempts": 3,
        "latest_score": 75,
    }
    assert lectures[str(second)]["latest_score"] == 0
    assert lectures[str(third)]["latest_score"] is None
    other_data = (await client.get(PROGRESS, headers=other_headers)).json()
    assert other_data["attempts"] == other_data["total_lectures"] == 1
    assert other_data["duration_seconds"] == 99 and other_data["average_score"] == 100


async def test_resending_prior_answers_does_not_change_latest_score(
    client: AsyncClient, auth_headers: dict[str, str], factory: async_sessionmaker[AsyncSession]
) -> None:
    file_id, _ = await _lecture(factory, results=(1,))
    path = f"{LECTURES}/{file_id}/quiz"
    quiz = (await client.get(path, headers=auth_headers)).json()
    assert quiz["latest"]["score"] == 25
    perfect = {"quiz_id": quiz["id"], "attempt_id": str(uuid4()), "answers": [0] * 4}
    missed = {**perfect, "attempt_id": str(uuid4()), "answers": [1] * 4}
    for submission in (perfect, perfect, missed, perfect):
        response = await client.post(f"{path}/attempts", headers=auth_headers, json=submission)
        assert response.status_code == 200
    data = (await client.get(PROGRESS, headers=auth_headers)).json()
    history = (await client.get(path, headers=auth_headers)).json()
    assert data["completed_quizzes"] == 1
    assert data["attempts"] == len(history["attempts"]) == 3
    assert data["average_score"] == data["lectures"][0]["latest_score"] == 0
    assert history["latest"]["id"] == missed["attempt_id"]


async def test_reprocessing_excludes_superseded_cards_and_quiz(
    client: AsyncClient,
    auth_headers: dict[str, str],
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    file_id, card_id = await _lecture(factory, studied=(True,), results=(4,))
    path = f"{LECTURES}/{file_id}"
    retry = await client.post(f"{path}/retry", headers=auth_headers, json={"language": "en"})
    assert retry.status_code == 202
    pending = (await client.get(PROGRESS, headers=auth_headers)).json()
    assert pending["total_lectures"] == 1 and pending["lectures"] == []
    assert pending["processing_lectures"] == 1
    transcriber = Mock()
    transcriber.transcribe.return_value = Transcript("New text", 42.5, [], "en", 1.0)
    ai = Mock()
    ai.generate_notes = AsyncMock(return_value=study_notes())
    await process_lecture(file_id, factory, transcriber, ai, settings)
    stale = await client.put(
        f"{path}/cards/{card_id}", headers=auth_headers, json={"studied": True}
    )
    assert stale.status_code == 404
    data = (await client.get(PROGRESS, headers=auth_headers)).json()
    assert data["total_lectures"] == data["completed_lectures"] == data["total_cards"] == 1
    assert data["duration_seconds"] == 42.5
    assert data["studied_cards"] == data["completed_quizzes"] == data["attempts"] == 0
    assert data["average_score"] is None
    async with factory() as session:
        assert await session.scalar(select(QuizAttempt.score)) == 100


@pytest.mark.postgres
async def test_concurrent_card_updates_count_once(
    client: AsyncClient, postgres_factory: async_sessionmaker[AsyncSession]
) -> None:
    async def session_override() -> AsyncIterator[AsyncSession]:
        async with postgres_factory() as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    tokens = await register_and_login(client)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    file_id, card_id = await _lecture(postgres_factory, studied=(False, True), results=(1, 3))
    path = f"{LECTURES}/{file_id}/cards/{card_id}"
    responses = await asyncio.gather(
        *(client.put(path, headers=headers, json={"studied": True}) for _ in range(2))
    )
    assert all(response.status_code == 200 for response in responses)
    data = (await client.get(PROGRESS, headers=headers)).json()
    assert data["studied_cards"] == data["total_cards"] == 2
    assert data["completed_quizzes"] == 1 and data["attempts"] == 2
    assert data["average_score"] == 75
