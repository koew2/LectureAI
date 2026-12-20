"""Public plan comparison, stateless demo and private sandbox checkouts."""

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.api.auth import browser_request
from app.api.deps import CurrentUser, SessionDep, SettingsDep
from app.checkout_models import Payment, Quote
from app.schemas import UploadResponse
from app.services.billing import account_info, plan_allows_exams
from app.services.checkout import (
    SimulatedStatus,
    checked_allowance,
    create_order,
    offer,
    prices,
    refresh_payment,
    simulate_outcome,
    start_with_minutes,
    utc,
)
from app.services.materials import FREE_DOCUMENTS
from app.services.rate_limit import get_rate_limiter
from app.services.smart_access import oral_limit, tier_meets


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/billing", tags=["Sandbox billing"], dependencies=[Depends(_private)])


def enabled(settings: SettingsDep) -> None:
    if settings.billing_mode == "off":
        raise HTTPException(404, "Billing disabled")


async def rate_limit(request: Request, settings: SettingsDep, user: CurrentUser) -> None:
    if settings.rate_limit_enabled:
        await get_rate_limiter(request).check("billing", str(user.id), 40, 60)


private = APIRouter(dependencies=[Depends(enabled), Depends(rate_limit)])


class ProductSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product: Literal["student", "pro", "single"]
    price: int = Field(strict=True, gt=0)


class Purchase(ProductSelection):
    request_id: UUID
    quote_id: UUID | None = None


class Simulate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outcome: Literal["success", "cancel", "failure"]


class PreviewRequest(ProductSelection, Simulate):
    """A demo choice without credentials, order IDs or a real quote."""


class PreviewResult(ProductSelection):
    status: SimulatedStatus
    minutes: int
    questions: int


class ProviderObject(BaseModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")


class Notification(BaseModel):
    type: Literal["notification"]
    event: Literal["payment.succeeded", "payment.waiting_for_capture", "payment.canceled"]
    object: ProviderObject


class Receipt(BaseModel):
    id: UUID
    product: str
    price: int
    quote_id: UUID | None
    lecture_id: UUID | None
    status: str
    confirmation_url: str | None
    created_at: datetime


def receipt(item: Payment) -> Receipt:
    return Receipt(
        id=item.id,
        product=item.product,
        price=item.price,
        quote_id=item.quote_id,
        lecture_id=item.lecture_id,
        status=item.status,
        confirmation_url=item.confirmation_url,
        created_at=utc(item.created_at),
    )


@router.get("/plans")
async def catalog(settings: SettingsDep) -> dict[str, Any]:
    if not settings.plans_visible:
        return {"mode": "off", "plans": []}
    result: dict[str, Any] = {
        "mode": settings.billing_mode,
        "plans": [
            {
                "id": name,
                "price": price,
                "minutes": minutes,
                "questions": questions,
                "priority": name == "pro",
                "exams": plan_allows_exams(settings, name),
                "oral_limit": oral_limit(settings, name),
                "course_tutor": tier_meets(name, settings.smart_tutor_min_plan),
                "personal_plan": tier_meets(name, settings.smart_plan_min_plan),
                "documents_limit": FREE_DOCUMENTS if name == "free" else None,
                "photos": tier_meets(name, "student"),
                "maps": tier_meets(name, "student"),
                "translate": tier_meets(name, "student"),
                "speech": name == "pro",
                "extras": True,
            }
            for name, (price, minutes, questions) in prices(settings).items()
            if name != "single"
        ],
        "single_price": settings.billing_single_price,
        "single_max_minutes": settings.billing_single_max_minutes,
        "max_audio_seconds": settings.max_audio_seconds,
    }
    if settings.billing_mode == "off":
        result["demo_url"] = settings.billing_demo_url
    else:
        result["referral_bonus_minutes"] = settings.referral_bonus_minutes
        result["referral_count_trial"] = settings.referral_count_trial
        if settings.billing_mode == "demo" and settings.billing_main_url:
            result["main_url"] = settings.billing_main_url
            result["test_mail"] = settings.smtp_host == "mailpit"
    return result


def require_demo(request: Request, settings: SettingsDep) -> None:
    if settings.billing_mode != "demo":
        raise HTTPException(404, "Simulation disabled")
    if not browser_request(request):
        raise HTTPException(403, "Browser header required")


@router.post("/preview", dependencies=[Depends(require_demo)])
async def preview(body: PreviewRequest, settings: SettingsDep) -> PreviewResult:
    """Preview the final outcome, using an already prepared example for a single lecture."""
    minutes, questions = checked_allowance(settings, body.product, body.price)
    return PreviewResult(
        product=body.product,
        price=body.price,
        status=simulate_outcome(body.outcome),
        minutes=minutes,
        questions=questions,
    )


@router.get("/account", dependencies=[Depends(enabled)])
async def account(user: CurrentUser, session: SessionDep, settings: SettingsDep) -> dict[str, Any]:
    # Show holds and releases even while the Redis broker is unavailable.
    # Keep the shared rate limit on every operation that can initiate work.
    data = await account_info(session, settings, user.id)
    payments = await session.scalars(
        select(Payment)
        .where(Payment.user_id == user.id, Payment.provider == settings.billing_mode)
        .order_by(Payment.created_at.desc())
        .limit(50)
    )
    quotes = await session.scalars(
        select(Quote)
        .where(
            Quote.user_id == user.id, Quote.state == "ready", Quote.expires_at > datetime.now(UTC)
        )
        .order_by(Quote.expires_at.desc())
    )
    return {
        **data,
        "extras": True,
        "payments": [receipt(p) for p in payments],
        "quotes": [offer(q, settings) for q in quotes],
    }


@private.post("/quotes/{file_id}/start", status_code=202)
async def start(
    file_id: UUID, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> UploadResponse:
    return await start_with_minutes(session, settings, user.id, file_id)


@private.post("/payments")
async def checkout(
    body: Purchase, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> Receipt:
    return receipt(
        await create_order(
            session,
            settings,
            user.id,
            request_id=body.request_id,
            product=body.product,
            price=body.price,
            quote_id=body.quote_id,
        )
    )


@private.post("/payments/{payment_id}/simulate")
async def simulate(
    payment_id: UUID, body: Simulate, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> Receipt:
    if settings.billing_mode != "demo":
        raise HTTPException(404, "Simulation disabled")
    return receipt(
        await refresh_payment(session, settings, user.id, payment_id, outcome=body.outcome)
    )


@private.post("/payments/{payment_id}/refresh")
async def refresh(
    payment_id: UUID, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> Receipt:
    return receipt(await refresh_payment(session, settings, user.id, payment_id))


@router.post("/yookassa/notifications", include_in_schema=False)
async def notification(
    data: Notification, request: Request, session: SessionDep, settings: SettingsDep
) -> Response:
    if settings.billing_mode != "yookassa_test":
        raise HTTPException(404, "Notifications disabled")
    if settings.rate_limit_enabled:
        peer = request.client.host if request.client else "unknown"
        await get_rate_limiter(request).check("billing-events", peer, 120, 60)
    # Never act on the event type or posted status. Look up an existing binding
    # and independently request the current state from the configured shop.
    order = await session.scalar(
        select(Payment).where(
            Payment.provider == settings.billing_mode, Payment.provider_id == data.object.id
        )
    )
    if order:
        await refresh_payment(session, settings, order.user_id, order.id)
    return Response(status_code=200)


router.include_router(private)
