"""Sandbox entitlements. Callers commit with the corresponding lecture/payment.

Lock the lecture (if applicable) before the user. Each user has a permanent row
even before their first purchase. PostgreSQL serializes all quota decisions on it.
No database locks need to be held while the AI or payment provider is contacted.
"""

from calendar import monthrange
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing_models import SandboxAccount, SandboxEntry, SandboxQuestion
from app.core.config import Settings
from app.models import AudioFile, User


def _now() -> datetime:
    return datetime.now(UTC)


def _utc(value: datetime) -> datetime:
    # SQLite drops offsets. Both database engines receive UTC timestamps.
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC)


def _next_month(start: datetime, day: int) -> datetime:
    year = start.year + int(start.month == 12)
    month = start.month % 12 + 1
    return start.replace(year=year, month=month, day=min(day, monthrange(year, month)[1]))


async def _lock(session: AsyncSession, user_id: UUID) -> None:
    # NO KEY UPDATE also permits foreign-key checks from other uploads.
    stmt = select(User.id).where(User.id == user_id).with_for_update(key_share=True)
    if await session.scalar(stmt) is None:
        raise HTTPException(404, "Account not found")


@dataclass(frozen=True)
class _Period:
    plan: str
    start: datetime
    end: datetime
    minutes: int
    questions: int
    unlimited: bool


def _period(settings: Settings, account: SandboxAccount | None, now: datetime) -> _Period:
    unlimited = settings.billing_mode == "off" or bool(
        settings.billing_preserve_existing and account and account.existing
    )
    if account and account.period_start and account.period_end and now < _utc(account.period_end):
        return _Period(
            account.plan,
            _utc(account.period_start),
            _utc(account.period_end),
            account.minutes_limit,
            account.questions_limit,
            unlimited,
        )
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return _Period(
        "free",
        start,
        _next_month(start, 1),
        settings.billing_free_minutes,
        settings.billing_free_questions,
        unlimited,
    )


async def _account(session: AsyncSession, user_id: UUID) -> SandboxAccount | None:
    # The session may have observed an older plan before acquiring the user lock.
    return await session.get(SandboxAccount, user_id, populate_existing=True)


async def active_plan(session: AsyncSession, settings: Settings, user_id: UUID) -> tuple[str, bool]:
    """Return the plan and grandfathered access for checks that do not spend quota."""
    if settings.billing_mode == "off":
        return "free", True
    period = _period(settings, await _account(session, user_id), _now())
    return period.plan, period.unlimited


async def activate_plan(
    session: AsyncSession,
    settings: Settings,
    user_id: UUID,
    plan: str,
    payment_id: UUID,
    *,
    minutes: int | None = None,
    questions: int | None = None,
) -> None:
    """Apply a verified test payment once. Early renewal retains holds and unused time."""
    if settings.billing_mode == "off":
        raise HTTPException(404, "Billing disabled")
    if plan == "student":
        default_minutes = settings.billing_student_minutes
        default_questions = settings.billing_student_questions
    elif plan == "pro":
        default_minutes = settings.billing_pro_minutes
        default_questions = settings.billing_pro_questions
    else:
        raise HTTPException(422, "Unknown paid plan")
    minutes = default_minutes if minutes is None else minutes
    questions = default_questions if questions is None else questions
    if minutes < 1 or questions < 1:
        raise HTTPException(422, "Invalid paid allowance")
    await _lock(session, user_id)
    applied = await session.scalar(
        select(SandboxEntry).where(SandboxEntry.payment_id == payment_id)
    )
    if applied:
        if applied.user_id != user_id or applied.plan != plan:
            raise HTTPException(409, "Payment already applied")
        return
    account = await _account(session, user_id)
    if account is None:
        account = SandboxAccount(user_id=user_id)
        session.add(account)
    now = _now()
    period = _period(settings, account, now)
    renewing = period.plan != "free"
    if renewing and period.plan != plan:
        raise HTTPException(409, "A different plan is active")
    account.plan = plan
    account.period_start = period.start if renewing else now
    account.period_end = _next_month(period.end if renewing else now, account.period_start.day)
    account.minutes_limit = (period.minutes if renewing else 0) + minutes
    account.questions_limit = questions
    session.add(
        SandboxEntry(
            user_id=user_id,
            kind="renew" if renewing else "activate",
            plan=plan,
            period_start=account.period_start,
            created_at=now,
            minutes=minutes,
            payment_id=payment_id,
        )
    )


async def _usage(session: AsyncSession, user_id: UUID, period: _Period) -> tuple[int, int]:
    """Compute holds and final charges from the same immutable log seen by the user."""
    rows = await session.execute(
        select(SandboxEntry.kind, func.sum(SandboxEntry.minutes))
        .where(
            SandboxEntry.user_id == user_id,
            SandboxEntry.plan == period.plan,
            SandboxEntry.period_start == period.start,
        )
        .group_by(SandboxEntry.kind)
    )
    totals = dict(rows.tuples().all())
    charged = totals.get("charge", 0)
    return totals.get("reserve", 0) - totals.get("release", 0) - charged, charged


async def _latest(session: AsyncSession, user_id: UUID, lecture_id: UUID) -> SandboxEntry | None:
    entry: SandboxEntry | None = await session.scalar(
        select(SandboxEntry)
        .where(SandboxEntry.lecture_id == lecture_id, SandboxEntry.user_id == user_id)
        .order_by(SandboxEntry.id.desc())
        .limit(1)
    )
    return entry


async def reserve_minutes(
    session: AsyncSession, settings: Settings, user_id: UUID | None, lecture_id: UUID, minutes: int
) -> None:
    if settings.billing_mode == "off" or user_id is None:
        return
    if minutes <= 0:
        raise HTTPException(422, "Invalid lecture duration")
    owner = await session.scalar(select(AudioFile.user_id).where(AudioFile.id == lecture_id))
    if owner != user_id:
        raise HTTPException(404, "Lecture not found")
    await _lock(session, user_id)
    previous = await _latest(session, user_id, lecture_id)
    # A redelivery, language confirmation or change must never consume a second allowance.
    if previous and previous.kind in ("reserve", "charge"):
        return
    now = _now()
    period = _period(settings, await _account(session, user_id), now)
    if period.unlimited:
        return
    held, used = await _usage(session, user_id, period)
    if held + used + minutes > period.minutes:
        raise HTTPException(402, "Not enough minutes")
    session.add(
        SandboxEntry(
            user_id=user_id,
            kind="reserve",
            plan=period.plan,
            period_start=period.start,
            created_at=now,
            minutes=minutes,
            lecture_id=lecture_id,
        )
    )


async def settle_minutes(
    session: AsyncSession,
    settings: Settings,
    user_id: UUID | None,
    lecture_id: UUID,
    *,
    success: bool,
) -> None:
    if settings.billing_mode == "off" or user_id is None:
        return
    await _lock(session, user_id)
    hold = await _latest(session, user_id, lecture_id)
    if hold is None or hold.kind != "reserve":
        return
    # Always settle against the original period, even after expiry or an upgrade.
    session.add(
        SandboxEntry(
            user_id=user_id,
            kind="charge" if success else "release",
            plan=hold.plan,
            period_start=hold.period_start,
            created_at=_now(),
            minutes=hold.minutes,
            lecture_id=lecture_id,
        )
    )


def _midnight(now: datetime) -> datetime:
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


async def _questions(session: AsyncSession, user_id: UUID, now: datetime) -> int:
    return (
        await session.scalar(
            select(func.count(SandboxQuestion.id)).where(
                SandboxQuestion.user_id == user_id,
                SandboxQuestion.created_at >= _midnight(now),
                SandboxQuestion.state.in_(("reserved", "charged")),
            )
        )
        or 0
    )


async def reserve_question(session: AsyncSession, settings: Settings, user_id: UUID) -> UUID | None:
    if settings.billing_mode == "off":
        return None
    await _lock(session, user_id)
    now = _now()
    period = _period(settings, await _account(session, user_id), now)
    if period.unlimited:
        return None
    if await _questions(session, user_id, now) >= period.questions:
        raise HTTPException(402, "Daily question limit reached")
    question_id = uuid4()
    session.add(SandboxQuestion(id=question_id, user_id=user_id, created_at=now, state="reserved"))
    return question_id


async def settle_question(
    session: AsyncSession,
    settings: Settings,
    user_id: UUID,
    question_id: UUID | None,
    *,
    success: bool,
) -> None:
    if settings.billing_mode == "off" or question_id is None:
        return
    await session.execute(
        update(SandboxQuestion)
        .where(
            SandboxQuestion.id == question_id,
            SandboxQuestion.user_id == user_id,
            SandboxQuestion.state == "reserved",
        )
        .values(state="charged" if success else "released")
    )


async def account_info(
    session: AsyncSession, settings: Settings, user_id: UUID, *, history: bool = True
) -> dict[str, Any]:
    enabled = settings.billing_mode != "off"
    if enabled:
        await _lock(session, user_id)
    now = _now()
    period = _period(settings, await _account(session, user_id) if enabled else None, now)
    held, used = await _usage(session, user_id, period) if enabled else (0, 0)
    asked = await _questions(session, user_id, now) if enabled else 0
    entries = []
    if enabled and history:
        rows = await session.execute(
            select(SandboxEntry, AudioFile.filename)
            .outerjoin(
                AudioFile,
                (AudioFile.id == SandboxEntry.lecture_id) & (AudioFile.user_id == user_id),
            )
            .where(SandboxEntry.user_id == user_id)
            .order_by(SandboxEntry.id.desc())
            .limit(50)
        )
        entries = [
            {
                "kind": entry.kind,
                "minutes": entry.minutes,
                "lecture_id": entry.lecture_id,
                "filename": filename,
                "payment_id": entry.payment_id,
                "plan": entry.plan,
                "created_at": _utc(entry.created_at),
            }
            for entry, filename in rows
        ]
    return {
        "plan": period.plan,
        "unlimited": period.unlimited,
        "minutes_limit": period.minutes,
        "minutes_available": max(0, period.minutes - held - used),
        "minutes_reserved": held,
        "minutes_used": used,
        "questions_limit": period.questions,
        "questions_available": max(0, period.questions - asked),
        "questions_reset_at": _midnight(now) + timedelta(days=1),
        "period_start": period.start,
        "period_end": period.end,
        "history": entries,
    }
