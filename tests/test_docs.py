from base64 import b64encode
from hashlib import sha384
from html.parser import HTMLParser

from httpx import URL, AsyncClient

from app.api.deps import DOCS_COOKIE
from app.core.config import Settings
from tests.conftest import register_and_login

DOCS_PATHS = ("/docs", "/openapi.json", "/redoc", "/docs/oauth2-redirect")


class PageResources(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.urls: list[tuple[str, str | None]] = []
        self.icons: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag in {"script", "link"}:
            url = attributes.get("src" if tag == "script" else "href")
            assert url is not None, "Document scripts must be served from a local file"
            if tag == "link" and attributes.get("rel") == "icon":
                self.icons.append(url)
                return
            self.urls.append((url, attributes.get("integrity")))


async def test_documentation_uses_local_assets_with_integrity(
    client: AsyncClient, settings: Settings
) -> None:
    settings.admin_email = "admin@example.com"
    await register_and_login(client, settings.admin_email)
    verified_resources = set()
    for path in ("/docs", "/redoc", "/docs/oauth2-redirect"):
        response = await client.get(path)
        assert response.status_code == 200
        directives = response.headers["content-security-policy"].split("; ")
        assert "script-src 'self'" in directives
        assert "connect-src 'self'" in directives
        assert "frame-ancestors 'none'" in directives
        if path == "/redoc":
            assert "worker-src blob:" in directives

        resources = PageResources()
        resources.feed(response.text)
        assert resources.icons == ["/assets/lectureai.svg"]
        assert (await client.get(resources.icons[0])).status_code == 200
        for url, integrity in resources.urls:
            assert url.startswith("/assets/docs/")
            asset = await client.get(url)
            assert asset.status_code == 200
            if url.endswith("/swagger-init.js"):
                assert "validatorUrl: null" in asset.text
                assert "queryConfigEnabled: false" in asset.text
                continue
            digest = b64encode(sha384(asset.content).digest()).decode()
            assert integrity == f"sha384-{digest}"
            verified_resources.add(url.rsplit("/", 1)[-1])

    assert verified_resources == {
        "swagger-ui-bundle.js",
        "swagger-ui.css",
        "redoc.standalone.js",
        "oauth2-redirect.js",
    }


async def test_documentation_is_only_served_to_admins(
    client: AsyncClient, settings: Settings
) -> None:
    settings.admin_email = "admin@example.com"
    for path in DOCS_PATHS:
        assert (await client.get(path)).status_code == 401

    member = await register_and_login(client)
    member_headers = {"Authorization": f"Bearer {member['access_token']}"}
    assert DOCS_COOKIE not in client.cookies
    for path in DOCS_PATHS:
        assert (await client.get(path, headers=member_headers)).status_code == 403

    admin = await register_and_login(client, settings.admin_email)
    for path in DOCS_PATHS:
        response = await client.get(path)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
    assert "/openapi.json" in (await client.get("/docs")).text
    schema = (await client.get("/openapi.json")).json()
    assert "/api/v1/auth/refresh" in schema["paths"]
    assert "/api/v1/lectures/{file_id}/chat" in schema["paths"]
    assert schema["components"]["securitySchemes"]["OAuth2PasswordBearer"]["type"] == "oauth2"
    assert all(path not in schema["paths"] for path in DOCS_PATHS)
    assert (await client.get("/api/v1/admin/processing")).status_code == 401

    settings.admin_email = None
    assert (await client.get("/docs")).status_code == 403
    settings.admin_email = "admin@example.com"
    client.cookies.clear()
    admin_headers = {"Authorization": f"Bearer {admin['access_token']}"}
    assert (await client.get("/openapi.json", headers=admin_headers)).status_code == 200


async def test_docs_cookie_rotates_and_is_revoked_on_logout(
    client: AsyncClient, settings: Settings
) -> None:
    client.base_url = URL("https://test")
    settings.admin_email = "admin@example.com"
    admin = await register_and_login(client, settings.admin_email)
    old_cookie = client.cookies[DOCS_COOKIE]
    refresh = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": admin["refresh_token"]}
    )
    assert refresh.status_code == 200
    attributes = refresh.headers["set-cookie"].lower()
    assert all(
        attribute in attributes for attribute in ("; httponly", "; secure", "; samesite=strict")
    )
    current_cookie = client.cookies[DOCS_COOKIE]
    assert current_cookie != old_cookie
    assert (await client.get("/openapi.json")).status_code == 200
    assert (
        await client.get("/openapi.json", headers={"Cookie": f"{DOCS_COOKIE}={old_cookie}"})
    ).status_code == 401

    logout = await client.post(
        "/api/v1/auth/logout", json={"refresh_token": refresh.json()["refresh_token"]}
    )
    assert logout.status_code == 204 and DOCS_COOKIE not in client.cookies
    assert (await client.get("/docs")).status_code == 401
    assert (
        await client.get("/openapi.json", headers={"Cookie": f"{DOCS_COOKIE}={current_cookie}"})
    ).status_code == 401


async def test_browser_restores_tabs_and_revokes_docs_with_the_same_cookie(
    client: AsyncClient, settings: Settings
) -> None:
    from app.api.deps import BROWSER_COOKIE

    client.base_url = URL("https://test")
    settings.admin_email = "admin@example.com"
    headers = {"X-EduFlow-Browser": "1"}
    path = "/api/v1/auth/session"
    assert (await client.post(path, headers=headers)).status_code == 204
    await register_and_login(client, settings.admin_email)
    login = await client.post(
        "/api/v1/auth/login",
        headers=headers,
        data={"username": settings.admin_email, "password": "StrongPassword123!"},
    )
    assert login.status_code == 200 and login.json()["is_admin"]
    assert "refresh_token" not in login.json()
    assert DOCS_COOKIE not in client.cookies
    browser_cookie = client.cookies[BROWSER_COOKIE]
    assert browser_cookie not in login.text
    attributes = login.headers["set-cookie"].lower()
    assert all(
        attribute in attributes for attribute in ("; httponly", "; secure", "; samesite=strict")
    )
    assert (await client.post(path)).status_code == 401
    assert (await client.post("/api/v1/auth/logout")).status_code == 401
    for _ in range(2):
        restored = await client.post(path, headers=headers)
        assert restored.status_code == 200
        assert restored.headers["cache-control"] == "no-store"
        assert restored.json()["user_id"] == login.json()["user_id"]
        assert "refresh_token" not in restored.json()
        assert restored.json()["access_token"] != login.json()["access_token"]
        assert client.cookies[BROWSER_COOKIE] == browser_cookie
        assert (await client.get("/docs")).status_code == 200
    logout = await client.post("/api/v1/auth/logout", headers=headers)
    assert logout.status_code == 204 and BROWSER_COOKIE not in client.cookies
    assert (await client.get("/docs")).status_code == 401
    stale = {**headers, "Cookie": f"{BROWSER_COOKIE}={browser_cookie}"}
    assert (await client.get("/docs", headers=stale)).status_code == 401
    assert (await client.post(path, headers=stale)).status_code == 204
    assert (await client.post("/api/v1/auth/logout", headers=headers)).status_code == 204


async def test_browser_member_can_reload_without_documentation_access(
    client: AsyncClient, settings: Settings
) -> None:
    settings.admin_email = "admin@example.com"
    await register_and_login(client)
    headers = {"X-EduFlow-Browser": "1"}
    login = await client.post(
        "/api/v1/auth/login",
        headers=headers,
        data={"username": "student@example.com", "password": "StrongPassword123!"},
    )
    assert login.status_code == 200 and not login.json()["is_admin"]
    assert (await client.get("/docs")).status_code == 401
    restored = await client.post("/api/v1/auth/session", headers=headers)
    assert restored.status_code == 200 and not restored.json()["is_admin"]
    assert restored.json()["username"] == login.json()["username"] == "Тестовый пользователь"
    access = {"Authorization": f"Bearer {restored.json()['access_token']}"}
    assert (await client.get("/api/v1/lectures", headers=access)).status_code == 200
    assert (await client.get("/api/v1/admin/events", headers=access)).status_code == 403
