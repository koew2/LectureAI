"""Subject tutor isolation, evidence, long courses, history and shared metering."""

import asyncio
import json
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.billing_models import SandboxQuestion
from app.core.config import Settings
from app.db import get_session
from app.main import app
from app.models import AudioFile, LectureStatus, Subject, Transcription, User
from app.services.ai import AIService, AIUnavailable
from app.services.billing import activate_plan
from app.services.smart_tutor import INSUFFICIENT, MAX_EXCERPTS, _rank
from tests.conftest import register_and_login
from tests.test_postgres import postgres_factory as postgres_factory

Factory = async_sessionmaker[AsyncSession]
ROOT = "/api/v1/smart/tutor"
FACT = "Оборот Земли вокруг Солнца определяет год."
ANSWER = "Один оборот соответствует году."
QUESTION = "Чем определяется год?"


async def seed(factory: Factory, settings: Settings, count: int = 2) -> dict:
    settings.billing_mode = "demo"
    async with factory.begin() as session:
        uid = await session.scalar(select(User.id).where(User.email == "student@example.com"))
        await activate_plan(session, settings, uid, "student", uuid4(), questions=2)
        subject = Subject(user_id=uid, name="Физика", name_key="физика")
        session.add(subject)
        await session.flush()
        ids = []
        for i in range(count):
            words = "Вращение планеты определяет сутки." if i < count - 1 else FACT
            item = AudioFile(
                user_id=uid,
                subject_id=subject.id,
                filename=f"Земля {i}.wav",
                duration=80.0,
                status=LectureStatus.completed,
                file_path="sample.wav",
                transcription=Transcription(
                    raw_text=words,
                    clean_text=words,
                    timestamps_json=[{"start": 45.3, "end": 53.1, "text": words}] if i else [],
                ),
            )
            session.add(item)
            await session.flush()
            ids.append(str(item.id))
        return {"subject_id": str(subject.id), "lecture_ids": ids}


async def test_tutor_picker_hides_legacy_lectures_without_a_transcript(
    client: AsyncClient, auth_headers: dict, settings: Settings, factory: Factory
) -> None:
    data = await seed(factory, settings)
    async with factory.begin() as session:
        uid = await session.scalar(select(User.id).where(User.email == "student@example.com"))
        session.add(
            AudioFile(
                user_id=uid,
                filename="Земля — только конспект.wav",
                status=LectureStatus.completed,
                file_path="legacy.wav",
            )
        )
    path = "/api/v1/lectures"
    original = await client.get(path, headers=auth_headers, params={"completed_only": "true"})
    assert len(original.json()) == 3
    for query in ("", "Земля"):
        r = await client.get(path, headers=auth_headers, params={"tutor_only": "true", "q": query})
        assert {row["id"] for row in r.json()} == set(data["lecture_ids"])


def payload(version: int = 0) -> dict:
    return {"request_id": str(uuid4()), "version": version, "question": QUESTION}


def answer(instruction: str, content: str, **kwargs: object) -> str:
    prompt = json.loads(content)
    item = prompt["excerpts"][0]
    return json.dumps({"answer": ANSWER, "sources": [item["index"]]})


@pytest.fixture
def ai(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(side_effect=answer)
    monkeypatch.setattr(AIService, "_completion", mock)
    return mock


async def create(client: AsyncClient, headers: dict, selection: dict) -> str:
    body = {"id": str(uuid4()), **selection}
    for _ in range(2):
        result = await client.post(ROOT, headers=headers, json=body)
        assert result.status_code == 201, result.text
    return ROOT + "/" + result.json()["id"]


async def test_tutor_access_and_selection_are_private(
    client: AsyncClient, auth_headers: dict, settings: Settings, factory: Factory, ai: AsyncMock
) -> None:
    data = await seed(factory, settings)
    plans = (await client.get("/api/v1/billing/plans")).json()["plans"]
    assert [p["id"] for p in plans if p["course_tutor"]] == ["student", "pro"]
    assert [p["id"] for p in plans if p["personal_plan"]] == ["pro"]
    assert {p["id"]: p["oral_limit"] for p in plans} == {"free": 1, "student": 5, "pro": None}
    path = await create(
        client, auth_headers, {"scope": "selected", "lecture_ids": data["lecture_ids"]}
    )
    stranger = await register_and_login(client, "other@example.com")
    other = {"Authorization": "Bearer " + stranger["access_token"]}
    assert (await client.get(path, headers=other)).status_code == 404
    assert (await client.post(path + "/ask", headers=other, json=payload())).status_code == 404
    body = {"id": str(uuid4()), "scope": "subject", "subject_id": data["subject_id"]}
    assert (await client.post(ROOT, headers=other, json=body)).status_code == 403
    settings.smart_tutor_min_plan = "free"
    assert (await client.post(ROOT, headers=other, json=body)).status_code == 404
    body = {"id": str(uuid4()), "scope": "selected", "lecture_ids": data["lecture_ids"]}
    assert (await client.post(ROOT, headers=other, json=body)).status_code == 404
    body["lecture_ids"] *= 2
    assert (await client.post(ROOT, headers=auth_headers, json=body)).status_code == 422
    settings.smart_tutor_min_plan = "pro"
    assert (
        await client.post(path + "/ask", headers=auth_headers, json=payload())
    ).status_code == 403
    assert not (await client.get(path, headers=auth_headers)).json()["can_ask"]
    ai.assert_not_awaited()


async def test_history_context_replay_cues_and_one_lecture_quota(
    client: AsyncClient, auth_headers: dict, settings: Settings, factory: Factory, ai: AsyncMock
) -> None:
    data = await seed(factory, settings, 44)
    path = await create(
        client, auth_headers, {"scope": "subject", "subject_id": data["subject_id"]}
    )
    request = payload()
    for _ in range(2):
        r = await client.post(path + "/ask", headers=auth_headers, json=request)
        assert r.status_code == 200, r.text
        ref = r.json()["sources"][0]
        assert ref["start"] == 45.3 and ref["lecture_id"] == data["lecture_ids"][-1]
        assert ref["quote"] == FACT
    assert ai.await_count == 1
    assert len(json.loads(ai.call_args.args[1])["excerpts"]) <= MAX_EXCERPTS
    assert (
        await client.post(path + "/ask", headers=auth_headers, json=payload())
    ).status_code == 409
    second = {**payload(1), "question": "Объясни проще и предложи упражнение"}
    assert (await client.post(path + "/ask", headers=auth_headers, json=second)).status_code == 200
    assert json.loads(ai.call_args.args[1])["history"] == [{"question": QUESTION, "answer": ANSWER}]
    saved = await client.get(path, headers=auth_headers)
    assert saved.headers["cache-control"] == "private, no-store"
    assert [x["position"] for x in saved.json()["turns"]] == [1, 2]
    single = "/api/v1/lectures/" + data["lecture_ids"][0] + "/chat"
    assert (
        await client.post(single, headers=auth_headers, json={"question": QUESTION})
    ).status_code == 402
    async with factory.begin() as session:
        recording = await session.get(AudioFile, UUID(data["lecture_ids"][-1]))
        recording.subject_id = None
    old = (await client.get(path, headers=auth_headers)).json()["turns"][0]
    assert old["outdated"] and not old["sources"]


async def test_failures_without_sources_are_free_and_old_transcripts_use_text(
    client: AsyncClient, auth_headers: dict, settings: Settings, factory: Factory, ai: AsyncMock
) -> None:
    data = await seed(factory, settings)
    path = await create(
        client, auth_headers, {"scope": "selected", "lecture_ids": data["lecture_ids"][:1]}
    )
    assert (await client.get(path, headers=auth_headers)).json()["selection"] == ["Земля 0.wav"]
    body = payload()
    for fake in [
        AIUnavailable(),
        "{}",
        '{"answer":"fake","sources":[9]}',
        '{"answer":"fake","sources":[{"index":1,"quote":"invented quote"}]}',
        '{"answer":"00:12","sources":[1]}',
    ]:
        ai.side_effect = [fake, fake]
        result = await client.post(path + "/ask", headers=auth_headers, json=body)
        assert result.status_code == 503
    ai.side_effect = ['{"answer":"unsupported","sources":[]}']
    assert (await client.post(path + "/ask", headers=auth_headers, json=body)).json()[
        "answer"
    ] == INSUFFICIENT
    ai.side_effect = answer
    reply = (await client.post(path + "/ask", headers=auth_headers, json=payload(1))).json()
    assert reply["sources"][0]["start"] is None
    assert reply["sources"][0]["lecture_id"] == data["lecture_ids"][0]
    async with factory() as session:
        states = (await session.scalars(select(SandboxQuestion.state))).all()
        assert states.count("charged") == 1 and states.count("released") == 6


async def test_document_quote_opens_in_original_text_after_reloading_history(
    client: AsyncClient, auth_headers: dict, settings: Settings, factory: Factory, ai: AsyncMock
) -> None:
    data = await seed(factory, settings, 1)
    text = "  📚 Введение в курс. " * 700 + FACT
    async with factory.begin() as session:
        lecture = await session.scalar(select(AudioFile))
        lecture.source_kind = "document"
        lecture.duration = None
        original = await session.scalar(select(Transcription))
        original.raw_text = original.clean_text = text
    path = await create(
        client, auth_headers, {"scope": "selected", "lecture_ids": data["lecture_ids"]}
    )
    answer = await client.post(path + "/ask", headers=auth_headers, json=payload())
    assert answer.status_code == 200
    source = answer.json()["sources"][0]
    assert source["start"] is None and source["offset"] > 0
    assert FACT in source["quote"]
    assert text.encode("utf-16-le")[source["offset"] * 2 :].decode("utf-16-le") == source["quote"]
    history = (await client.get(path, headers=auth_headers)).json()
    assert history["turns"][0]["sources"] == [source]


async def test_internal_indices_get_one_retry_under_same_reservation(
    client: AsyncClient, auth_headers: dict, settings: Settings, factory: Factory, ai: AsyncMock
) -> None:
    data = await seed(factory, settings)
    path = await create(
        client, auth_headers, {"scope": "subject", "subject_id": data["subject_id"]}
    )
    replies = ["В фрагменте индекс 6 сказано, что " + ANSWER, ANSWER]

    def completion(instruction: str, content: str, **kwargs: object) -> str:
        raw = json.loads(answer(instruction, content))
        raw["answer"] = replies.pop(0)
        raw["sources"] = [1, 1]
        return json.dumps(raw)

    ai.side_effect = completion
    result = await client.post(path + "/ask", headers=auth_headers, json=payload())
    assert result.status_code == 200 and result.json()["answer"] == ANSWER
    assert [s["quote"] for s in result.json()["sources"]] == [FACT]
    assert ai.await_count == 2
    async with factory() as session:
        assert (await session.scalars(select(SandboxQuestion.state))).all() == ["charged"]


async def test_tutor_rechecks_sources_after_model_call_and_preserves_credit(
    client: AsyncClient, auth_headers: dict, settings: Settings, factory: Factory, ai: AsyncMock
) -> None:
    data = await seed(factory, settings)
    path = await create(
        client, auth_headers, {"scope": "subject", "subject_id": data["subject_id"]}
    )

    async def move_while_waiting(instruction: str, content: str, **kwargs: object) -> str:
        async with factory.begin() as session:
            lecture = await session.get(AudioFile, UUID(data["lecture_ids"][-1]))
            lecture.subject_id = None
        return answer(instruction, content)

    ai.side_effect = move_while_waiting
    result = await client.post(path + "/ask", headers=auth_headers, json=payload())
    assert result.status_code == 409
    assert not (await client.get(path, headers=auth_headers)).json()["turns"]
    async with factory() as session:
        assert await session.scalar(select(SandboxQuestion.state)) == "released"


async def test_tutor_message_pages_preserve_order_and_bounded_context(
    client: AsyncClient, auth_headers: dict, settings: Settings, factory: Factory, ai: AsyncMock
) -> None:
    data = await seed(factory, settings)
    settings.billing_mode = "off"
    settings.smart_tutor_min_plan = "free"
    path = await create(
        client, auth_headers, {"scope": "subject", "subject_id": data["subject_id"]}
    )
    for version in range(22):
        body = {**payload(version), "question": f"{QUESTION} {version}"}
        result = await client.post(path + "/ask", headers=auth_headers, json=body)
        assert result.status_code == 200
    latest = (await client.get(path, headers=auth_headers)).json()["turns"]
    earlier = (await client.get(path + "?before=3", headers=auth_headers)).json()["turns"]
    assert [turn["position"] for turn in earlier + latest] == list(range(1, 23))
    sent = json.loads(ai.call_args.args[1])
    assert [row["question"] for row in sent["history"]] == [
        f"{QUESTION} {i}" for i in range(16, 21)
    ]


def test_long_transcript_retains_rare_term_and_untimed_ending() -> None:
    cues = [
        {"start": i, "end": i + 1, "text": f"История астрономии, пример {i}"} for i in range(50)
    ]
    cues.append({"start": 50, "end": 51, "text": "Гелиоцентризм"})
    args = (uuid4(), uuid4(), "Тема")
    top = _rank(*args, 60, cues, "", {"истор", "астроном", "гелиоцентризм"}, set())
    assert len(top) == MAX_EXCERPTS and top[0].start == 50
    assert any(x.start == 50 for x in _rank(*args, 60, cues, "", set(), set()))
    old = _rank(*args, 50.9, cues, FACT, {"год"}, set())
    assert old[0].start is None and old[0].text == FACT


@pytest.mark.postgres
async def test_concurrent_tutor_replay_charges_once(
    client: AsyncClient, settings: Settings, postgres_factory: Factory, ai: AsyncMock
) -> None:
    async def override_session() -> AsyncIterator[AsyncSession]:
        async with postgres_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    headers = {"Authorization": "Bearer " + (await register_and_login(client))["access_token"]}
    data = await seed(postgres_factory, settings)
    path = await create(client, headers, {"scope": "subject", "subject_id": data["subject_id"]})
    body = payload()
    gate = asyncio.Barrier(2)

    async def simultaneous(*args: object, **kwargs: object) -> str:
        await asyncio.wait_for(gate.wait(), 10)
        return answer(*args, **kwargs)

    ai.side_effect = simultaneous
    responses = await asyncio.gather(
        *(client.post(path + "/ask", headers=headers, json=body) for _ in range(2))
    )
    assert all(r.status_code == 200 for r in responses)
    assert len((await client.get(path, headers=headers)).json()["turns"]) == 1
    async with postgres_factory() as session:
        states = (await session.scalars(select(SandboxQuestion.state))).all()
        assert sorted(states) == ["charged", "released"]
