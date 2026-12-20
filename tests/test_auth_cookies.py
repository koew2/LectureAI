"""A browser shares the same cookie jar across ports on one host."""

from collections.abc import AsyncIterator
from typing import Literal

import pytest
from httpx import URL, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.db import get_session
from app.main import app
from app.models import Base
from tests.conftest import register_and_login

AUTH = "/api/v1/auth"
BROWSER = {"X-EduFlow-Browser": "1"}
ADMIN = "admin@example.com"
MEMBER = "student@example.com"
Mode = Literal["off", "demo", "yookassa_test"]


async def test_browser_logins_and_logouts_are_independent_across_ports(
    client: AsyncClient, settings: Settings
) -> None:
    # Even with identical test keys and user records, a different port's cookie
    # must neither authorize the request nor be revoked by a local logout.
    settings.admin_email = ADMIN
    await register_and_login(client, MEMBER)
    await register_and_login(client, ADMIN)
    sites: tuple[tuple[Mode, int, str, str], ...] = (
        ("off", 8000, ADMIN, "eduflow_session"),
        ("demo", 48000, MEMBER, "eduflow_session_demo"),
        ("yookassa_test", 38000, ADMIN, "eduflow_session_yookassa_test"),
    )
    client.cookies.set("unrelated", "preserve")
    saved = {"unrelated": "preserve"}
    for mode, port, email, name in sites:
        settings.billing_mode = mode
        client.base_url = URL(f"https://test:{port}")
        assert (await client.post(f"{AUTH}/session", headers=BROWSER)).status_code == 204
        login = await client.post(
            f"{AUTH}/login",
            headers=BROWSER,
            data={"username": email, "password": "StrongPassword123!"},
        )
        assert login.status_code == 200 and login.json()["is_admin"] == (email == ADMIN)
        saved[name] = client.cookies[name]
        assert dict(client.cookies) == saved

    for mode, port, email, name in reversed(sites):
        settings.billing_mode = mode
        client.base_url = URL(f"https://test:{port}")
        restored = await client.post(f"{AUTH}/session", headers=BROWSER)
        assert restored.status_code == 200 and restored.json()["is_admin"] == (email == ADMIN)
        assert (await client.get("/docs")).status_code == (200 if email == ADMIN else 401)
        assert (await client.post(f"{AUTH}/logout", headers=BROWSER)).status_code == 204
        saved.pop(name)
        assert dict(client.cookies) == saved
        assert (await client.post(f"{AUTH}/session", headers=BROWSER)).status_code == 204
        assert (await client.get("/docs")).status_code == 401


@pytest.mark.parametrize("mode", ["demo", "yookassa_test"])
async def test_sandbox_docs_rotation_and_browser_login_keep_main_docs(
    client: AsyncClient, settings: Settings, mode: Literal["demo", "yookassa_test"]
) -> None:
    settings.admin_email = ADMIN
    client.base_url = URL("https://test:8000")
    await register_and_login(client, ADMIN)
    main_cookie = client.cookies["eduflow_docs"]

    client.base_url = URL("https://test:48000")
    settings.billing_mode = mode
    assert (await client.get("/docs")).status_code == 401
    await register_and_login(client, MEMBER)
    credentials = {"username": ADMIN, "password": "StrongPassword123!"}
    login = await client.post(f"{AUTH}/login", data=credentials)
    name = f"eduflow_docs_{mode}"
    initial = client.cookies[name]
    refresh = await client.post(
        f"{AUTH}/refresh", json={"refresh_token": login.json()["refresh_token"]}
    )
    assert refresh.status_code == 200 and client.cookies[name] != initial
    assert (await client.get("/openapi.json")).status_code == 200
    logout = await client.post(
        f"{AUTH}/logout", json={"refresh_token": refresh.json()["refresh_token"]}
    )
    assert logout.status_code == 204 and name not in client.cookies
    assert (await client.get("/docs")).status_code == 401

    assert (await client.post(f"{AUTH}/login", data=credentials)).status_code == 200
    assert name in client.cookies
    member = await client.post(
        f"{AUTH}/login", headers=BROWSER, data={**credentials, "username": MEMBER}
    )
    assert member.status_code == 200 and name not in client.cookies
    assert (await client.get("/docs")).status_code == 401
    settings.billing_mode = "off"
    client.base_url = URL("https://test:8000")
    assert client.cookies["eduflow_docs"] == main_cookie
    assert (await client.get("/docs")).status_code == 200
    assert (await client.post(f"{AUTH}/session", headers=BROWSER)).status_code == 204


async def test_browser_and_docs_require_a_live_session_in_the_current_database(
    client: AsyncClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.admin_email = ADMIN
    await register_and_login(client, ADMIN)
    docs = client.cookies["eduflow_docs"]
    browser = await client.post(
        f"{AUTH}/login", headers=BROWSER, data={"username": ADMIN, "password": "StrongPassword123!"}
    )
    assert browser.status_code == 200
    session_cookie = client.cookies["eduflow_session"]

    engine = create_async_engine("sqlite+aiosqlite://")
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def sandbox_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        with monkeypatch.context() as sandbox:
            sandbox.setattr(settings, "billing_mode", "demo")
            sandbox.setitem(app.dependency_overrides, get_session, sandbox_session)
            # The sandbox has a different account with the same email and test signing key.
            await register_and_login(client, ADMIN)
            foreign = {**BROWSER, "Cookie": f"eduflow_session_demo={session_cookie}"}
            assert (await client.post(f"{AUTH}/session", headers=foreign)).status_code == 204
            assert (await client.get("/docs", headers=foreign)).status_code == 401
            foreign_docs = {"Cookie": f"eduflow_docs_demo={docs}"}
            assert (await client.get("/docs", headers=foreign_docs)).status_code == 401
            assert (await client.post(f"{AUTH}/logout", headers=foreign)).status_code == 204
    finally:
        await engine.dispose()

    restored = await client.post(f"{AUTH}/session", headers=BROWSER)
    assert restored.status_code == 200 and restored.json()["user_id"] == browser.json()["user_id"]
    assert (await client.get("/docs")).status_code == 200
