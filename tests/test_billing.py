"""Quota lifecycles, isolated migration and races against the last allowance."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from fastapi import HTTPException
from sqlalchemy import Connection, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.billing_models import SandboxAccount, SandboxEntry, SandboxQuestion
from app.core.config import Settings
from app.models import AudioFile, Base, Subject, User
from app.services import billing
from tests.test_postgres import postgres_factory as postgres_factory

Factory = async_sessionmaker[AsyncSession]


@pytest.fixture
def demo(settings: Settings) -> Settings:
    settings.billing_mode = "demo"
    settings.billing_free_minutes = 10
    settings.billing_free_questions = 1
    return settings


async def _student(factory: Factory) -> tuple[UUID, UUID, UUID]:
    async with factory.begin() as session:
        student = User(email=f"{uuid4()}@example.org", hashed_password="unused")
        session.add(student)
        await session.flush()
        first = AudioFile(user_id=student.id, file_path="/a.wav", filename="a.wav")
        second = AudioFile(user_id=student.id, file_path="/b.wav", filename="b.wav")
        session.add_all([first, second])
        await session.flush()
        return student.id, first.id, second.id


async def test_release_then_retry_and_language_change_use_one_allowance(
    factory: Factory, demo: Settings
) -> None:
    user, first, second = await _student(factory)
    async with factory.begin() as session:
        for _ in range(2):
            await billing.reserve_minutes(session, demo, user, first, 9)
        info = await billing.account_info(session, demo, user)
        assert info["minutes_available"] == 1
        assert info["minutes_reserved"] == 9
        assert info["minutes_used"] == 0
        with pytest.raises(HTTPException) as exc:
            await billing.reserve_minutes(session, demo, user, second, 2)
        assert exc.value.status_code == 402
    async with factory.begin() as session:
        for _ in range(2):
            await billing.settle_minutes(session, demo, user, first, success=False)
        assert (await billing.account_info(session, demo, user))["minutes_available"] == 10
        await billing.reserve_minutes(session, demo, user, first, 9)
    async with factory() as session:
        await billing.settle_minutes(session, demo, user, first, success=True)
        await session.flush()
        # A failed publication must roll back its corresponding charge.
        await session.rollback()
    async with factory.begin() as session:
        assert (await billing.account_info(session, demo, user))["minutes_reserved"] == 9
        await billing.settle_minutes(session, demo, user, first, success=True)
        await billing.reserve_minutes(session, demo, user, first, 9)
        await billing.settle_minutes(session, demo, user, first, success=False)
        await billing.settle_minutes(session, demo, user, first, success=True)
    async with factory() as session:
        info = await billing.account_info(session, demo, user)
        assert info["minutes_available"] == 1
        assert info["minutes_reserved"] == 0
        assert info["minutes_used"] == 9
        assert [e["kind"] for e in info["history"]] == ["charge", "reserve", "release", "reserve"]
        assert all(e["filename"] == "a.wav" for e in info["history"])
        assert not (await billing.account_info(session, demo, user, history=False))["history"]


async def test_wrong_owner_cannot_spend_or_restore_someone_elses_quota(
    factory: Factory, demo: Settings
) -> None:
    owner, lecture, _ = await _student(factory)
    other, _, _ = await _student(factory)
    async with factory.begin() as session:
        await billing.reserve_minutes(session, demo, owner, lecture, 7)
        with pytest.raises(HTTPException) as exc:
            await billing.reserve_minutes(session, demo, other, lecture, 7)
        assert exc.value.status_code == 404
        await billing.settle_minutes(session, demo, other, lecture, success=False)
        question = await billing.reserve_question(session, demo, owner)
        await billing.settle_question(session, demo, other, question, success=False)
        info = await billing.account_info(session, demo, owner)
        assert info["minutes_available"] == 3
        assert info["questions_available"] == 0
        other_info = await billing.account_info(session, demo, other)
        assert not other_info["history"] and other_info["minutes_available"] == 10
        assert other_info["questions_available"] == 1


async def test_question_hold_failure_and_next_utc_day(
    factory: Factory, demo: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, _, _ = await _student(factory)
    now = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
    monkeypatch.setattr(billing, "_now", lambda: now)
    async with factory.begin() as session:
        question = await billing.reserve_question(session, demo, user)
        with pytest.raises(HTTPException) as exc:
            await billing.reserve_question(session, demo, user)
        assert exc.value.status_code == 402
        await billing.settle_question(session, demo, user, question, success=False)
        await billing.settle_question(session, demo, user, question, success=True)
        retry = await billing.reserve_question(session, demo, user)
        assert retry and retry != question
        await billing.settle_question(session, demo, user, retry, success=True)
        await billing.settle_question(session, demo, user, retry, success=False)
        info = await billing.account_info(session, demo, user)
        assert info["questions_available"] == 0
        assert info["questions_reset_at"] == now + timedelta(minutes=1)
        now = info["questions_reset_at"]
        assert (await billing.account_info(session, demo, user))["questions_available"] == 1


async def test_plan_replay_early_renewal_expiry_and_late_settlement(
    factory: Factory, demo: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, first, second = await _student(factory)
    now = datetime(2028, 1, 31, 14, tzinfo=UTC)
    monkeypatch.setattr(billing, "_now", lambda: now)
    payment, renewal = uuid4(), uuid4()
    async with factory.begin() as session:
        await billing.reserve_minutes(session, demo, user, first, 3)
        await billing.activate_plan(
            session, demo, user, "student", payment, minutes=20, questions=8
        )
        await billing.activate_plan(session, demo, user, "student", payment)
        info = await billing.account_info(session, demo, user)
        assert info["period_end"] == datetime(2028, 2, 29, 14, tzinfo=UTC)
        assert info["minutes_available"] == 20
        assert info["questions_limit"] == 8
        await billing.settle_minutes(session, demo, user, first, success=False)
        await billing.reserve_minutes(session, demo, user, second, 12)
    now += timedelta(days=1)
    async with factory.begin() as session:
        with pytest.raises(HTTPException) as exc:
            await billing.activate_plan(session, demo, user, "pro", uuid4())
        assert exc.value.status_code == 409
        await billing.activate_plan(session, demo, user, "student", renewal, minutes=20)
        await billing.activate_plan(session, demo, user, "student", renewal)
        info = await billing.account_info(session, demo, user)
        assert info["period_end"] == datetime(2028, 3, 31, 14, tzinfo=UTC)
        assert info["minutes_available"] == 28 and info["minutes_reserved"] == 12
        assert [e["kind"] for e in info["history"]].count("renew") == 1
    now = info["period_end"]
    async with factory.begin() as session:
        await billing.activate_plan(session, demo, user, "student", payment)
        await billing.settle_minutes(session, demo, user, second, success=True)
        info = await billing.account_info(session, demo, user)
        assert info["plan"] == "free" and info["minutes_available"] == 10
        assert info["period_end"] == datetime(2028, 4, 1, tzinfo=UTC)
        await billing.reserve_minutes(session, demo, user, first, 10)
        now = info["period_end"]
        await billing.settle_minutes(session, demo, user, first, success=False)
        assert (await billing.account_info(session, demo, user))["minutes_available"] == 10
        await billing.activate_plan(session, demo, user, "pro", uuid4())
        assert await billing.active_plan(session, demo, user) == ("pro", False)


async def test_guest_and_disabled_mode_do_not_touch_test_balances(
    factory: Factory, settings: Settings
) -> None:
    user, lecture, _ = await _student(factory)
    async with factory.begin() as session:
        settings.billing_mode = "off"
        await billing.reserve_minutes(session, settings, user, lecture, 200)
        assert await billing.reserve_question(session, settings, user) is None
        with pytest.raises(HTTPException) as exc:
            await billing.activate_plan(session, settings, user, "pro", uuid4())
        assert exc.value.status_code == 404
        settings.billing_mode = "demo"
        await billing.reserve_minutes(session, settings, None, lecture, 5)
        await billing.settle_minutes(session, settings, None, lecture, success=True)
        for model in (SandboxAccount, SandboxEntry, SandboxQuestion):
            assert await session.scalar(select(func.count()).select_from(model)) == 0


def _upgrade_billing(connection: Connection) -> None:
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic"))
    revision = scripts.get_revision("0011_billing")
    assert revision and revision.down_revision == "0010_progress"
    registration = scripts.get_revision("0003_registration_codes")
    referrals = scripts.get_revision("0014_referrals")
    assert registration and referrals
    context = MigrationContext.configure(connection, opts={"target_metadata": Base.metadata})
    with Operations.context(context):
        registration.module.upgrade()
        revision.module.upgrade()
        # Exercise the original grandfather snapshot with today's ledger schema.
        referrals.module.upgrade()


@pytest.mark.parametrize("postgres", [False, pytest.param(True, marks=pytest.mark.postgres)])
async def test_migration_grandfathers_only_users_present_at_upgrade(
    demo: Settings, postgres: bool
) -> None:
    url = os.environ.get("TEST_DATABASE_URL", "") if postgres else "sqlite+aiosqlite://"
    if postgres and not url.startswith("postgresql+asyncpg://"):
        pytest.skip("TEST_DATABASE_URL is not configured")
    engine = create_async_engine(url)
    try:
        # All DDL, including schema creation, is rolled back on connection close.
        async with engine.connect() as connection:
            await connection.begin()
            if postgres:
                schema = f"test_migration_{uuid4().hex}"
                await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
                await connection.execute(text(f'SET LOCAL search_path = "{schema}"'))
                assert await connection.scalar(text("SELECT current_schema()")) == schema
            factory = async_sessionmaker(connection, expire_on_commit=False)
            await connection.run_sync(
                Base.metadata.create_all,
                tables=[User.__table__, Subject.__table__, AudioFile.__table__],
            )
            old, lecture, _ = await _student(factory)
            await connection.run_sync(_upgrade_billing)
            new, _, _ = await _student(factory)
            async with factory.begin() as session:
                assert await billing.active_plan(session, demo, old) == ("free", True)
                assert await billing.active_plan(session, demo, new) == ("free", False)
                assert await billing.reserve_question(session, demo, old) is None
                await billing.reserve_minutes(session, demo, old, lecture, 300)
                assert not (await billing.account_info(session, demo, old))["history"]
                demo.billing_preserve_existing = False
                assert await billing.active_plan(session, demo, old) == ("free", False)
    finally:
        await engine.dispose()


@pytest.mark.postgres
async def test_postgres_serializes_spending_and_duplicate_confirmation(
    postgres_factory: Factory, demo: Settings
) -> None:
    user, first, second = await _student(postgres_factory)
    payment = uuid4()

    async def hold(lecture: UUID) -> UUID | None:
        async with postgres_factory.begin() as session:
            try:
                await billing.reserve_minutes(session, demo, user, lecture, 6)
            except HTTPException as exc:
                assert exc.status_code == 402
                return None
        return lecture

    async def ask() -> bool:
        async with postgres_factory.begin() as session:
            try:
                return await billing.reserve_question(session, demo, user) is not None
            except HTTPException as exc:
                assert exc.status_code == 402
                return False

    async def release(lecture: UUID) -> None:
        async with postgres_factory.begin() as session:
            await billing.settle_minutes(session, demo, user, lecture, success=False)

    async def activate() -> None:
        async with postgres_factory.begin() as session:
            await billing.activate_plan(session, demo, user, "pro", payment)

    winners = [v for v in await asyncio.gather(hold(first), hold(second)) if v]
    assert len(winners) == 1
    assert sum(await asyncio.gather(ask(), ask())) == 1
    await asyncio.gather(release(winners[0]), release(winners[0]))
    await asyncio.gather(activate(), activate())
    async with postgres_factory() as session:
        info = await billing.account_info(session, demo, user)
        assert info["minutes_available"] == demo.billing_pro_minutes
        assert info["questions_available"] == demo.billing_pro_questions - 1
        assert [e["kind"] for e in info["history"]] == ["activate", "release", "reserve"]
