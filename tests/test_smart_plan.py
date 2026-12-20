"""Check the plan through ordinary lecture, collection and student API endpoints."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.billing_models import SandboxAccount
from app.core.config import Settings
from app.db import get_session
from app.main import app
from app.models import AudioFile, LectureStatus, Summary, Transcription, User
from app.services.billing import activate_plan
from app.services.exam_jobs import process_exam
from app.services.exam_materials import Topic
from app.services.smart_plan import Lesson, schedule
from app.smart_oral_models import SmartOralExam
from app.smart_plan_models import SmartPlan
from tests.conftest import register_and_login
from tests.test_exams import ONE, TWO, _seed, _start
from tests.test_exams import completion as completion
from tests.test_exams import publish as publish
from tests.test_exams import selection as selection
from tests.test_postgres import postgres_factory as postgres_factory
from tests.test_progress import _lecture

Factory = async_sessionmaker[AsyncSession]
PATH = "/api/v1/smart/plan"


def _preferences(selection: dict) -> dict:
    return {
        "goal": "Объяснить смену дня и ночи",
        "exam_date": selection["exam_date"],
        "minutes_per_day": 10,
        "timezone": "UTC",
    }


def _body(selection: dict) -> dict:
    return {**_preferences(selection), "subject_id": selection["subject_id"]}


def _tasks(plan: dict) -> list[dict]:
    return [task for day in plan["schedule"]["days"] for task in day["tasks"]]


async def test_pro_access_and_two_students_cannot_read_or_change_each_others_plans(
    client: AsyncClient, auth_headers: dict, factory: Factory, selection: dict, settings: Settings
) -> None:
    assert (await client.get(PATH)).status_code == 401
    settings.billing_mode = "demo"
    async with factory.begin() as session:
        owner = await session.scalar(select(User.id))
        await activate_plan(session, settings, owner, "student", uuid4())
    assert (await client.get(PATH, headers=auth_headers)).status_code == 403
    assert (await client.post(PATH, headers=auth_headers, json=_body(selection))).status_code == 403
    async with factory.begin() as session:
        account = await session.get(SandboxAccount, owner)
        account.plan = "pro"
    result = await client.post(PATH, headers=auth_headers, json=_body(selection))
    assert result.status_code == 200 and result.headers["cache-control"] == "private, no-store"
    path = PATH + "/" + result.json()["id"]
    mark = path + "/tasks/" + _tasks(result.json())[0]["id"]
    async with factory.begin() as session:
        account = await session.get(SandboxAccount, owner)
        account.period_end = datetime.now(UTC) - timedelta(minutes=1)
        account.period_start = account.period_end - timedelta(days=30)
    assert (await client.get(path, headers=auth_headers)).status_code == 403
    assert (await client.put(mark, headers=auth_headers, json={"done": True})).status_code == 403
    settings.smart_plan_min_plan = "free"
    assert (await client.get(path, headers=auth_headers)).json() == result.json()
    tokens = await register_and_login(client, "other@example.com")
    other = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert (await client.get(PATH, headers=other)).json() == {"items": [], "sources": []}
    assert (await client.post(PATH, headers=other, json=_body(selection))).status_code == 404
    assert (await client.get(path, headers=other)).status_code == 404
    assert (await client.put(path, headers=other, json=_preferences(selection))).status_code == 404
    assert (await client.put(mark, headers=other, json={"done": True})).status_code == 404


async def test_checkmarks_survive_retake_reload_and_reschedule(
    client: AsyncClient, auth_headers: dict, selection: dict, settings: Settings
) -> None:
    settings.smart_plan_min_plan = "free"
    body = _body(selection)
    plan = (await client.post(PATH, headers=auth_headers, json=body)).json()
    assert (await client.post(PATH, headers=auth_headers, json=body)).json() == plan
    listed = (await client.get(PATH, headers=auth_headers)).json()
    assert len(listed["items"]) == 1
    assert listed["sources"][0]["lecture_count"] == 2
    assert not plan["schedule"]["unscheduled"]
    for day in plan["schedule"]["days"]:
        assert day["date"] < plan["exam_date"]
        assert sum(t["minutes"] for t in day["tasks"]) <= 10
    first, retake = _tasks(plan)[:2]
    assert first["kind"] == "mistake" and ONE["recommendation"] in first["title"]
    assert retake["kind"] == "quiz"
    assert not any(t["kind"] == "cards" for t in _tasks(plan))
    path = PATH + "/" + plan["id"]
    mark = path + "/tasks/" + first["id"]
    checked = await client.put(mark, headers=auth_headers, json={"done": True})
    assert checked.status_code == 200
    assert checked.json()["schedule"]["remaining_today"] == 5
    again = await client.put(mark, headers=auth_headers, json={"done": True})
    assert again.json() == checked.json()
    assert (await client.get(path, headers=auth_headers)).json() == checked.json()
    url = "/api/v1/lectures/" + first["lecture_id"] + "/quiz"
    quiz_id = (await client.get(url, headers=auth_headers)).json()["id"]
    answers = {"attempt_id": str(uuid4()), "quiz_id": quiz_id, "answers": [1]}
    response = await client.post(url + "/attempts", headers=auth_headers, json=answers)
    assert response.json()["score"] == 100
    after = (await client.get(path, headers=auth_headers)).json()
    assert after["schedule"]["mistakes"] == 0
    assert after["schedule"]["completed"] == checked.json()["schedule"]["completed"]
    assert all(
        t["lecture_id"] != first["lecture_id"] for t in _tasks(after) if t["kind"] != "recap"
    )
    stale = path + "/tasks/" + retake["id"]
    assert (await client.put(stale, headers=auth_headers, json={"done": True})).status_code == 409
    new_date = (date.fromisoformat(plan["exam_date"]) + timedelta(days=7)).isoformat()
    updated = {**_preferences(selection), "exam_date": new_date, "minutes_per_day": 5}
    moved = (await client.put(path, headers=auth_headers, json=updated)).json()
    assert moved["schedule"]["completed"] == after["schedule"]["completed"]
    assert all(d["date"] > moved["schedule"]["today"] for d in moved["schedule"]["days"])
    for _ in range(2):
        unchecked = await client.put(mark, headers=auth_headers, json={"done": False})
        assert unchecked.json()["schedule"]["completed"] == []
        assert all(t["kind"] != "mistake" for t in _tasks(unchecked.json()))
    # A new unsuccessful attempt creates new targeted work, even for the same question.
    retry = {**answers, "answers": [0], "attempt_id": str(uuid4())}
    await client.post(url + "/attempts", headers=auth_headers, json=retry)
    fresh = _tasks((await client.get(path, headers=auth_headers)).json())[0]
    assert fresh["kind"] == "mistake" and fresh["id"] != first["id"]


@pytest.mark.usefixtures("publish", "completion")
async def test_collection_attempt_and_card_progress_update_only_the_planned_materials(
    client: AsyncClient, auth_headers: dict, selection: dict, factory: Factory, settings: Settings
) -> None:
    settings.smart_plan_min_plan = "free"
    exam = await _start(client, auth_headers, selection)
    body = {**_preferences(selection), "exam_id": str(exam), "minutes_per_day": 20}
    assert (await client.post(PATH, headers=auth_headers, json=body)).status_code == 404
    await process_exam(exam, factory, settings)
    catalog = (await client.get(PATH, headers=auth_headers)).json()
    assert catalog["sources"][-1]["exam_id"] == str(exam)
    plan = (await client.post(PATH, headers=auth_headers, json=body)).json()
    assert plan["source"] == "exam"
    path = PATH + "/" + plan["id"]
    exam_path = f"/api/v1/exams/{exam}"
    answers = {"attempt_id": str(uuid4()), "answers": [1, 1]}
    graded = await client.post(exam_path + "/attempts", json=answers, headers=auth_headers)
    card = next(c for c in graded.json()["materials"]["cards"] if not c["studied"])
    changed = (await client.get(path, headers=auth_headers)).json()
    assert TWO["recommendation"] in _tasks(changed)[0]["title"]
    assert any(t["kind"] == "cards" for t in _tasks(changed))
    url = f"/api/v1/lectures/{card['lecture_id']}/cards/{card['id']}"
    assert (await client.put(url, headers=auth_headers, json={"studied": True})).status_code == 200
    retake = {"attempt_id": str(uuid4()), "answers": [1, 0]}
    await client.post(exam_path + "/attempts", json=retake, headers=auth_headers)
    refreshed = (await client.get(path, headers=auth_headers)).json()
    assert [t["kind"] for t in _tasks(refreshed)] == ["recap"]
    other = await register_and_login(client, "another@example.com")
    headers = {"Authorization": f"Bearer {other['access_token']}"}
    assert (await client.post(PATH, headers=headers, json=body)).status_code == 404


async def test_short_budget_exam_day_expiry_and_retake_date(
    client: AsyncClient,
    auth_headers: dict,
    settings: Settings,
    selection: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.smart_plan_min_plan = "free"
    today = date(2027, 7, 1)
    monkeypatch.setattr("app.api.smart_plan.local_date", lambda zone: today)
    exam = today + timedelta(days=1)
    prefs = {**_body(selection), "exam_date": exam.isoformat(), "minutes_per_day": 5}
    plan = (await client.post(PATH, headers=auth_headers, json=prefs)).json()
    assert len(_tasks(plan)) == 1 and plan["schedule"]["unscheduled"] > 0
    path = PATH + "/" + plan["id"]
    today = exam
    ready = (await client.get(path, headers=auth_headers)).json()
    assert [t["kind"] for t in _tasks(ready)] == ["mistake"]
    assert ready["schedule"]["days"][0]["date"] == today.isoformat()
    task = path + "/tasks/" + _tasks(ready)[0]["id"]
    done = (await client.put(task, headers=auth_headers, json={"done": True})).json()
    assert done["schedule"]["days"] == []
    assert done["schedule"]["unscheduled"] == 0
    today += timedelta(days=1)
    expired = (await client.get(path, headers=auth_headers)).json()
    assert expired["schedule"]["days"] == []
    assert expired["schedule"]["completed"] == done["schedule"]["completed"]
    updated = {**_preferences(selection), "exam_date": today.isoformat(), "minutes_per_day": 90}
    retake = (await client.put(path, headers=auth_headers, json=updated)).json()
    assert retake["schedule"]["completed"] == expired["schedule"]["completed"]
    assert retake["schedule"]["remaining_today"] == 10
    assert [t["kind"] for t in _tasks(retake)] == ["recap"]
    assert (await client.post(PATH, headers=auth_headers, json=prefs)).status_code == 422


@pytest.mark.parametrize("results", [(), (2,)])
async def test_legacy_notes_only_offer_a_quiz_if_the_saved_one_is_readable(
    client: AsyncClient, auth_headers: dict, factory: Factory, results: tuple[int, ...]
) -> None:
    lecture, _ = await _lecture(factory, results=results)
    path = f"/api/v1/lectures/{lecture}"
    for blank in (False, True):
        if blank:
            async with factory.begin() as session:
                session.add(
                    Transcription(file_id=lecture, raw_text="", clean_text="  ", timestamps_json=[])
                )
        item = (await client.get(path, headers=auth_headers)).json()
        assert item["summary"]["flashcards"] and item["notes"]["text"]
        assert item["quiz_available"] is bool(results)
        saved = (await client.get(path + "/quiz", headers=auth_headers)).json()
        assert bool(saved) is item["quiz_available"]
        if saved:
            assert saved["latest"]["score"] == 50


async def test_invalid_input_and_legacy_unfiled_notes_with_no_transcript(
    client: AsyncClient, auth_headers: dict, settings: Settings, factory: Factory, selection: dict
) -> None:
    settings.smart_plan_min_plan = "free"
    for patch in (
        {"minutes_per_day": 4},
        {"minutes_per_day": 1441},
        {"minutes_per_day": True},
        {"exam_id": str(uuid4())},
        {"goal": "   "},
        {"goal": "a\0b"},
        {"timezone": "Outside/Timezone"},
        {"timezone": "../invalid"},
    ):
        response = await client.post(PATH, headers=auth_headers, json={**_body(selection), **patch})
        assert response.status_code == 422
    prefs = _preferences(selection)
    assert (await client.post(PATH, headers=auth_headers, json=prefs)).status_code == 409
    async with factory.begin() as session:
        user = await session.scalar(select(User.id))
        lecture = AudioFile(
            user_id=user,
            status=LectureStatus.completed,
            file_path="old.wav",
            filename="Оптика",
            summary=Summary(structured_markdown="Линзы", key_points_json=[]),
        )
        session.add(lecture)
    response = await client.post(PATH, headers=auth_headers, json=prefs)
    assert response.json()["source"] == "unfiled"
    assert [t["kind"] for t in _tasks(response.json())] == ["summary", "recap"]
    assert "Оптика" in _tasks(response.json())[0]["title"]
    tasks_url = PATH + "/" + response.json()["id"] + "/tasks/"
    for bad_body in ({"done": 1}, {"done": True, "title": "fake"}):
        bad = await client.put(tasks_url + str(uuid4()), headers=auth_headers, json=bad_body)
        assert bad.status_code == 422
    fake = await client.put(tasks_url + str(uuid4()), headers=auth_headers, json={"done": True})
    assert fake.status_code == 409
    async with factory.begin() as session:
        session.add(
            Transcription(file_id=lecture.id, raw_text="", clean_text=" \n\t ", timestamps_json=[])
        )
    path = PATH + "/" + response.json()["id"]
    reopened = (await client.get(path, headers=auth_headers)).json()
    assert [t["kind"] for t in _tasks(reopened)] == ["summary", "recap"]


async def test_goal_edit_on_same_date_keeps_history_and_adds_a_new_goal_check(
    client: AsyncClient, auth_headers: dict, settings: Settings, selection: dict
) -> None:
    settings.smart_plan_min_plan = "free"
    plan = (await client.post(PATH, headers=auth_headers, json=_body(selection))).json()
    path = PATH + "/" + plan["id"]
    recap = _tasks(plan)[-1]
    assert recap["kind"] == "recap"
    checked = await client.put(
        path + "/tasks/" + recap["id"], headers=auth_headers, json={"done": True}
    )
    assert checked.status_code == 200
    changed = {**_preferences(selection), "goal": "Выучить законы Кеплера"}
    updated = (await client.put(path, headers=auth_headers, json=changed)).json()
    assert updated["schedule"]["completed"][0]["id"] == recap["id"]
    assert _tasks(updated)[-1]["id"] != recap["id"]
    assert changed["goal"] in _tasks(updated)[-1]["title"]


async def test_latest_oral_grade_and_new_summary_do_not_replay_stale_mistakes(
    client: AsyncClient, auth_headers: dict, settings: Settings, factory: Factory, selection: dict
) -> None:
    settings.smart_plan_min_plan = "free"
    result = (await client.post(PATH, headers=auth_headers, json=_body(selection))).json()
    path = PATH + "/" + result["id"]
    lecture_id = UUID(selection["lecture_ids"][1])
    async with factory.begin() as session:
        version = await session.scalar(select(Summary.id).where(Summary.file_id == lecture_id))
        owner = await session.scalar(select(User.id))
    for index, (grade, summary_id, expect) in enumerate(
        [(3, version, True), (5, uuid4(), True), (5, version, False)]
    ):
        async with factory.begin() as session:
            session.add(
                SmartOralExam(
                    user_id=owner,
                    request_id=uuid4(),
                    subject_name="Астрономия",
                    subject_id=UUID(selection["subject_id"]),
                    lecture_id=lecture_id,
                    summary_id=summary_id,
                    ticket="Расскажи о сутках",
                    difficulty="normal",
                    feedback={"grade": grade, "missed": "Уточни длительность суток."},
                    completed_at=datetime.now(UTC) + timedelta(seconds=index),
                )
            )
        result = (await client.get(path, headers=auth_headers)).json()
        assert any(t["kind"] == "oral" for t in _tasks(result)) == expect


def test_time_budget_and_goal_focus_for_long_courses() -> None:
    today = date(2027, 1, 1)
    items = [
        Lesson(uuid4(), uuid4(), Topic(f"Тема {n}", [], False, 6), None, True, [])
        for n in range(100)
    ]
    items[-1].points.append("Орбитальные скорости")
    plan = SmartPlan(
        id=uuid4(),
        goal="Изучить орбитальную скорость",
        exam_date=today + timedelta(days=15),
        minutes_per_day=17,
    )
    result = schedule(plan, items, [], today)
    assert result.days[0].tasks[0].lecture_id == items[-1].id
    assert all(sum(task.minutes for task in day.tasks) <= 17 for day in result.days)
    assert result.unscheduled == 301 - 15 * 3


@pytest.mark.postgres
async def test_parallel_retries_create_one_plan_and_one_mark(
    client: AsyncClient, postgres_factory: Factory, settings: Settings
) -> None:
    async def session_override() -> AsyncIterator[AsyncSession]:
        async with postgres_factory() as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    settings.smart_plan_min_plan = "free"
    tokens = await register_and_login(client)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    body = _body(await _seed(postgres_factory))
    results = await asyncio.gather(
        *(client.post(PATH, headers=headers, json=body) for _ in range(2))
    )
    assert all(r.status_code == 200 for r in results)
    assert results[0].json() == results[1].json()
    plan = results[0].json()
    mark = PATH + "/" + plan["id"] + "/tasks/" + _tasks(plan)[0]["id"]
    checked = await asyncio.gather(
        *(client.put(mark, headers=headers, json={"done": True}) for _ in range(2))
    )
    assert checked[0].json() == checked[1].json()
    assert len(checked[0].json()["schedule"]["completed"]) == 1
