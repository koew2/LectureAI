"""Invitations go through the public registration, lecture and billing flows."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.billing_models import SandboxEntry
from app.core.config import Settings
from app.models import AudioFile, LectureStatus, User
from app.referral_models import Referral
from app.services import billing
from app.services.ai import AIUnavailable
from app.services.checkout import reconcile_payments
from app.services.referrals import referral_info
from app.services.transcription import FasterWhisperTranscriber
from tests.conftest import register_and_login
from tests.test_checkout import _account, _buy, _confirm, _upload, _work
from tests.test_postgres import postgres_factory as postgres_factory
from tests.test_trials import BROWSER, COOKIE, TRIALS
from tests.test_trials import limiter as limiter
from tests.test_trials import ready as ready

Factory = async_sessionmaker[AsyncSession]
REFERRALS = "/api/v1/referrals"
REGISTER = "/api/v1/auth/register"
BILLING = "/api/v1/billing"
FILES = "/api/v1/lectures"
DETAILS = {
    "email": "newcomer@example.org",
    "username": "Лена",
    "password": "StrongPassword123!",
    "password_confirmation": "StrongPassword123!",
}


async def dashboard(client: AsyncClient, headers: dict[str, str]) -> dict[str, Any]:
    result = await client.get(REFERRALS, headers=headers)
    assert result.status_code == 200 and "no-store" in result.headers["cache-control"]
    return dict(result.json())


@pytest.fixture
def demo(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Settings:
    settings.billing_mode = "demo"
    monkeypatch.setattr(FasterWhisperTranscriber, "measure_seconds", lambda *_: 60.01)
    return settings


async def invite(client: AsyncClient, inviter: dict[str, str]) -> dict[str, str]:
    info = await dashboard(client, inviter)
    body = {**DETAILS, "referral_code": info["code"]}
    assert (await client.post(REGISTER, json=body)).status_code == 204
    result = await client.post(f"{REGISTER}/confirm", json={**body, "code": "123456"})
    assert result.status_code == 201, result.text
    login = await client.post(
        "/api/v1/auth/login", data={"username": body["email"], "password": body["password"]}
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    client.headers.update(headers)
    return headers


async def assert_rewards(
    client: AsyncClient, inviter: dict[str, str], newcomer: dict[str, str], amount: int
) -> None:
    sender = await dashboard(client, inviter)
    assert sender["invited_count"] == 1
    assert sender["rewarded_count"] == int(amount > 0) and sender["earned_minutes"] == amount
    assert sender["received"] is None
    recipient = await dashboard(client, newcomer)
    assert bool(recipient["received"]["rewarded_at"]) is bool(amount)
    for headers in (inviter, newcomer):
        response = await client.get(f"{BILLING}/account", headers=headers)
        assert response.status_code == 200
        account = response.json()
        assert account["bonus_available"] == amount
        grants = [entry for entry in account["history"] if entry["kind"] == "referral"]
        assert len(grants) == int(amount > 0)
        if grants:
            grant = grants[0]
            assert grant["minutes"] == grant["bonus_minutes"] == amount
            assert grant["lecture_id"] is None and grant["filename"] is None
            assert "referral_id" not in grant


async def test_off_does_not_issue_codes(
    client: AsyncClient, auth_headers: dict[str, str], mail: Mock
) -> None:
    assert (await client.get(REFERRALS)).status_code == 401
    assert await dashboard(client, auth_headers) == {"enabled": False}
    mail.reset_mock()
    body = {**DETAILS, "referral_code": "a" * 32}
    assert (await client.post(REGISTER, json=body)).status_code == 400
    mail.assert_not_called()


async def test_only_new_verified_accounts_and_the_original_link_can_be_bound(
    client: AsyncClient, demo: Settings, auth_headers: dict[str, str], factory: Factory
) -> None:
    plans = (await client.get(f"{BILLING}/plans")).json()
    assert plans["referral_bonus_minutes"] == demo.referral_bonus_minutes == 60
    assert plans["referral_count_trial"] is demo.referral_count_trial is True
    assert [row["id"] for row in plans["plans"] if row["exams"]] == ["pro"]
    first = await dashboard(client, auth_headers)
    assert first["code"] == (await dashboard(client, auth_headers))["code"]
    stranger = await register_and_login(client, "other@example.org")
    other_headers = {"Authorization": f"Bearer {stranger['access_token']}"}
    other = await dashboard(client, other_headers)
    assert first["code"] != other["code"]
    body = {**DETAILS, "referral_code": first["code"]}
    for email in ("STUDENT@example.com", "other@example.org"):
        assert (await client.post(REGISTER, json={**body, "email": email})).status_code == 409
    bad = await client.post(REGISTER, json={**body, "referral_code": "a" * 32})
    assert bad.status_code == 400 and bad.json()["detail"] == "Invalid referral code"
    assert (await client.post(REGISTER, json=body)).status_code == 204
    confirm = f"{REGISTER}/confirm"
    assert (await client.post(confirm, json={**body, "code": "000000"})).status_code == 400
    tampered = {**body, "referral_code": other["code"], "code": "123456"}
    assert (await client.post(confirm, json=tampered)).status_code == 400
    async with factory() as session:
        assert await session.scalar(select(Referral)) is None
    # A fresh tab confirming the email code need not retain the referral parameter.
    verified = {**DETAILS, "code": "123456"}
    assert (await client.post(confirm, json=verified)).status_code == 201
    assert (await client.post(confirm, json=tampered)).status_code == 400
    stats = await dashboard(client, auth_headers)
    assert stats["invited_count"] == 1 and stats["rewarded_count"] == 0
    assert DETAILS["email"] not in str(stats) and DETAILS["username"] not in str(stats)
    assert await dashboard(client, other_headers) == other
    async with factory() as session:
        assert await session.scalar(select(SandboxEntry)) is None


async def test_logged_in_referrer_cannot_sign_up_through_own_link(
    client: AsyncClient, demo: Settings, auth_headers: dict[str, str]
) -> None:
    code = (await dashboard(client, auth_headers))["code"]
    login = await client.post(
        "/api/v1/auth/login",
        headers=BROWSER,
        data={"username": "student@example.com", "password": DETAILS["password"]},
    )
    assert login.status_code == 200
    body = {**DETAILS, "referral_code": code}
    assert (await client.post(REGISTER, json=body)).status_code == 400


async def test_worker_failure_retry_and_language_change_reward_both_once(
    client: AsyncClient, auth_headers: dict[str, str], factory: Factory, demo: Settings
) -> None:
    newcomer = await invite(client, auth_headers)
    await assert_rewards(client, auth_headers, newcomer, 0)
    demo.referral_bonus_minutes = 75  # Terms agreed at registration must be stable.
    file_id = await _upload(client)
    assert (await client.post(f"{BILLING}/quotes/{file_id}/start")).status_code == 202
    await _work(factory, demo, file_id, probability=0.1)
    await assert_rewards(client, auth_headers, newcomer, 0)
    retry = f"{FILES}/{file_id}/retry"
    assert (await client.post(retry, json={"confirm_language": True})).status_code == 202
    with pytest.raises(AIUnavailable):
        await _work(factory, demo, file_id, fail=True)
    await assert_rewards(client, auth_headers, newcomer, 0)
    assert (await _account(client))["minutes_available"] == 30
    assert (await client.post(retry, json={})).status_code == 202
    await _work(factory, demo, file_id)
    await _work(factory, demo, file_id)
    assert (await client.post(retry, json={"language": "en"})).status_code == 202
    await _work(factory, demo, file_id)
    assert await _upload(client) == file_id
    await assert_rewards(client, auth_headers, newcomer, 60)
    assert (await _account(client))["minutes_available"] == 88
    parent = (await client.get(f"{BILLING}/account", headers=auth_headers)).json()
    assert parent["minutes_available"] == parent["minutes_limit"] == 90
    assert (await client.get(f"{FILES}/{file_id}", headers=auth_headers)).status_code == 404


@pytest.mark.parametrize("eligible", [True, False])
async def test_only_claimed_preview_counts_and_retries_keep_its_origin(
    client: AsyncClient,
    auth_headers: dict[str, str],
    demo: Settings,
    factory: Factory,
    ready: UUID,
    eligible: bool,
) -> None:
    demo.referral_count_trial = eligible
    newcomer = await invite(client, auth_headers)
    demo.referral_count_trial = not eligible
    before = await dashboard(client, newcomer)
    assert before["received"]["count_trial"] is eligible
    await assert_rewards(client, auth_headers, newcomer, 0)
    url = f"{TRIALS}/{ready}/claim"
    replay = {**BROWSER, "Cookie": f"{COOKIE}={client.cookies[COOKIE]}"}
    assert (await client.post(url, headers={**BROWSER, "Cookie": ""})).status_code == 404
    await assert_rewards(client, auth_headers, newcomer, 0)
    assert (await client.post(url, headers=BROWSER)).status_code == 200
    assert (await client.post(url, headers=replay)).status_code == 404
    await assert_rewards(client, auth_headers, newcomer, 60 if eligible else 0)
    retry = f"{FILES}/{ready}/retry"
    assert (await client.post(retry, json={"language": "en"})).status_code == 202
    await _work(factory, demo, str(ready))
    await assert_rewards(client, auth_headers, newcomer, 60 if eligible else 0)
    file_id = await _upload(client)
    assert (await client.post(f"{BILLING}/quotes/{file_id}/start")).status_code == 202
    await _work(factory, demo, file_id)
    await assert_rewards(client, auth_headers, newcomer, 60)


async def test_single_purchase_waits_for_confirmed_capture(
    client: AsyncClient, auth_headers: dict[str, str], demo: Settings, factory: Factory
) -> None:
    newcomer = await invite(client, auth_headers)
    file_id = await _upload(client)
    payment = (await _buy(client, file_id)).json()["id"]
    assert await _confirm(client, payment) == "authorized"
    await _work(factory, demo, file_id)
    await assert_rewards(client, auth_headers, newcomer, 0)
    await reconcile_payments(factory, demo)
    await reconcile_payments(factory, demo)
    await assert_rewards(client, auth_headers, newcomer, 60)
    assert (await _account(client))["minutes_available"] == 90


async def test_worker_refunds_and_reuses_the_same_mixed_reservation(
    client: AsyncClient,
    auth_headers: dict[str, str],
    demo: Settings,
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await invite(client, auth_headers)
    first = await _upload(client)
    assert (await client.post(f"{BILLING}/quotes/{first}/start")).status_code == 202
    await _work(factory, demo, first)
    client.headers.update(auth_headers)
    monkeypatch.setattr(FasterWhisperTranscriber, "measure_seconds", lambda *_: 44 * 60 + 0.1)
    file_id = await _upload(client, b"long lecture")
    assert (await client.post(f"{BILLING}/quotes/{file_id}/start")).status_code == 202
    held = await _account(client)
    assert held["minutes_reserved"] == 45 and held["bonus_reserved"] == 15
    assert held["minutes_available"] == held["bonus_available"] == 45
    with pytest.raises(AIUnavailable):
        await _work(factory, demo, file_id, fail=True)
    restored = await _account(client)
    assert restored["bonus_available"] == 60 and restored["minutes_available"] == 90
    assert (await client.post(f"{FILES}/{file_id}/retry", json={})).status_code == 202
    await _work(factory, demo, file_id)
    await _work(factory, demo, file_id)
    spent = await _account(client)
    assert spent["minutes_used"] == 45 and spent["bonus_used"] == 15
    assert spent["minutes_available"] == spent["bonus_available"] == 45
    assert [(row["kind"], row["bonus_minutes"]) for row in spent["history"]] == [
        ("charge", 15),
        ("reserve", 15),
        ("release", 15),
        ("reserve", 15),
        ("referral", 60),
    ]


async def test_failure_after_writing_credits_rolls_back_both_with_the_lecture(
    client: AsyncClient,
    auth_headers: dict[str, str],
    demo: Settings,
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def interrupted(session: AsyncSession, settings: Settings, lecture: AudioFile) -> None:
        await billing.reward_for_lecture(session, settings, lecture)
        await session.flush()
        raise RuntimeError("interrupted publication")

    newcomer = await invite(client, auth_headers)
    file_id = await _upload(client)
    assert (await client.post(f"{BILLING}/quotes/{file_id}/start")).status_code == 202
    with monkeypatch.context() as context:
        context.setattr("app.services.checkout.reward_for_lecture", interrupted)
        with pytest.raises(RuntimeError, match="interrupted publication"):
            await _work(factory, demo, file_id)
    await assert_rewards(client, auth_headers, newcomer, 0)
    assert (await _account(client))["minutes_available"] == 30
    assert (await client.post(f"{FILES}/{file_id}/retry", json={})).status_code == 202
    await _work(factory, demo, file_id)
    await assert_rewards(client, auth_headers, newcomer, 60)


async def accounts(factory: Factory) -> tuple[UUID, UUID, UUID, UUID]:
    async with factory.begin() as session:
        parent = User(email="referrer@example.org", hashed_password="unused")
        student = User(email=DETAILS["email"], hashed_password="unused")
        session.add_all([parent, student])
        await session.flush()
        grant = Referral(
            referrer_id=parent.id, invitee_id=student.id, bonus_minutes=60, count_trial=True
        )
        first = AudioFile(user_id=student.id, file_path="a.wav", status=LectureStatus.completed)
        other = AudioFile(user_id=student.id, file_path="b.wav", status=LectureStatus.completed)
        session.add_all([grant, first, other])
        await session.flush()
        return parent.id, student.id, first.id, other.id


async def test_mixed_minutes_refund_expiry_and_renewal(
    factory: Factory, demo: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
    monkeypatch.setattr(billing, "_now", lambda: now)
    parent, _, first, _ = await accounts(factory)
    async with factory.begin() as session:
        lecture = await session.get(AudioFile, first)
        assert lecture
        await billing.reward_for_lecture(session, demo, lecture)
        upload = AudioFile(user_id=parent, file_path="long.wav")
        session.add(upload)
        await session.flush()
        for _ in range(2):
            await billing.reserve_minutes(session, demo, parent, upload.id, 40)
        info = await billing.account_info(session, demo, parent)
        assert info["plan_minutes_available"] == 0
        assert info["minutes_available"] == info["bonus_available"] == 50
        assert info["minutes_reserved"] == 40 and info["bonus_reserved"] == 10
        assert info["history"][0]["bonus_minutes"] == 10
        for _ in range(2):
            await billing.settle_minutes(session, demo, parent, upload.id, success=False)
        info = await billing.account_info(session, demo, parent)
        assert info["minutes_available"] == 90 and info["bonus_available"] == 60
        assert info["history"][0]["kind"] == "release"
        assert info["history"][0]["bonus_minutes"] == 10
        await billing.reserve_minutes(session, demo, parent, upload.id, 55)
    # Crossing a UTC month boundary must not free previously held bonuses.
    now += timedelta(minutes=2)
    async with factory.begin() as session:
        info = await billing.account_info(session, demo, parent)
        assert info["minutes_available"] == 65 and info["bonus_reserved"] == 25
        await billing.activate_plan(session, demo, parent, "student", uuid4(), minutes=20)
        for _ in range(2):
            await billing.settle_minutes(session, demo, parent, upload.id, success=True)
        info = await billing.account_info(session, demo, parent)
        assert info["bonus_reserved"] == 0 and info["bonus_used"] == 25
        assert info["minutes_available"] == 55 and info["bonus_available"] == 35
        next_upload = AudioFile(user_id=parent, file_path="mixed.wav")
        session.add(next_upload)
        await session.flush()
        await billing.reserve_minutes(session, demo, parent, next_upload.id, 25)
        await billing.activate_plan(session, demo, parent, "student", uuid4(), minutes=20)
        info = await billing.account_info(session, demo, parent)
        assert info["minutes_available"] == 50 and info["bonus_available"] == 30
        assert info["minutes_limit"] == 75 and info["plan_minutes_limit"] == 40
        assert info["bonus_reserved"] == 5 and info["minutes_reserved"] == 25
        now = info["period_end"]
        await billing.settle_minutes(session, demo, parent, next_upload.id, success=False)
        info = await billing.account_info(session, demo, parent)
        assert info["plan"] == "free" and info["minutes_available"] == 65
        assert info["bonus_used"] == 25 and info["bonus_available"] == 35
        assert info["plan_minutes_available"] == 30
        with pytest.raises(HTTPException) as exc:
            await billing.reserve_minutes(session, demo, parent, next_upload.id, 66)
        assert exc.value.status_code == 402


@pytest.mark.postgres
async def test_postgres_concurrent_first_publications_and_last_minutes(
    postgres_factory: Factory, demo: Settings
) -> None:
    parent, student, first, other = await accounts(postgres_factory)

    async def personal_link() -> str:
        async with postgres_factory.begin() as session:
            return str((await referral_info(session, demo, parent))["code"])

    async def publish(file_id: UUID) -> None:
        async with postgres_factory.begin() as session:
            lecture = await session.get(AudioFile, file_id, with_for_update=True)
            assert lecture
            await billing.reward_for_lecture(session, demo, lecture)

    async def spend(file_id: UUID) -> UUID | None:
        async with postgres_factory.begin() as session:
            try:
                await billing.reserve_minutes(session, demo, parent, file_id, 60)
            except HTTPException as exc:
                assert exc.status_code == 402
                return None
            return file_id

    async def settle(file_id: UUID) -> None:
        async with postgres_factory.begin() as session:
            await billing.settle_minutes(session, demo, parent, file_id, success=True)

    codes = await asyncio.gather(personal_link(), personal_link())
    assert len(set(codes)) == 1
    await asyncio.gather(publish(first), publish(other), publish(first), publish(other))
    async with postgres_factory.begin() as session:
        for user_id in (parent, student):
            info = await billing.account_info(session, demo, user_id)
            assert info["minutes_available"] == 90
            assert [row["kind"] for row in info["history"]] == ["referral"]
        uploads = [AudioFile(user_id=parent, file_path=f"{i}.wav") for i in range(2)]
        session.add_all(uploads)
    winners = [v for v in await asyncio.gather(*(spend(upload.id) for upload in uploads)) if v]
    assert len(winners) == 1
    await asyncio.gather(settle(winners[0]), settle(winners[0]))
    async with postgres_factory() as session:
        info = await billing.account_info(session, demo, parent)
        assert info["minutes_available"] == info["bonus_available"] == 30
        assert info["minutes_reserved"] == info["bonus_reserved"] == 0
        assert [row["kind"] for row in info["history"]] == ["charge", "reserve", "referral"]
