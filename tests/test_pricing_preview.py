"""The public comparison links to an isolated, stateless checkout demonstration."""

from unittest.mock import Mock

import pytest
from httpx import AsyncClient
from pydantic import ValidationError

from app.core.config import Settings
from app.db import get_session
from app.main import app
from app.services.materials import FREE_DOCUMENTS

PLANS = "/api/v1/billing/plans"
PREVIEW = "/api/v1/billing/preview"
BROWSER = {"X-EduFlow-Browser": "1"}
DEMO = "https://demo.example.com"
MAIN = "https://example.com"


@pytest.mark.parametrize(
    ("origin", "normalized"),
    [
        ("", ""),
        ("https://Demo.Example.com/", DEMO),
        ("https://demo.example.com:443/", DEMO),
        ("https://example.com:8443", "https://example.com:8443"),
        ("http://localhost:8000/", "http://localhost:8000"),
        ("http://127.0.0.1:48000", "http://127.0.0.1:48000"),
        ("http://[::1]:8000/", "http://[::1]:8000"),
        ("http://[0:0:0:0:0:0:0:1]:80/", "http://[::1]"),
    ],
)
def test_configured_origins(settings: Settings, origin: str, normalized: str) -> None:
    config = settings.model_dump()
    config.update(billing_demo_url=origin, billing_main_url=origin)
    parsed = Settings(_env_file=None, **config)
    assert parsed.billing_demo_url == parsed.billing_main_url == normalized
    assert parsed.plans_visible == bool(origin)


@pytest.mark.parametrize(
    "origin",
    [
        "//demo.example.org",
        "ftp://localhost",
        "http://demo.example.org",
        "http://localhost.example.org",
        "http://[::2]:8000",
        "https://demo.example.org:0",
        "https://demo.example.org:65536",
        "https://demo.example.org:",
        "https://demo.example.org:08443",
        "https://test:password@demo.example.org",
        "https://@demo.example.org",
        "https://demo.example.org/../",
        "https://demo.example.org?",
        "https://demo.example.org/#",
        "https://demo.example.org?next=https://example.com",
        "https://demo.example.org/path",
        "https://demo.example.org\\@example.org",
        "https://demo.example.org\n",
        "https://demo.%65xample.org",
        "https://demo..org",
        "https://127.1",
        "https://0177.0.0.1",
        "https://0x7f000001",
        "https://[::1]suffix",
    ],
)
def test_invalid_origins_are_rejected(settings: Settings, origin: str) -> None:
    config = settings.model_dump()
    config.update(billing_demo_url=origin, billing_main_url=origin)
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, **config)
    assert {e["loc"] for e in caught.value.errors()} == {
        ("billing_demo_url",),
        ("billing_main_url",),
    }


async def test_off_can_publish_the_catalog_without_enabling_billing(
    client: AsyncClient, settings: Settings, auth_headers: dict[str, str]
) -> None:
    settings.billing_main_url = MAIN
    assert not settings.plans_visible
    assert (await client.get(PLANS)).json() == {"mode": "off", "plans": []}
    settings.billing_demo_url = DEMO
    settings.billing_pro_minutes = 1250
    settings.billing_single_price = 73
    assert settings.plans_visible
    data = (await client.get(PLANS)).json()
    assert data["mode"] == "off" and data["demo_url"] == DEMO
    assert not {"main_url", "referral_bonus_minutes", "referral_count_trial"}.intersection(data)
    assert data["single_price"] == 73
    assert data["max_audio_seconds"] == settings.max_audio_seconds
    assert "test_mail" not in data
    assert data["single_max_minutes"] == settings.billing_single_max_minutes
    assert data["plans"][-1]["minutes"] == 1250
    assert (await client.get("/api/v1/billing/account", headers=auth_headers)).status_code == 404
    assert (await client.get("/api/v1/referrals", headers=auth_headers)).json() == {
        "enabled": False
    }
    assert (await client.post("/api/v1/billing/payments", headers=auth_headers)).status_code == 404

    for mode in ("demo", "yookassa_test"):
        settings.billing_mode = mode
        settings.smtp_host = "mailpit"
        enabled = (await client.get(PLANS)).json()
        assert enabled["mode"] == mode and enabled["plans"] == data["plans"]
        assert "demo_url" not in enabled
        assert enabled.get("main_url") == (MAIN if mode == "demo" else None)
        assert enabled.get("test_mail") == (True if mode == "demo" else None)
        assert enabled["referral_bonus_minutes"] == settings.referral_bonus_minutes
        assert enabled["referral_count_trial"] == settings.referral_count_trial


async def test_pricing_features_follow_the_catalog(client: AsyncClient, settings: Settings) -> None:
    settings.billing_mode = "demo"
    assert settings.plans_visible
    data = (await client.get(PLANS)).json()
    assert "main_url" not in data
    free, student, pro = data["plans"]
    assert free["documents_limit"] == FREE_DOCUMENTS
    assert student["documents_limit"] is pro["documents_limit"] is None
    for key in ("photos", "maps", "translate"):
        assert not free[key] and student[key] and pro[key]
    assert not free["speech"] and not student["speech"] and pro["speech"]


async def test_preview_is_demo_only_and_checks_the_price_and_browser(
    client: AsyncClient, settings: Settings
) -> None:
    settings.billing_demo_url = DEMO
    body = {"product": "student", "price": settings.billing_student_price, "outcome": "success"}
    for mode in ("off", "yookassa_test"):
        settings.billing_mode = mode
        assert (await client.post(PREVIEW, json=body, headers=BROWSER)).status_code == 404
        assert (await client.post(PREVIEW, json={})).status_code == 404
    settings.billing_mode = "demo"
    assert (await client.post(PREVIEW, json=body)).status_code == 403
    assert (
        await client.post(PREVIEW, json=body, headers={"X-EduFlow-Browser": "0"})
    ).status_code == 403
    settings.billing_student_price += 1
    assert (await client.post(PREVIEW, json=body, headers=BROWSER)).status_code == 409
    for invalid in (
        {"price": True},
        {"price": "199"},
        {"product": "free"},
        {"outcome": "succeeded"},
        {"quote_id": None},
    ):
        response = await client.post(PREVIEW, json={**body, **invalid}, headers=BROWSER)
        assert response.status_code == 422


async def test_guest_preview_has_no_payment_or_account_side_effects(
    client: AsyncClient, settings: Settings, monkeypatch: pytest.MonkeyPatch, queue: Mock
) -> None:
    def forbid_database() -> None:
        pytest.fail("A preview must not open a database session")

    monkeypatch.setitem(app.dependency_overrides, get_session, forbid_database)
    settings.billing_mode = "demo"
    settings.billing_pro_price = 408
    settings.billing_pro_minutes = 2150
    settings.billing_pro_questions = 127
    settings.rate_limit_enabled = True
    data = (await client.get(PLANS)).json()
    for plan in [*data["plans"][1:], {"id": "single", "price": data["single_price"]}]:
        for outcome, status in (
            ("success", "succeeded"),
            ("cancel", "canceled"),
            ("failure", "failed"),
        ):
            body = {"product": plan["id"], "price": plan["price"], "outcome": outcome}
            response = await client.post(PREVIEW, headers=BROWSER, json=body)
            assert response.status_code == 200 and not response.cookies
            assert "no-store" in response.headers["cache-control"]
            assert response.json() == {
                "product": plan["id"],
                "price": plan["price"],
                "status": status,
                "minutes": plan.get("minutes", 0),
                "questions": plan.get("questions", 0),
            }
    queue.assert_not_called()
