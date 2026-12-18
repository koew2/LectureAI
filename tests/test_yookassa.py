"""Provider protocol tests. Every HTTP request terminates inside MockTransport."""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.checkout_models import Payment
from app.core.config import Settings
from app.services.yookassa import Confirmation, ProviderUnavailable, verify_payment

SHOP = {"account_id": "100001", "test": True, "status": "enabled"}
REMOTE_ID = "test-transaction"
PATH = f"/v3/payments/{REMOTE_ID}"
REDIRECT = "https://checkout.yookassa.ru/confirm"


@dataclass
class Shop:
    replies: list[object] = field(default_factory=list)
    calls: list[httpx.Request] = field(default_factory=list)

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.scheme == "https" and request.url.host == "api.yookassa.ru"
        assert "Authorization" in request.headers
        self.calls.append(request)
        if not self.replies:
            pytest.fail(f"Unexpected {request.method} {request.url.path}")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)

    def steps(self) -> list[str]:
        return [f"{req.method} {req.url.path}" for req in self.calls]


@pytest.fixture(autouse=True)
def shop(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> Shop:
    settings.billing_mode = "yookassa_test"
    settings.yookassa_shop_id = str(SHOP["account_id"])
    settings.yookassa_secret_key = SecretStr("test_" + uuid4().hex)
    settings.yookassa_return_url = "https://lecture.example.org/#study/billing"
    gateway = Shop()
    original = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return original(transport=httpx.MockTransport(gateway.handle), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return gateway


@pytest.fixture
def order() -> Payment:
    return Payment(
        id=uuid4(),
        product="student",
        provider="yookassa_test",
        price=199,
        status="pending",
        created_at=datetime.now(UTC),
    )


def _remote(order: Payment, status: str = "succeeded") -> dict[str, Any]:
    return {
        "id": REMOTE_ID,
        "test": True,
        "status": status,
        "paid": status in {"succeeded", "waiting_for_capture"},
        "amount": {"currency": "RUB", "value": f"{order.price}.00"},
        "metadata": {"order_id": str(order.id)},
        "recipient": {"account_id": SHOP["account_id"]},
    }


@pytest.mark.parametrize("reason", ["demo", "disabled", "foreign", "live"])
async def test_wrong_mode_provider_or_key_never_reaches_transport(
    settings: Settings, shop: Shop, order: Payment, reason: str
) -> None:
    if reason == "demo":
        settings.billing_mode = "demo"
    elif reason == "disabled":
        settings.billing_mode = "off"
    elif reason == "foreign":
        order.provider = "demo"
    else:
        settings.yookassa_secret_key = SecretStr("live_" + uuid4().hex)
    with pytest.raises(ProviderUnavailable):
        await verify_payment(settings, order)
    assert not shop.calls


@pytest.mark.parametrize(
    "change",
    [
        {"test": False},
        {"test": 1},
        {"status": "disabled"},
        {"account_id": "123456"},
        {"account_id": None},
    ],
)
@pytest.mark.parametrize("action", ["create", "capturing", "canceling"])
async def test_invalid_shop_stops_every_post(
    settings: Settings, shop: Shop, order: Payment, change: dict[str, Any], action: str
) -> None:
    if action != "create":
        order.product = "single"
        order.provider_id = REMOTE_ID
        order.status = action
        shop.replies.append(_remote(order, "waiting_for_capture"))
    shop.replies.append({**SHOP, **change})
    with pytest.raises(ProviderUnavailable):
        await verify_payment(settings, order)
    assert shop.steps()[-1] == "GET /v3/me"
    assert all(req.method == "GET" for req in shop.calls)


@pytest.mark.parametrize("product,price,capture", [("student", 199, True), ("single", 49, False)])
async def test_create_timeout_reuses_same_intent_and_key(
    settings: Settings, shop: Shop, order: Payment, product: str, price: int, capture: bool
) -> None:
    order.price, order.product = price, product
    pending = {**_remote(order, "pending"), "confirmation": {"confirmation_url": REDIRECT}}
    shop.replies.extend([SHOP, httpx.ReadTimeout("test timeout"), SHOP, pending])
    with pytest.raises(ProviderUnavailable):
        await verify_payment(settings, order)
    assert await verify_payment(settings, order) == Confirmation("pending", REMOTE_ID, REDIRECT)
    assert shop.steps() == ["GET /v3/me", "POST /v3/payments"] * 2
    for request in shop.calls[1::2]:
        assert request.headers["Idempotence-Key"] == str(order.id)
        body = json.loads(request.content)
        assert body["amount"] == {"value": f"{price}.00", "currency": "RUB"}
        assert body["capture"] is capture
        assert body["metadata"] == {"order_id": str(order.id)}
        assert body["confirmation"] == {
            "type": "redirect",
            "return_url": settings.yookassa_return_url,
        }
        assert "save_payment_method" not in body
    assert shop.calls[1].content == shop.calls[3].content


@pytest.mark.parametrize(
    "change",
    [
        {"test": False},
        {"test": "true"},
        {"paid": 1},
        {"paid": False},
        {"paid": False, "status": "waiting_for_capture"},
        {"status": "paid"},
        {"recipient": {"account_id": "100002"}},
        {"recipient": {}},
        {"id": "other-id"},
        {"id": None},
        {"metadata": {}},
        {"metadata": {"order_id": "different"}},
        {"amount": {"currency": "RUB", "value": "198.99"}},
        {"amount": {"currency": "USD", "value": "199.00"}},
    ],
)
async def test_paid_status_alone_cannot_confirm_mismatched_response(
    settings: Settings, shop: Shop, order: Payment, change: dict[str, Any]
) -> None:
    order.provider_id = REMOTE_ID
    shop.replies.append({**_remote(order), **change})
    with pytest.raises(ProviderUnavailable):
        await verify_payment(settings, order)
    assert shop.steps() == [f"GET {PATH}"]


@pytest.mark.parametrize(
    "url",
    [
        "http://yookassa.ru/",
        "https://yookassa.ru.example.org/",
        "https://example.org@yookassa.ru/",
        "https://yookassa.ru:8443/",
        "https://example.org\\redirect.yookassa.ru/",
        "https://yookassa.ru:invalid/",
    ],
)
async def test_reject_invalid_checkout_redirects(
    settings: Settings, shop: Shop, order: Payment, url: str
) -> None:
    shop.replies.extend(
        [SHOP, {**_remote(order, "pending"), "confirmation": {"confirmation_url": url}}]
    )
    with pytest.raises(ProviderUnavailable):
        await verify_payment(settings, order)


@pytest.mark.parametrize(
    "action,transition,final",
    [("capture", "capturing", "succeeded"), ("cancel", "canceling", "canceled")],
)
async def test_capture_or_cancel_is_reconciled_before_each_retry(
    settings: Settings, shop: Shop, order: Payment, action: str, transition: str, final: str
) -> None:
    order.product, order.price, order.status, order.provider_id = (
        "single",
        49,
        transition,
        REMOTE_ID,
    )
    held, done = _remote(order, "waiting_for_capture"), _remote(order, final)
    shop.replies.extend([held, SHOP, httpx.ReadTimeout("timeout"), held, SHOP, done, done])
    with pytest.raises(ProviderUnavailable):
        await verify_payment(settings, order)
    for _ in range(2):
        assert await verify_payment(settings, order) == Confirmation(final, REMOTE_ID)
    cycle = [f"GET {PATH}", "GET /v3/me", f"POST {PATH}/{action}"]
    assert shop.steps() == cycle * 2 + [f"GET {PATH}"]
    first, retry = shop.calls[2], shop.calls[5]
    key = first.headers["Idempotence-Key"]
    assert key and key != str(order.id) and key == retry.headers["Idempotence-Key"]
    assert first.content == retry.content
    assert json.loads(first.content) == ({"amount": held["amount"]} if action == "capture" else {})


async def test_ambiguous_creation_stops_at_23h_but_known_payments_remain_queryable(
    settings: Settings, shop: Shop, order: Payment
) -> None:
    order.created_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=23)
    assert await verify_payment(settings, order) == Confirmation("failed")
    assert not shop.calls
    order.provider_id = REMOTE_ID
    shop.replies.append(_remote(order))
    assert await verify_payment(settings, order) == Confirmation("succeeded", REMOTE_ID)
    assert shop.steps() == [f"GET {PATH}"]


async def test_bad_request_is_final_but_unavailable_or_malformed_responses_are_not(
    settings: Settings, shop: Shop, order: Payment
) -> None:
    shop.replies.extend(
        [
            SHOP,
            httpx.Response(400),
            SHOP,
            httpx.Response(503),
            SHOP,
            httpx.Response(200, text="invalid JSON"),
        ]
    )
    assert await verify_payment(settings, order) == Confirmation("failed")
    for _ in range(2):
        with pytest.raises(ProviderUnavailable):
            await verify_payment(settings, order)
