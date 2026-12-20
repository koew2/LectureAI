"""Spaced repetition of existing cards and private, opt-in Telegram reminders."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from telegram.error import NetworkError

from app.core.config import Settings
from app.db import get_session
from app.main import app
from app.models import AudioFile, LectureStatus, User
from app.services.checkout import utc
from app.services.smart_review import DAY, queue, rate
from app.services.smart_review_reminders import notify_reviews, save_preferences
from app.services.telegram import TelegramService
from app.smart_review_models import ReviewAnswer, ReviewReminder
from tests.conftest import register_and_login
from tests.test_postgres import postgres_factory as postgres_factory
from tests.test_progress import _lecture
from tests.test_telegram import CHAT, link, reply
from tests.test_telegram import bot as bot
from tests.test_telegram import service as service

API = "/api/v1/smart/review"
REMINDER = API + "/reminder"
Factory = async_sessionmaker[AsyncSession]
OPT_IN = {"enabled": True, "time_zone": "Europe/Moscow", "send_time": "18:37"}


async def test_queue_is_private_and_skips_unavailable_or_recently_studied_cards(
    client: AsyncClient, auth_headers: dict[str, str], factory: Factory
) -> None:
    assert (await client.get(API)).status_code == 401
    data = (await client.get(API, headers=auth_headers)).json()
    assert data["total"] == 0 and data["card"] is None and not data["recent"]
    _, known = await _lecture(factory, studied=(True,))
    _, stale = await _lecture(factory, status=LectureStatus.processing)
    held, paid = await _lecture(factory)
    async with factory() as session:
        (await session.get(AudioFile, held)).awaiting_capture = True
        await session.commit()
    lecture_id, card_id = await _lecture(factory)
    other = await register_and_login(client, "other@example.com")
    other_headers = {"Authorization": f"Bearer {other['access_token']}"}
    _, foreign = await _lecture(factory, email="other@example.com")
    response = await client.get(API, headers=auth_headers)
    assert "no-store" in response.headers["cache-control"]
    data = response.json()
    assert data["total"] == 2 and data["due"] == 1
    assert data["card"]["id"] == str(card_id)
    assert data["card"]["lecture_id"] == str(lecture_id)
    assert data["card"]["version"] == 0 and not data["card"]["studied"]
    assert data["card"]["intervals"] == {"again": 10, "hard": DAY, "good": 3 * DAY, "easy": 7 * DAY}
    answer = {"version": 0, "rating": "good"}
    for denied, code in ((stale, 404), (paid, 404), (foreign, 404), (uuid4(), 404), (known, 409)):
        result = await client.post(f"{API}/{denied}/answers", headers=auth_headers, json=answer)
        assert result.status_code == code
    await client.post(f"{API}/{card_id}/answers", headers=auth_headers, json=answer)
    assert not (await client.get(API, headers=other_headers)).json()["recent"]


@pytest.mark.parametrize(
    ("rating", "delay", "studied"),
    [("again", 10, False), ("hard", DAY, False), ("good", DAY * 3, True), ("easy", DAY * 7, True)],
)
async def test_ratings_persist_once_and_cannot_be_submitted_early(
    client: AsyncClient,
    auth_headers: dict[str, str],
    factory: Factory,
    rating: str,
    delay: int,
    studied: bool,
) -> None:
    _, card = await _lecture(factory)
    endpoint = f"{API}/{card}/answers"
    body = {"version": 0, "rating": rating}
    assert (await client.post(endpoint, json=body)).status_code == 401
    for invalid in [{"version": False}, {"rating": "skip"}, {"version": -1}, {"time": 0}]:
        r = await client.post(endpoint, headers=auth_headers, json={**body, **invalid})
        assert r.status_code == 422
    first = await client.post(endpoint, headers=auth_headers, json=body)
    assert first.status_code == 200, first.text
    again = await client.post(endpoint, headers=auth_headers, json=body)
    assert again.status_code == 200
    history = first.json()["recent"]
    assert len(history) == 1 and history == again.json()["recent"]
    assert history[0]["question"] == "Q"
    changed = "again" if rating != "again" else "easy"
    for conflict in [{**body, "version": 1}, {**body, "rating": changed}]:
        r = await client.post(endpoint, headers=auth_headers, json=conflict)
        assert r.status_code == 409
    reloaded = (await client.get(API, headers=auth_headers)).json()
    assert reloaded["due"] == 0 and reloaded["card"] is None
    assert reloaded["recent"] == history and history[0]["rating"] == rating
    assert reloaded["next_at"] == history[0]["due_at"]
    due = datetime.fromisoformat(reloaded["next_at"])
    assert due - datetime.fromisoformat(history[0]["answered_at"]) == timedelta(minutes=delay)
    progress = (await client.get("/api/v1/progress", headers=auth_headers)).json()
    assert progress["studied_cards"] == int(studied)
    async with factory() as session:
        uid = await session.scalar(select(User.id))
        at_due = await queue(session, uid, ZoneInfo("UTC"), due)
        assert at_due.due == 1 and at_due.card.version == 1
        assert at_due.card.studied is studied
        intervals = at_due.card.intervals
        assert intervals["again"] == 10
        if studied:
            assert intervals["easy"] > intervals["good"] > intervals["hard"] > delay
        await rate(session, uid, card, 1, "again", due)
        assert await session.scalar(select(func.count()).select_from(ReviewAnswer)) == 2
        relearn = await queue(session, uid, ZoneInfo("UTC"), due + timedelta(minutes=10))
        assert relearn.card.version == 2 and not relearn.card.studied
        assert relearn.card.intervals["good"] == 3 * DAY


async def test_existing_progress_and_local_midnight(
    client: AsyncClient, auth_headers: dict[str, str], factory: Factory
) -> None:
    lecture, card = await _lecture(factory, studied=(True,))
    path = f"/api/v1/lectures/{lecture}/cards/{card}"
    now = datetime.now(UTC).replace(hour=20, minute=55) - timedelta(days=1)
    async with factory() as session:
        owner = await session.scalar(select(User.id))
        (await session.get(AudioFile, lecture)).updated_at = now - timedelta(days=4)
        await session.commit()
        initial = await queue(session, owner, ZoneInfo("Europe/Moscow"), now)
        assert initial.due == 1 and initial.card.studied
        await rate(session, owner, card, 0, "again", now)
        utc_today = await queue(session, owner, ZoneInfo("UTC"), now)
        assert utc_today.later_today == 1
        here = await queue(session, owner, ZoneInfo("Europe/Moscow"), now)
        assert here.later_today == 0 and here.answered_today == 1
        tomorrow = await queue(
            session, owner, ZoneInfo("Europe/Moscow"), now + timedelta(minutes=10)
        )
        assert tomorrow.answered_today == 0 and tomorrow.due == 1
    for _ in range(2):
        response = await client.put(path, headers=auth_headers, json={"studied": True})
        assert response.status_code == 200
    restored = (await client.get(API, headers=auth_headers)).json()
    assert restored["due"] == 0
    for _ in range(2):
        await client.put(path, headers=auth_headers, json={"studied": False})
    unmarked = (await client.get(API, headers=auth_headers)).json()
    assert unmarked["due"] == 1 and unmarked["card"]["version"] == 3
    assert len(unmarked["recent"]) == 1


@pytest.mark.parametrize("age_days", [1, 7])
async def test_editing_notes_preserves_legacy_card_schedule(
    client: AsyncClient, auth_headers: dict[str, str], factory: Factory, age_days: int
) -> None:
    lecture, _ = await _lecture(factory, studied=(True,))
    async with factory.begin() as session:
        record = await session.get(AudioFile, lecture)
        record.updated_at = datetime.now(UTC) - timedelta(days=age_days)
    path = f"/api/v1/lectures/{lecture}"
    initial = (await client.get(path, headers=auth_headers)).json()
    before = (await client.get(API, headers=auth_headers)).json()
    assert before["due"] == int(age_days >= 3)
    edited = await client.put(
        f"/api/v1/materials/{lecture}/notes",
        headers=auth_headers,
        json={"text": "# Мои заметки", "version": initial["notes"]["version"]},
    )
    assert edited.status_code == 200 and edited.json()["version"] != initial["notes"]["version"]
    current = (await client.get(path, headers=auth_headers)).json()
    assert current["notes"] == edited.json()
    assert current["updated_at"] == initial["updated_at"]
    after = (await client.get(API, headers=auth_headers)).json()
    assert after["due"] == before["due"] and after["next_at"] == before["next_at"]


async def test_retired_question_hidden_but_answer_history_preserved(
    client: AsyncClient, auth_headers: dict[str, str], factory: Factory
) -> None:
    lecture, card = await _lecture(factory)
    body = {"version": 0, "rating": "hard"}
    path = f"{API}/{card}/answers"
    assert (await client.post(path, headers=auth_headers, json=body)).status_code == 200
    restart = await client.post(
        f"/api/v1/lectures/{lecture}/retry", headers=auth_headers, json={"language": "en"}
    )
    assert restart.status_code == 202
    result = (await client.get(API, headers=auth_headers)).json()
    assert not result["total"] and not result["next_at"]
    assert len(result["recent"]) == 1 and result["recent"][0]["question"] is None
    assert (await client.post(path, headers=auth_headers, json=body)).status_code == 404


async def _next_time(factory: Factory) -> datetime:
    async with factory() as session:
        return utc(await session.scalar(select(ReviewReminder.next_at)))


async def test_private_reminders_opt_in_restricted_delivery_and_unlink(
    client: AsyncClient,
    auth_headers: dict[str, str],
    settings: Settings,
    factory: Factory,
    service: TelegramService,
    bot: AsyncMock,
) -> None:
    await _lecture(factory, studied=(False, False))
    assert (await client.get(REMINDER)).status_code == 401
    assert (await client.put(REMINDER, headers=auth_headers, json=OPT_IN)).status_code == 409
    await link(client, auth_headers, service)
    bot.send_message.reset_mock()
    initial = (await client.get(REMINDER, headers=auth_headers)).json()
    assert initial["linked"] and initial["allowed"] and not initial["enabled"]
    await notify_reviews(service, datetime.now(UTC))
    bot.send_message.assert_not_called()
    for invalid in [
        {"send_time": "24:01"},
        {"send_time": "18:60"},
        {"time_zone": "../zone"},
        {"time_zone": "Mars/Unknown"},
        {"enabled": 1},
        {"chat_id": CHAT},
    ]:
        r = await client.put(REMINDER, headers=auth_headers, json={**OPT_IN, **invalid})
        assert r.status_code == 422
    settings.telegram_test_chat_id = CHAT + 1
    assert (await client.put(REMINDER, headers=auth_headers, json=OPT_IN)).status_code == 403
    settings.telegram_test_chat_id = CHAT
    saved = await client.put(REMINDER, headers=auth_headers, json=OPT_IN)
    assert saved.status_code == 200 and saved.json()["enabled"]
    assert (await client.get(REMINDER, headers=auth_headers)).json() == saved.json()
    at = await _next_time(factory)
    assert (at.hour, at.minute) == (15, 37)
    await notify_reviews(service, at - timedelta(seconds=1))
    settings.telegram_test_chat_id = CHAT + 1
    await notify_reviews(service, at)
    bot.send_message.assert_not_called()
    settings.telegram_test_chat_id = CHAT
    await notify_reviews(service, at)
    await notify_reviews(service, at + timedelta(minutes=1))
    bot.send_message.assert_awaited_once()
    assert bot.send_message.call_args.kwargs["chat_id"] == CHAT
    assert bot.send_message.call_args.kwargs["protect_content"]
    assert "— 2." in reply(bot) and "/#study/smart/review" in reply(bot)
    await client.delete("/api/v1/telegram", headers=auth_headers)
    await link(client, auth_headers, service)
    bot.send_message.reset_mock()
    assert not (await client.get(REMINDER, headers=auth_headers)).json()["enabled"]
    await notify_reviews(service, at + timedelta(days=1))
    bot.send_message.assert_not_called()


async def test_reminders_skip_empty_late_disabled_and_ambiguous_network_retry(
    client: AsyncClient,
    auth_headers: dict[str, str],
    settings: Settings,
    factory: Factory,
    service: TelegramService,
    bot: AsyncMock,
) -> None:
    await link(client, auth_headers, service)
    bot.send_message.reset_mock()
    await client.put(REMINDER, headers=auth_headers, json=OPT_IN)
    await notify_reviews(service, await _next_time(factory))
    await _lecture(factory)
    await notify_reviews(service, await _next_time(factory) + timedelta(hours=8))
    bot.send_message.assert_not_called()
    bot.send_message.side_effect = NetworkError("delivery unknown")
    moment = await _next_time(factory)
    await notify_reviews(service, moment)
    await notify_reviews(service, moment + timedelta(minutes=2))
    bot.send_message.assert_awaited_once()
    settings.telegram_bot_username = ""
    r = await client.put(REMINDER, headers=auth_headers, json={**OPT_IN, "enabled": False})
    assert not r.json()["enabled"]
    settings.telegram_bot_username = "lecture_test_bot"
    await notify_reviews(service, moment + timedelta(days=1))
    bot.send_message.assert_awaited_once()


async def test_reminders_follow_local_time_across_dst_and_skip_changed_time_on_same_day(
    client: AsyncClient,
    auth_headers: dict[str, str],
    settings: Settings,
    factory: Factory,
    service: TelegramService,
    bot: AsyncMock,
) -> None:
    await link(client, auth_headers, service)
    await _lecture(factory)
    bot.send_message.reset_mock()
    before = datetime(2028, 3, 25, 16, tzinfo=UTC)
    async with factory() as session:
        uid = await session.scalar(select(User.id))
        await save_preferences(session, uid, settings, True, "18:00", "Europe/Berlin", before)
    first = before + timedelta(hours=1)
    assert await _next_time(factory) == first
    await notify_reviews(service, first)
    assert await _next_time(factory) == first + timedelta(hours=23)
    async with factory() as session:
        await save_preferences(session, uid, settings, True, "19:00", "Europe/Berlin", first)
    assert await _next_time(factory) == first + timedelta(days=1)
    await notify_reviews(service, first + timedelta(hours=1))
    bot.send_message.assert_awaited_once()
    async with factory() as session:
        (await session.get(User, uid)).is_active = False
        await session.commit()
    await notify_reviews(service, first + timedelta(days=1))
    bot.send_message.assert_awaited_once()


@pytest.mark.postgres
async def test_parallel_review_and_delivery_each_count_once(
    client: AsyncClient, postgres_factory: Factory, service: TelegramService, bot: AsyncMock
) -> None:
    async def override_session() -> AsyncIterator[AsyncSession]:
        async with postgres_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    service.factory = postgres_factory
    tokens = await register_and_login(client)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    await link(client, headers, service)
    bot.send_message.reset_mock()
    _, card = await _lecture(postgres_factory)
    await client.put(REMINDER, headers=headers, json=OPT_IN)
    at = await _next_time(postgres_factory)
    await asyncio.gather(*(notify_reviews(service, at) for _ in range(3)))
    bot.send_message.assert_awaited_once()
    responses = await asyncio.gather(
        *(
            client.post(
                f"{API}/{card}/answers", headers=headers, json={"version": 0, "rating": "good"}
            )
            for _ in range(3)
        )
    )
    assert all(r.status_code == 200 and len(r.json()["recent"]) == 1 for r in responses)
    async with postgres_factory() as session:
        assert await session.scalar(select(func.count()).select_from(ReviewAnswer)) == 1
