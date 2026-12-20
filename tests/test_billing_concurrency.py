"""Use separate PostgreSQL connections to exercise races at the HTTP boundary."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db import get_session
from app.main import app
from app.models import AudioFile, LectureProcessingResult, LectureStatus
from app.services.ai import AIService
from app.services.processing import process_lecture
from app.services.transcription import FasterWhisperTranscriber, Transcript
from tests.conftest import register_and_login
from tests.test_postgres import postgres_factory as postgres_factory
from tests.test_processing import study_notes

pytestmark = pytest.mark.postgres
Factory = async_sessionmaker[AsyncSession]
BILLING = "/api/v1/billing"
PAYMENTS = f"{BILLING}/payments"


@pytest.fixture
async def api(
    client: AsyncClient,
    settings: Settings,
    postgres_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncClient:
    async def session_override() -> AsyncIterator[AsyncSession]:
        async with postgres_factory() as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    settings.billing_mode = "demo"
    settings.billing_free_minutes = 2
    monkeypatch.setattr(FasterWhisperTranscriber, "measure_seconds", lambda self, path: 60.5)
    auth = await register_and_login(client)
    client.headers["Authorization"] = f"Bearer {auth['access_token']}"
    return client


def _order(settings: Settings, product: str, file_id: str | None = None) -> dict[str, Any]:
    return {
        "request_id": str(uuid4()),
        "product": product,
        "price": getattr(settings, f"billing_{product}_price"),
        "quote_id": file_id,
    }


async def _quote(api: AsyncClient, content: bytes = b"audio") -> str:
    response = await api.post("/api/v1/lectures/upload", files={"file": ("sample.wav", content)})
    assert response.status_code == 202, response.text
    assert response.json()["minutes"] == 2
    return str(response.json()["id"])


async def _account(api: AsyncClient) -> dict[str, Any]:
    response = await api.get(f"{BILLING}/account")
    assert response.status_code == 200, response.text
    return response.json()


async def _simulate(api: AsyncClient, payment_id: str, outcome: str = "success") -> Response:
    return await api.post(f"{PAYMENTS}/{payment_id}/simulate", json={"outcome": outcome})


async def test_parallel_orders_and_callbacks_grant_one_month(
    api: AsyncClient, settings: Settings
) -> None:
    order = _order(settings, "student")
    # Repeat a dropped HTTP request, plus a double-click with a different request ID.
    second_tab = _order(settings, "student")
    responses = await asyncio.gather(
        *(api.post(PAYMENTS, json=body) for body in [order, order, second_tab])
    )
    assert responses[0].status_code == responses[1].status_code
    assert {r.status_code for r in responses} == {200, 409}
    accepted = order if responses[0].status_code == 200 else second_tab
    payment_id = next(r.json()["id"] for r in responses if r.status_code == 200)
    assert {r.json()["id"] for r in responses if r.status_code == 200} == {payment_id}
    assert (await api.post(PAYMENTS, json=accepted)).json()["id"] == payment_id
    callbacks = await asyncio.gather(*(_simulate(api, payment_id) for _ in range(4)))
    assert all(r.status_code == 200 and r.json()["status"] == "succeeded" for r in callbacks)
    assert (await _simulate(api, payment_id, "cancel")).json()["status"] == "succeeded"
    # The accepted request still identifies this payment after confirmation.
    replay = await api.post(PAYMENTS, json=accepted)
    assert replay.status_code == 200 and replay.json()["id"] == payment_id
    changed = {**accepted, "product": "pro", "price": settings.billing_pro_price}
    assert (await api.post(PAYMENTS, json=changed)).status_code == 409
    data = await _account(api)
    assert data["plan"] == "student"
    assert data["minutes_available"] == settings.billing_student_minutes
    assert [entry["kind"] for entry in data["history"]] == ["activate"]
    assert len(data["payments"]) == 1


async def test_competing_plans_leave_one_pending_order_and_late_success_cannot_revive_it(
    api: AsyncClient, settings: Settings
) -> None:
    responses = await asyncio.gather(
        api.post(PAYMENTS, json=_order(settings, "student")),
        api.post(PAYMENTS, json=_order(settings, "pro")),
    )
    assert sorted(r.status_code for r in responses) == [200, 409]
    payment_id = next(r.json()["id"] for r in responses if r.status_code == 200)
    assert (await _simulate(api, payment_id, "cancel")).json()["status"] == "canceled"
    late = await asyncio.gather(*(_simulate(api, payment_id) for _ in range(3)))
    assert all(r.status_code == 200 and r.json()["status"] == "canceled" for r in late)
    data = await _account(api)
    assert data["plan"] == "free" and data["minutes_available"] == settings.billing_free_minutes
    assert not data["history"] and len(data["payments"]) == 1


async def test_parallel_starts_cannot_spend_the_same_last_minutes(
    api: AsyncClient, queue: Mock
) -> None:
    offers = [await _quote(api, b"first"), await _quote(api, b"second")]
    responses = await asyncio.gather(
        *(api.post(f"{BILLING}/quotes/{file_id}/start") for file_id in offers)
    )
    assert sorted(r.status_code for r in responses) == [202, 402]
    winner = next(r.json()["id"] for r in responses if r.status_code == 202)
    # A browser retries the winning start after losing the response.
    repeats = await asyncio.gather(
        *(api.post(f"{BILLING}/quotes/{winner}/start") for _ in range(3))
    )
    assert all(r.status_code == 202 and r.json()["id"] == winner for r in repeats)
    queue.assert_called_once_with(UUID(winner))
    data = await _account(api)
    assert data["minutes_available"] == 0 and data["minutes_reserved"] == 2
    assert [entry["kind"] for entry in data["history"]] == ["reserve"]
    assert {offer["id"] for offer in data["quotes"]} == set(offers) - {winner}
    assert len((await api.get("/api/v1/lectures")).json()) == 1


async def test_minutes_and_single_cannot_both_claim_one_upload(
    api: AsyncClient, settings: Settings, queue: Mock
) -> None:
    first, second = await asyncio.gather(_quote(api), _quote(api))
    assert first == second
    start, buy = await asyncio.gather(
        api.post(f"{BILLING}/quotes/{first}/start"),
        api.post(PAYMENTS, json=_order(settings, "single", second)),
    )
    assert (start.status_code, buy.status_code) in {(202, 409), (409, 200)}
    if buy.status_code == 200:
        assert (await _simulate(api, buy.json()["id"])).json()["status"] == "authorized"
    queue.assert_called_once_with(UUID(first))
    data = await _account(api)
    assert data["minutes_reserved"] == (2 if start.status_code == 202 else 0)
    assert len(data["payments"]) == (1 if buy.status_code == 200 else 0)
    assert not data["quotes"]


async def test_duplicate_authorization_and_capture_publish_one_paid_result(
    api: AsyncClient, settings: Settings, queue: Mock, postgres_factory: Factory
) -> None:
    file_id = await _quote(api)
    payload = _order(settings, "single", file_id)
    orders = await asyncio.gather(*(api.post(PAYMENTS, json=payload) for _ in range(2)))
    payment_id = orders[0].json()["id"]
    assert all(r.status_code == 200 and r.json()["id"] == payment_id for r in orders)
    authorized = await asyncio.gather(*(_simulate(api, payment_id) for _ in range(3)))
    assert all(r.status_code == 200 and r.json()["status"] == "authorized" for r in authorized)
    queue.assert_called_once_with(UUID(file_id))
    speech = Mock()
    speech.transcribe.return_value = Transcript("Text", 60.5, [])
    ai = Mock(spec=AIService)
    ai.generate_notes = AsyncMock(return_value=study_notes())
    await process_lecture(UUID(file_id), postgres_factory, speech, ai, settings)
    async with postgres_factory() as session:
        lecture = await session.get(AudioFile, UUID(file_id))
        assert lecture and lecture.awaiting_capture and lecture.status == LectureStatus.processing
        assert await session.scalar(select(LectureProcessingResult)) is None
    captures = await asyncio.gather(
        *(api.post(f"{PAYMENTS}/{payment_id}/refresh") for _ in range(3))
    )
    assert all(r.status_code == 200 and r.json()["status"] == "succeeded" for r in captures)
    assert (await api.post(PAYMENTS, json=_order(settings, "single", file_id))).status_code == 409
    reupload = await api.post("/api/v1/lectures/upload", files={"file": ("renamed.wav", b"audio")})
    assert reupload.status_code == 202
    assert reupload.json()["id"] == file_id and reupload.json()["status"] == "completed"
    queue.assert_called_once_with(UUID(file_id))
    async with postgres_factory() as session:
        lecture = await session.get(AudioFile, UUID(file_id))
        assert (
            lecture and not lecture.awaiting_capture and lecture.status == LectureStatus.completed
        )
        results = await session.scalars(select(LectureProcessingResult.successful))
        assert results.all() == [True]
    data = await _account(api)
    assert len(data["payments"]) == 1 and not data["history"]
    assert data["minutes_available"] == settings.billing_free_minutes
