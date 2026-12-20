from xml.etree import ElementTree

from httpx import AsyncClient

from app.core.config import Settings
from app.services.transcription import SUPPORTED_LANGUAGES


async def test_public_pages_use_the_same_lectureai_icon(client: AsyncClient) -> None:
    icon = "/assets/lectureai.svg"
    for path in ("/", "/admin"):
        page = await client.get(path)
        assert page.status_code == 200
        assert "LectureAI" in page.text
        assert f'href="{icon}"' in page.text and f'src="{icon}"' in page.text
    response = await client.get(icon)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/svg+xml")
    root = ElementTree.fromstring(response.content)
    assert root.get("viewBox") == "0 0 15 25"
    assert [bar.get("fill") for bar in root] == ["#7961df", "#a896ff"]


async def test_new_releases_revalidate_pages_and_nested_modules(client: AsyncClient) -> None:
    for path in (
        "/",
        "/admin",
        "/assets/pricing.js",
        "/assets/landing.css",
        "/assets/demo-lectures.json",
    ):
        response = await client.get(path)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-cache"
        if path.startswith("/assets/"):
            cached = await client.get(path, headers={"If-None-Match": response.headers["etag"]})
            assert cached.status_code == 304 and not cached.content
            assert cached.headers["cache-control"] == "no-cache"


async def test_upload_options_follow_server_settings_without_exposing_credentials(
    client: AsyncClient, settings: Settings
) -> None:
    settings.max_audio_seconds = 3625
    settings.whisper_language = "ru"
    settings.ai_base_url = "http://127.0.0.1:8080/v1"
    response = await client.get("/api/v1/lecture-options")
    assert response.status_code == 200
    assert response.json() == {
        "default_language": "ru",
        "languages": sorted(SUPPORTED_LANGUAGES),
        "max_upload_bytes": settings.max_upload_bytes,
        "max_audio_seconds": 3625,
        "local_ai": True,
        "simulated_ai": False,
    }
    settings.ai_model = "local-simulation"
    assert (await client.get("/api/v1/lecture-options")).json()["simulated_ai"] is True
    settings.ai_base_url = ""
    assert (await client.get("/api/v1/lecture-options")).json()["simulated_ai"] is False
