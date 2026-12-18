"""Test shop only. Redirects and incoming events are never payment evidence."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from app.checkout_models import Payment
from app.core.config import Settings


class ProviderUnavailable(Exception):
    """Retry after ambiguous transport failures without exposing provider payloads."""


@dataclass(frozen=True)
class Confirmation:
    status: str
    remote_id: str | None = None
    redirect: str | None = None


class _Amount(BaseModel):
    value: str
    currency: str


class _Remote(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    status: str
    test: StrictBool
    paid: StrictBool
    amount: _Amount
    recipient: dict[str, Any]
    metadata: dict[str, str]
    confirmation: dict[str, Any] | None = None


def _verified(data: Any, order: Payment, shop_id: str) -> Confirmation:
    item = _Remote.model_validate(data)
    if (
        not item.test
        or item.recipient.get("account_id") != shop_id
        or (order.provider_id is not None and item.id != order.provider_id)
        or item.metadata.get("order_id") != str(order.id)
        or item.amount.currency != "RUB"
        or item.amount.value != f"{order.price}.00"
        or item.status not in {"pending", "waiting_for_capture", "succeeded", "canceled"}
        or (item.status in {"waiting_for_capture", "succeeded"} and not item.paid)
    ):
        raise ProviderUnavailable
    redirect = None
    if item.status == "pending" and item.confirmation:
        redirect = item.confirmation.get("confirmation_url")
        if not isinstance(redirect, str):
            raise ProviderUnavailable
        url = urlsplit(redirect)
        if (
            url.scheme != "https"
            or url.username is not None
            or url.port not in (443, None)
            or not url.hostname
            or "\\" in redirect
            or not re.fullmatch(r"(?:[a-z0-9-]+\.)*(?:yookassa|yoomoney)\.ru", url.hostname)
        ):
            raise ProviderUnavailable
    return Confirmation(item.status, item.id, redirect)


async def _check_shop(client: httpx.AsyncClient, shop_id: str) -> None:
    shop = (await client.get("me")).raise_for_status().json()
    if (
        not isinstance(shop, dict)
        or shop.get("test") is not True
        or shop.get("account_id") != shop_id
        or shop.get("status") != "enabled"
    ):
        raise ProviderUnavailable


async def _exchange(client: httpx.AsyncClient, settings: Settings, order: Payment) -> Confirmation:
    shop = settings.yookassa_shop_id
    amount = {"currency": "RUB", "value": f"{order.price}.00"}
    if order.provider_id is None:
        created = order.created_at.replace(tzinfo=order.created_at.tzinfo or UTC)
        # Do not recreate an ambiguous order outside the provider's idempotency window.
        if datetime.now(UTC) - created >= timedelta(hours=23):
            return Confirmation("failed")
        await _check_shop(client, shop)
        body = {
            "amount": amount,
            "capture": order.product != "single",
            "confirmation": {"type": "redirect", "return_url": settings.yookassa_return_url},
            "metadata": {"order_id": str(order.id)},
            "description": f"LectureAI • {order.product} • {order.id}",
        }
        response = await client.post(
            "payments", json=body, headers={"Idempotence-Key": str(order.id)}
        )
        if response.status_code in {400, 401, 403, 422}:
            return Confirmation("failed")
        return _verified(response.raise_for_status().json(), order, shop)

    path = f"payments/{order.provider_id}"
    state = _verified((await client.get(path)).raise_for_status().json(), order, shop)
    if state.status != "waiting_for_capture" or order.status not in {"capturing", "canceling"}:
        return state
    await _check_shop(client, shop)
    action = "capture" if order.status == "capturing" else "cancel"
    key = uuid5(NAMESPACE_URL, f"lectureai/{order.id}/{action}")
    response = await client.post(
        f"{path}/{action}",
        json={"amount": amount} if action == "capture" else {},
        headers={"Idempotence-Key": str(key)},
    )
    return _verified(response.raise_for_status().json(), order, shop)


async def verify_payment(settings: Settings, order: Payment) -> Confirmation:
    key = settings.yookassa_secret_key.get_secret_value()
    if (
        settings.billing_mode != "yookassa_test"
        or order.provider != "yookassa_test"
        or not key.startswith("test_")
    ):
        raise ProviderUnavailable
    try:
        async with httpx.AsyncClient(
            base_url="https://api.yookassa.ru/v3/",
            auth=(settings.yookassa_shop_id, key),
            trust_env=False,
            follow_redirects=False,
            timeout=8,
        ) as client:
            return await _exchange(client, settings, order)
    except (httpx.HTTPError, ValidationError, ValueError) as exc:
        raise ProviderUnavailable from exc
