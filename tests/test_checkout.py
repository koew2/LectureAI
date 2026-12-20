"""Cross the HTTP, worker and payment boundaries with isolated local fixtures."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient, Response
from pydantic import SecretStr, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.billing_models import SandboxAccount
from app.checkout_models import Payment, Quote
from app.core.config import Settings
from app.models import AudioFile, User
from app.services.ai import AIUnavailable
from app.services.checkout import reconcile_payments
from app.services.processing import process_lecture
from app.services.transcription import FasterWhisperTranscriber, Transcript
from app.services.yookassa import Confirmation, ProviderUnavailable
from tests.conftest import register_and_login
from tests.test_processing import study_notes

Factory = async_sessionmaker[AsyncSession]
API = "/api/v1/billing"
FILES = "/api/v1/lectures"


@pytest.fixture
async def demo(
    client: AsyncClient,
    settings: Settings,
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncClient:
    settings.billing_mode = "demo"
    client.headers.update(auth_headers)
    monkeypatch.setattr(FasterWhisperTranscriber, "measure_seconds", lambda *_: 60.01)
    return client


def test_sandbox_cannot_be_enabled_on_normal_database(settings: Settings) -> None:
    config = settings.model_dump()
    config.update(database_url="postgresql+asyncpg://localhost/eduflow", billing_mode="demo")
    with pytest.raises(ValidationError, match="dedicated database"):
        Settings(_env_file=None, **config)
    config["database_url"] += "_demo_sandbox"
    assert Settings(_env_file=None, **config).billing_mode == "demo"
    config["billing_mode"] = "yookassa_test"
    with pytest.raises(ValidationError, match="dedicated database"):
        Settings(_env_file=None, **config)
    config.update(
        database_url="postgresql+asyncpg://localhost/qa_yookassa_test_sandbox",
        yookassa_shop_id="123",
        yookassa_return_url="https://example.com/",
    )
    config.pop("yookassa_secret_key")
    with pytest.raises(ValidationError, match="test shop"):
        Settings(_env_file=None, **config, yookassa_secret_key="not-a-test-key")
    assert (
        Settings(_env_file=None, **config, yookassa_secret_key="test_mock").billing_mode
        == "yookassa_test"
    )


async def _upload(client: AsyncClient, data: bytes = b"sample") -> str:
    response = await client.post(f"{FILES}/upload", files={"file": ("earth.wav", data)})
    assert response.status_code == 202, response.text
    return str(response.json()["id"])


async def _account(client: AsyncClient) -> dict[str, Any]:
    response = await client.get(f"{API}/account")
    assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"]
    return dict(response.json())


async def _buy(
    client: AsyncClient, file_id: str | None = None, price: int | None = None
) -> Response:
    return await client.post(
        f"{API}/payments",
        json={
            "product": "single" if file_id else "student",
            "quote_id": file_id,
            "request_id": str(uuid4()),
            "price": price if price is not None else (49 if file_id else 199),
        },
    )


async def _confirm(client: AsyncClient, payment: str, outcome: str = "success") -> str:
    response = await client.post(f"{API}/payments/{payment}/simulate", json={"outcome": outcome})
    assert response.status_code == 200, response.text
    return str(response.json()["status"])


async def _work(
    factory: Factory,
    settings: Settings,
    file_id: str,
    *,
    fail: bool = False,
    language: str = "ru",
    probability: float = 1,
) -> None:
    speech = Mock()
    speech.transcribe.return_value = Transcript("Пример", 60.01, [], language, probability)
    ai = Mock()
    ai.generate_notes = AsyncMock(
        return_value=study_notes(), side_effect=AIUnavailable if fail else None
    )
    await process_lecture(UUID(file_id), factory, speech, ai, settings)


async def test_off_keeps_sandbox_and_test_prices_private(
    client: AsyncClient, auth_headers: dict[str, str]
) -> None:
    assert (await client.get(f"{API}/plans")).json() == {"mode": "off", "plans": []}
    client.headers.update(auth_headers)
    assert (await client.get(f"{API}/account")).status_code == 404
    assert (await _buy(client)).status_code == 404
    assert (
        await client.post(f"{API}/payments/{uuid4()}/simulate", json={"outcome": "success"})
    ).status_code == 404


async def test_no_client_price_override_no_cross_account_payment_or_start(
    demo: AsyncClient, queue: Mock
) -> None:
    assert (await _buy(demo, price=1)).status_code == 409
    file_id = await _upload(demo)
    assert (await _buy(demo, file_id, price=1)).status_code == 409
    order = (await _buy(demo, file_id)).json()
    other = await register_and_login(demo, "other@example.com")
    demo.headers["authorization"] = f"Bearer {other['access_token']}"
    account = await _account(demo)
    assert not account["payments"] and not account["quotes"] and not account["history"]
    assert (await demo.post(f"{API}/quotes/{file_id}/start")).status_code == 404
    assert (await _buy(demo, file_id)).status_code == 404
    for route in ["simulate", "refresh"]:
        response = await demo.post(
            f"{API}/payments/{order['id']}/{route}", json={"outcome": "success"}
        )
        assert response.status_code == 404
    assert await _upload(demo) != file_id
    queue.assert_not_called()


@pytest.mark.parametrize("plan", ["student", "pro"])
async def test_existing_students_can_buy_tools_without_losing_unmetered_access(
    demo: AsyncClient,
    factory: Factory,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    plan: str,
) -> None:
    async with factory.begin() as session:
        owner = await session.scalar(select(User.id))
        session.add(SandboxAccount(user_id=owner, existing=True))

    account = await _account(demo)
    assert account["unlimited"] and account["plan"] == "free"
    assert not (await demo.get("/api/v1/exams")).json()["can_create"]
    file_id = await _upload(demo)
    assert (await _buy(demo, file_id)).status_code == 409
    prices = (await demo.get(f"{API}/plans")).json()["plans"]
    price = next(p["price"] for p in prices if p["id"] == plan)
    for kind in ("activate", "renew"):
        order = await demo.post(
            f"{API}/payments", json={"product": plan, "price": price, "request_id": str(uuid4())}
        )
        assert order.status_code == 200
        assert await _confirm(demo, order.json()["id"]) == "succeeded"
        account = await _account(demo)
        assert account["unlimited"] and account["plan"] == plan
        assert account["history"][0]["kind"] == kind
        assert (await demo.get("/api/v1/exams")).json()["can_create"] == (plan == "pro")

    assert (await _buy(demo, file_id)).status_code == 409
    assert (await demo.post(f"{API}/quotes/{file_id}/start")).status_code == 202
    await _work(factory, settings, file_id)
    monkeypatch.setattr("app.api.lectures.AIService.answer_question", AsyncMock(return_value="OK"))
    assert (
        await demo.post(f"{FILES}/{file_id}/chat", json={"question": "Что?"})
    ).status_code == 200
    current = await _account(demo)
    assert current["questions_available"] == current["questions_limit"]
    assert [entry["kind"] for entry in current["history"]] == ["renew", "activate"]
    expiry = datetime.fromisoformat(current["period_end"])
    monkeypatch.setattr("app.services.billing._now", lambda: expiry)
    expired = await _account(demo)
    assert expired["unlimited"] and expired["plan"] == "free"
    assert not (await demo.get("/api/v1/exams")).json()["can_create"]


async def test_material_priority_tracks_the_active_plan_on_upload_and_retry(
    demo: AsyncClient,
    factory: Factory,
    settings: Settings,
    queue: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order = await demo.post(
        f"{API}/payments",
        json={"product": "pro", "price": settings.billing_pro_price, "request_id": str(uuid4())},
    )
    assert await _confirm(demo, order.json()["id"]) == "succeeded"
    uploaded = await demo.post(
        "/api/v1/materials/upload", files={"file": ("notes.txt", b"One day is 24 hours.")}
    )
    assert uploaded.status_code == 202
    file_id = UUID(uploaded.json()["id"])
    queue.assert_called_once_with(file_id, priority=True)

    ai = Mock()
    ai.generate_notes = AsyncMock(return_value=study_notes())
    await process_lecture(file_id, factory, Mock(), ai, settings)
    queue.reset_mock()
    assert (await demo.post(f"{FILES}/{file_id}/retry", json={})).status_code == 202
    queue.assert_called_once_with(file_id, priority=True)

    await process_lecture(file_id, factory, Mock(), ai, settings)
    expiry = datetime.fromisoformat((await _account(demo))["period_end"])
    monkeypatch.setattr("app.services.billing._now", lambda: expiry)
    queue.reset_mock()
    assert (await demo.post(f"{FILES}/{file_id}/retry", json={})).status_code == 202
    queue.assert_called_once_with(file_id)
    assert [entry["kind"] for entry in (await _account(demo))["history"]] == ["activate"]


async def test_balance_stays_readable_when_rate_limiter_is_down(
    demo: AsyncClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.main import app

    settings.rate_limit_enabled = True
    monkeypatch.setattr(app.state, "rate_limiter", None, raising=False)
    assert (await _account(demo))["minutes_available"] == 30
    assert (await _buy(demo)).status_code == 503
    assert not (await _account(demo))["payments"]


async def test_duration_ceiling_and_expiry(
    demo: AsyncClient,
    factory: Factory,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(FasterWhisperTranscriber, "measure_seconds", lambda *_: 5400.0000625)
    long_id = await _upload(demo)
    info = (await _account(demo))["quotes"][0]
    assert not info["single_available"] and info["minutes"] == 91
    assert (await _buy(demo, long_id)).status_code == 422
    assert (await demo.post(f"{API}/quotes/{long_id}/start")).status_code == 402
    monkeypatch.setattr(FasterWhisperTranscriber, "measure_seconds", lambda *_: 5400)
    accepted = await _upload(demo, b"90 minutes")
    assert (await _buy(demo, accepted)).status_code == 200
    async with factory.begin() as s:
        for id_ in (long_id, accepted):
            quote = await s.get(Quote, UUID(id_))
            assert quote
            quote.expires_at = datetime.now(UTC) - timedelta(seconds=30)
    await reconcile_payments(factory, settings)
    assert (await demo.post(f"{API}/quotes/{long_id}/start")).status_code == 404
    assert not (settings.upload_dir / f"{long_id}.wav").exists()
    assert (settings.upload_dir / f"{accepted}.wav").exists()


async def test_single_fault_cancel_requote_and_one_success(
    demo: AsyncClient,
    factory: Factory,
    settings: Settings,
    queue: Mock,
) -> None:
    file_id = await _upload(demo)
    first = (await _buy(demo, file_id)).json()["id"]
    assert await _confirm(demo, first) == "authorized"
    with pytest.raises(AIUnavailable):
        await _work(factory, settings, file_id, fail=True)
    assert (await _account(demo))["payments"][0]["status"] == "canceling"
    assert (await demo.post(f"{FILES}/{file_id}/retry", json={})).status_code == 409
    await reconcile_payments(factory, settings)
    assert await _confirm(demo, first) == "canceled"
    retry = await demo.post(f"{FILES}/{file_id}/retry", json={})
    assert retry.json()["minutes"] == 2
    second = (await _buy(demo, file_id)).json()["id"]
    assert await _confirm(demo, second) == "authorized"
    await _work(factory, settings, file_id)
    private = (await demo.get(f"{FILES}/{file_id}")).json()
    assert (
        private["status"] == "processing"
        and not private["summary"]
        and not private["transcription"]
    )
    assert (await demo.get(f"{FILES}/{file_id}/summary.pdf")).status_code == 409
    await reconcile_payments(factory, settings)
    await reconcile_payments(factory, settings)
    data = await _account(demo)
    assert [p["status"] for p in data["payments"]] == ["succeeded", "canceled"]
    assert data["minutes_available"] == 30 and not data["history"]
    assert (await demo.get(f"{FILES}/{file_id}")).json()["summary"]
    assert (await demo.post(f"{FILES}/{file_id}/retry", json={"language": "en"})).status_code == 202
    await _work(factory, settings, file_id)
    assert (await _account(demo))["payments"] == data["payments"]
    assert not (await _account(demo))["history"]
    assert queue.call_count == 3


async def test_minute_release_language_review_chat_and_renewal(
    demo: AsyncClient,
    factory: Factory,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.billing_free_minutes = 2
    settings.billing_free_questions = 1
    file_id = await _upload(demo)
    assert (await demo.post(f"{API}/quotes/{file_id}/start")).status_code == 202
    await _work(factory, settings, file_id, probability=0.1)
    assert (await demo.get(f"{FILES}/{file_id}")).json()["status"] == "needs_review"
    assert (await _account(demo))["minutes_reserved"] == 2
    retry = f"{FILES}/{file_id}/retry"
    assert (await demo.post(retry, json={"confirm_language": True})).status_code == 202
    with pytest.raises(AIUnavailable):
        await _work(factory, settings, file_id, fail=True)
    assert (await _account(demo))["minutes_available"] == 2
    assert (await demo.post(retry, json={})).status_code == 202
    await _work(factory, settings, file_id)
    assert (await demo.post(retry, json={"language": "ru"})).status_code == 202
    await _work(factory, settings, file_id)
    data = await _account(demo)
    assert data["minutes_available"] == 0 and data["minutes_reserved"] == 0
    assert [e["kind"] for e in data["history"]] == ["charge", "reserve", "release", "reserve"]
    chat = f"{FILES}/{file_id}/chat"
    answer = AsyncMock(side_effect=[AIUnavailable, "OK", "OK"])
    monkeypatch.setattr("app.api.lectures.AIService.answer_question", answer)
    for expected in [503, 200, 402]:
        assert (await demo.post(chat, json={"question": "Test?"})).status_code == expected
    assert answer.await_count == 2
    assert (await _account(demo))["questions_available"] == 0
    for expected_minutes in [900, 1800]:
        payment = (await _buy(demo)).json()["id"]
        assert await _confirm(demo, payment) == "succeeded"
        data = await _account(demo)
        assert data["minutes_available"] == expected_minutes
        assert data["questions_available"] == 49
    assert (await demo.post(chat, json={"question": "Test?"})).status_code == 200


async def test_webhook_rechecks_provider_even_after_timeout_and_ignores_forged_status(
    demo: AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.billing_mode = "yookassa_test"
    settings.yookassa_secret_key = SecretStr("test_mock")
    callback = f"{API}/yookassa/notifications"
    event = {"type": "notification", "event": "payment.succeeded", "object": {"id": "foreign"}}
    fetch = AsyncMock(
        side_effect=[
            ProviderUnavailable,
            Confirmation("pending", "bound"),
            Confirmation("pending", "bound"),
            Confirmation("succeeded", "bound"),
        ]
    )
    monkeypatch.setattr("app.services.checkout.verify_payment", fetch)
    assert (await _buy(demo)).status_code == 503
    order = (await _account(demo))["payments"][0]
    assert (
        await demo.post(f"{API}/payments/{order['id']}/simulate", json={"outcome": "success"})
    ).status_code == 404
    assert (await demo.post(f"{API}/payments/{order['id']}/refresh")).status_code == 200
    assert (await demo.post(callback, json=event)).status_code == 200
    assert fetch.await_count == 2
    event["object"] = {"id": "bound", "status": "succeeded", "paid": True}
    assert (await demo.post(callback, json=event)).status_code == 200
    assert (await _account(demo))["plan"] == "free"
    settings.billing_student_minutes = 500
    event["event"] = "payment.canceled"
    for _ in range(2):
        assert (await demo.post(callback, json=event)).status_code == 200
    data = await _account(demo)
    assert fetch.await_count == 4 and data["minutes_available"] == 900 and len(data["history"]) == 1


@pytest.mark.parametrize("stage", ["processing", "capture"])
async def test_provider_revokes_authorization_and_no_unpaid_notes_escape(
    demo: AsyncClient,
    settings: Settings,
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    settings.billing_mode = "yookassa_test"
    fetch = AsyncMock(
        side_effect=[
            Confirmation("pending", "remote"),
            Confirmation("waiting_for_capture", "remote"),
            Confirmation("canceled", "remote"),
        ]
    )
    monkeypatch.setattr("app.services.checkout.verify_payment", fetch)
    file_id = await _upload(demo)
    order = (await _buy(demo, file_id)).json()
    path = f"{API}/payments/{order['id']}/refresh"
    assert (await demo.post(path)).json()["status"] == "authorized"
    if stage == "capture":
        await _work(factory, settings, file_id)
    assert (await demo.post(path)).json()["status"] == "canceled"
    await _work(factory, settings, file_id)
    lecture = (await demo.get(f"{FILES}/{file_id}")).json()
    assert lecture["status"] == "failed" and not lecture["summary"] and not lecture["transcription"]
    assert (await demo.get(f"{FILES}/{file_id}/summary.docx")).status_code == 409
    async with factory() as s:
        row = await s.get(AudioFile, UUID(file_id))
        assert row and not row.awaiting_capture and row.processing_token is None
        payment = await s.get(Payment, UUID(order["id"]))
        assert payment and payment.next_check_at is None


async def test_abandoned_review_and_interrupted_tutor_release_once(
    demo: AsyncClient, settings: Settings, factory: Factory
) -> None:
    from app.billing_models import SandboxQuestion
    from app.services.billing import reserve_question

    file_id = await _upload(demo)
    assert (await demo.post(f"{API}/quotes/{file_id}/start")).status_code == 202
    await _work(factory, settings, file_id, probability=0.1)
    response = (await demo.get(f"{FILES}/{file_id}")).json()
    assert response["review_sample"] and response["transcription"] is None
    async with factory.begin() as s:
        row = await s.get(AudioFile, UUID(file_id))
        assert row and row.user_id and row.next_dispatch_at
        row.next_dispatch_at = datetime.now(UTC) - timedelta(seconds=30)
        question = await reserve_question(s, settings, row.user_id)
        held = await s.get(SandboxQuestion, question)
        assert held
        held.created_at = datetime.now(UTC) - timedelta(hours=1)
    await reconcile_payments(factory, settings)
    await reconcile_payments(factory, settings)
    data = await _account(demo)
    assert [op["kind"] for op in data["history"]] == ["release", "reserve"]
    assert data["minutes_available"] == 30
    async with factory() as s:
        released = await s.get(SandboxQuestion, question)
        assert released and released.state == "released"
    retry = await demo.post(f"{FILES}/{file_id}/retry", json={"confirm_language": True})
    assert retry.status_code == 202
    await _work(factory, settings, file_id)
    data = await _account(demo)
    assert [op["kind"] for op in data["history"]] == ["charge", "reserve", "release", "reserve"]
    assert data["minutes_available"] == 28


async def test_demo_cannot_authorize_after_deadline(demo: AsyncClient, factory: Factory) -> None:
    payment_id = (await _buy(demo)).json()["id"]
    async with factory.begin() as s:
        row = await s.get(Payment, UUID(payment_id))
        assert row
        row.created_at = datetime.now(UTC) - timedelta(days=2)
    assert await _confirm(demo, payment_id) == "canceled"
    assert (await _account(demo))["plan"] == "free"


async def test_released_minutes_can_be_spent_elsewhere_before_single_retry(
    demo: AsyncClient, settings: Settings, factory: Factory
) -> None:
    settings.billing_free_minutes = 2
    first = await _upload(demo)
    assert (await demo.post(f"{API}/quotes/{first}/start")).status_code == 202
    with pytest.raises(AIUnavailable):
        await _work(factory, settings, first, fail=True)
    other = await _upload(demo, b"another file")
    assert (await demo.post(f"{API}/quotes/{other}/start")).status_code == 202
    await _work(factory, settings, other)
    assert (await _account(demo))["minutes_available"] == 0
    retry = await demo.post(f"{FILES}/{first}/retry", json={})
    assert retry.status_code == 202 and retry.json()["single_available"]
    assert (await demo.post(f"{API}/quotes/{first}/start")).status_code == 402
    payment = (await _buy(demo, first)).json()
    assert await _confirm(demo, payment["id"]) == "authorized"
    await _work(factory, settings, first)
    await reconcile_payments(factory, settings)
    data = await _account(demo)
    assert data["payments"][0]["status"] == "succeeded"
    assert data["minutes_used"] == 2
    assert [op["kind"] for op in data["history"]] == ["charge", "reserve", "release", "reserve"]


async def test_reupload_after_single_failure_honors_new_subject_and_language(
    demo: AsyncClient, settings: Settings, factory: Factory
) -> None:
    file_id = await _upload(demo)
    payment = (await _buy(demo, file_id)).json()
    assert await _confirm(demo, payment["id"]) == "authorized"
    with pytest.raises(AIUnavailable):
        await _work(factory, settings, file_id, fail=True)
    await reconcile_payments(factory, settings)
    subject = (await demo.post("/api/v1/subjects", json={"name": "Физика"})).json()["id"]
    response = await demo.post(
        f"{FILES}/upload",
        files={"file": ("copy.wav", b"sample")},
        data={"subject_id": subject, "language": "en"},
    )
    assert response.json()["id"] == file_id
    assert (await demo.post(f"{API}/quotes/{file_id}/start")).status_code == 202
    await _work(factory, settings, file_id, language="en")
    result = (await demo.get(f"{FILES}/{file_id}")).json()
    assert result["language"] == "en" and result["subject_id"] == subject
    data = await _account(demo)
    assert data["minutes_used"] == 2
    assert [p["status"] for p in data["payments"]] == ["canceled"]
