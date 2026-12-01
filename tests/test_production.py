from unittest.mock import ANY, MagicMock, Mock, call

import pytest

from app.core.config import Settings
from app.services.mail import send_registration_code
from scripts.check_production import check_environment


@pytest.mark.parametrize("security", ["ssl", "starttls"])
def test_production_requires_encrypted_smtp_for_api_and_worker(security: str) -> None:
    api = {
        "ADMIN_EMAIL": "owner@project.test",
        "SMTP_FROM": "admin@project.test",
        "SMTP_HOST": "relay.project.test",
        "SMTP_REQUIRE_TLS": "true",
        "SMTP_SECURITY": security,
        "JWT_SECRET": "test-only-secret-at-least-32-bytes-long",
        "DATABASE_URL": "postgresql+asyncpg://eduflow:test-only@postgres:5432/eduflow",
    }
    worker = {
        **api,
        "AI_MODEL": "test-model",
        "OPENAI_API_KEY": "test-only-api-key",
    }
    caddy = {"PUBLIC_DOMAIN": "lecture.project.test", "ACME_EMAIL": "owner@project.test"}
    assert check_environment(api, worker, caddy) == []

    assert check_environment({**api, "SMTP_SECURITY": "plain"}, worker, caddy) == [
        "API: use SMTP_SECURITY=ssl or starttls in production."
    ]
    assert check_environment(api, {**worker, "SMTP_SECURITY": "plain"}, caddy) == [
        "worker: use SMTP_SECURITY=ssl or starttls in production."
    ]
    assert check_environment(api, {**worker, "SMTP_REQUIRE_TLS": "false"}, caddy) == [
        "worker: enable SMTP_REQUIRE_TLS in production."
    ]


def test_required_smtp_tls_rejects_plain_before_opening_connection(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    smtp = Mock()
    monkeypatch.setattr("app.services.mail.smtplib.SMTP", smtp)
    settings = settings.model_copy(
        update={
            "smtp_host": "relay.project.test",
            "smtp_from": "admin@project.test",
            "smtp_security": "plain",
            "smtp_require_tls": True,
        }
    )
    with pytest.raises(OSError, match="SMTP requires TLS"):
        send_registration_code(settings, "student@project.test", "123456")
    smtp.assert_not_called()


@pytest.mark.parametrize("security", ["plain", "starttls"])
def test_smtp_sends_to_mailpit_or_upgrades_before_production_delivery(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, security: str
) -> None:
    smtp = MagicMock()
    monkeypatch.setattr("app.services.mail.smtplib.SMTP", smtp)
    settings = settings.model_copy(
        update={
            "smtp_host": "relay.project.test",
            "smtp_from": "admin@project.test",
            "smtp_security": security,
            "smtp_require_tls": security == "starttls",
        }
    )
    send_registration_code(settings, "student@project.test", "123456")
    expected = []
    if security == "starttls":
        expected.append(call.starttls(context=ANY))
    expected.append(call.send_message(ANY))
    assert smtp.return_value.method_calls == expected
