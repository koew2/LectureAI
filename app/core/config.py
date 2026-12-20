"""Validated configuration; credentials are supplied by the environment."""

import re
from functools import lru_cache
from ipaddress import ip_address
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import EmailStr, Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
    )

    database_url: str
    redis_url: str = "redis://localhost:6379/0"
    jwt_secret: SecretStr
    jwt_issuer: str = "eduflow"
    jwt_audience: str = "eduflow-api"
    access_token_minutes: int = Field(default=15, ge=1, le=1440)
    refresh_token_days: int = Field(default=7, ge=1, le=90)
    admin_email: EmailStr | None = None
    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_security: Literal["starttls", "ssl", "plain"] = "starttls"
    smtp_require_tls: bool = False
    smtp_from: EmailStr | None = None
    smtp_username: str = ""
    smtp_password: SecretStr = SecretStr("")
    upload_dir: Path = Path("uploads")
    max_upload_bytes: int = Field(default=100 * 1024 * 1024, ge=1)
    upload_quota_bytes: int = Field(default=2 * 1024**3, ge=1)
    upload_min_free_bytes: int = Field(default=256 * 1024**2, ge=0)
    max_audio_seconds: int = Field(default=14400, ge=1)
    rate_limit_enabled: bool = False
    auth_requests_per_minute: int = Field(default=10, ge=1, le=10000)
    chat_requests_per_minute: int = Field(default=20, ge=1, le=10000)
    uploads_per_hour: int = Field(default=10, ge=1, le=10000)
    trial_uploads_per_hour: int = Field(default=5, ge=1, le=1000)
    trial_global_per_hour: int = Field(default=40, ge=1, le=10000)
    trial_max_active: int = Field(default=100, ge=1, le=10000)
    billing_mode: Literal["off", "demo", "yookassa_test"] = "off"
    billing_demo_url: str = ""
    billing_main_url: str = ""
    billing_preserve_existing: bool = True
    billing_free_minutes: int = Field(default=30, ge=1, le=100000)
    billing_student_minutes: int = Field(default=900, ge=1, le=100000)
    billing_pro_minutes: int = Field(default=2400, ge=1, le=100000)
    billing_free_questions: int = Field(default=5, ge=1, le=10000)
    billing_student_questions: int = Field(default=50, ge=1, le=10000)
    billing_pro_questions: int = Field(default=150, ge=1, le=10000)
    billing_student_price: int = Field(default=199, ge=1, le=100000)
    billing_pro_price: int = Field(default=399, ge=1, le=100000)
    billing_single_price: int = Field(default=49, ge=1, le=100000)
    billing_single_max_minutes: int = Field(default=90, ge=1, le=1440)
    exam_min_plan: Literal["pro", "student", "free"] = "pro"
    smart_tutor_min_plan: Literal["pro", "student", "free"] = "student"
    smart_plan_min_plan: Literal["pro", "student", "free"] = "pro"
    smart_oral_free_limit: int | None = Field(default=1, ge=0)
    smart_oral_student_limit: int | None = Field(default=5, ge=0)
    smart_oral_pro_limit: int | None = Field(default=None, ge=0)
    referral_bonus_minutes: int = Field(default=60, ge=1, le=100000)
    referral_count_trial: bool = True
    telegram_bot_username: str = Field(default="", pattern=r"^([a-zA-Z0-9_]{5,32})?$")
    telegram_public_url: str = ""
    telegram_test_chat_id: int | None = Field(default=None, gt=0)
    bot_token: SecretStr = SecretStr("")
    yookassa_shop_id: str = ""
    yookassa_secret_key: SecretStr = SecretStr("")
    yookassa_return_url: str = ""
    ai_provider: Literal["openai", "deepseek", "orcarouter", "openrouter"] = "openai"
    ai_base_url: str = ""
    ai_model: str = ""
    openai_api_key: SecretStr = SecretStr("")
    deepseek_api_key: SecretStr = SecretStr("")
    orca_key: SecretStr = SecretStr("")
    openrouter_api_key: SecretStr = SecretStr("")
    ai_timeout_seconds: float = Field(default=120, gt=0)
    ai_chunk_chars: int = Field(default=12000, ge=1000, le=50000)
    ai_max_chunks: int = Field(default=80, ge=1, le=500)
    ai_max_output_tokens: int = Field(default=6000, ge=256, le=32000)
    whisper_model: str = "small"
    whisper_device: Literal["cpu", "cuda", "auto"] = "cpu"
    whisper_compute_type: str = "int8"
    whisper_language: str = ""
    lecture_stall_seconds: int = Field(default=300, ge=1, le=86400)
    lecture_watch_interval_seconds: int = Field(default=30, ge=1, le=3600)
    lecture_recovery_limit: int = Field(default=6, ge=1, le=50)

    @property
    def plans_visible(self) -> bool:
        return self.billing_mode != "off" or bool(self.billing_demo_url)

    @model_validator(mode="after")
    def check_sandbox(self) -> "Settings":
        if self.billing_mode == "off":
            return self
        # A simulator must never share storage with a merchant or production database.
        from sqlalchemy.engine import make_url

        url = make_url(self.database_url)
        if url.get_backend_name() != "sqlite" and not (url.database or "").endswith(
            f"_{self.billing_mode}_sandbox"
        ):
            raise ValueError("Billing requires a dedicated database ending in _<mode>_sandbox")
        if self.billing_mode == "yookassa_test":
            target = urlsplit(self.yookassa_return_url)
            if (
                not self.yookassa_shop_id.isdecimal()
                or not self.yookassa_secret_key.get_secret_value().startswith("test_")
                or not target.hostname
                or target.username is not None
                or not (
                    target.scheme == "https"
                    or (target.scheme == "http" and target.hostname in {"localhost", "127.0.0.1"})
                )
            ):
                raise ValueError("Configure a test shop, its test key and a return URL")
        return self

    @field_validator("billing_demo_url", "billing_main_url")
    @classmethod
    def validate_billing_origin(cls, value: str) -> str:
        """Only publish a configured web origin, never a path or a redirect URL."""
        if not value:
            return ""
        error = "Expected an HTTPS origin or a loopback HTTP origin"
        url = urlsplit(value)
        host = url.hostname
        if (
            not host
            or url.scheme not in {"http", "https"}
            or url.path not in ("", "/")
            or not value.isascii()
            or not value.isprintable()
            or any(c in value for c in " %?#\\")
            or url.port == 0
        ):
            raise ValueError(error)
        try:
            address = ip_address(host)
        except ValueError:
            # Browsers may reinterpret short, hex or octal numeric hosts as IPv4.
            labels = host.split(".")
            label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
            if (
                len(host) > 253
                or re.fullmatch(r"[0-9]+|0x[0-9a-f]*", labels[-1])
                or any(not re.fullmatch(label, part) for part in labels)
            ):
                raise ValueError(error) from None
            local = host == "localhost"
            canonical_host = host
        else:
            local = address.is_loopback
            canonical_host = str(address)
            if address.version == 6:
                host = f"[{host}]"
                canonical_host = f"[{address}]"
        # Reconstruct the authority to reject credentials and ambiguous port syntax.
        authority = f"{host}:{url.port}" if url.port is not None else host
        if url.netloc.lower() != authority or (url.scheme == "http" and not local):
            raise ValueError(error)
        default = 443 if url.scheme == "https" else 80
        port = "" if url.port in (None, default) else f":{url.port}"
        return f"{url.scheme}://{canonical_host}{port}"

    @field_validator("telegram_public_url")
    @classmethod
    def validate_telegram_public_url(cls, value: str) -> str:
        """Only generate private links from a configured site origin, never a request header."""
        if not value:
            return ""
        url = urlsplit(value)
        local = url.hostname in ("localhost", "127.0.0.1", "::1")
        if (
            not url.hostname
            or not (url.scheme == "https" or (local and url.scheme == "http"))
            or url.username is not None
            or url.password is not None
            or url.port == 0
            or url.path not in ("", "/")
            or any(c in value for c in "%?#\\")
            or any(c.isspace() or ord(c) < 32 for c in value)
        ):
            raise ValueError("TELEGRAM_PUBLIC_URL must be an HTTPS origin or local HTTP origin")
        return value.rstrip("/")

    @field_validator("ai_base_url")
    @classmethod
    def validate_ai_base_url(cls, value: str) -> str:
        """Only a local model may override the selected provider's endpoint."""
        value = value.strip()
        if not value:
            return ""
        url = urlsplit(value)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
            or "%" in url.hostname
            or url.port == 0
        ):
            raise ValueError("AI_BASE_URL must be a local HTTP(S) endpoint")
        # Pin localhost to loopback and rebuild the authority from validated components.
        host = ip_address("127.0.0.1" if url.hostname == "localhost" else url.hostname)
        if not host.is_loopback:
            raise ValueError("AI_BASE_URL must point to loopback")
        address = f"[{host}]" if host.version == 6 else str(host)
        port = f":{url.port}" if url.port is not None else ""
        return f"{url.scheme}://{address}{port}{url.path.rstrip('/')}"

    @field_validator("jwt_secret")
    @classmethod
    def validate_jwt_secret(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value().encode()) < 32:
            raise ValueError("JWT_SECRET must contain at least 32 bytes")
        return value

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: str) -> str:
        if not value.startswith(("postgresql+asyncpg://", "sqlite+aiosqlite://")):
            raise ValueError("Use postgresql+asyncpg:// (sqlite+aiosqlite:// only for tests)")
        return value


@lru_cache
def get_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
        fields = sorted({str(error["loc"][0]) for error in errors if error["loc"]})
        raise RuntimeError(f"Invalid application settings ({', '.join(fields)})") from None
