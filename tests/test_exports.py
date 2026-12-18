"""Verify exported document content and the two separate sources of downloads."""

import json
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import unquote
from uuid import UUID, uuid4

import pytest
from docx import Document
from fastapi import HTTPException
from httpx import AsyncClient
from pypdf import PdfReader
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.main import app
from app.models import AudioFile, LectureStatus, Summary
from app.services.exports import export_summary
from tests.conftest import register_and_login


def _read(data: bytes, extension: str) -> str:
    if extension == "docx":
        doc = Document(BytesIO(data))
        return "\n".join(p.text for p in doc.paragraphs)
    return "\n".join(p.extract_text() for p in PdfReader(BytesIO(data)).pages)


@pytest.mark.parametrize("extension", ["pdf", "docx"])
async def test_download_is_private_and_requires_a_finished_summary(
    client: AsyncClient,
    auth_headers: dict[str, str],
    factory: async_sessionmaker[AsyncSession],
    extension: str,
) -> None:
    response = await client.post(
        "/api/v1/lectures/upload", headers=auth_headers, files={"file": ("Экология.m4a", b"test")}
    )
    file_id = UUID(response.json()["id"])
    url = f"/api/v1/lectures/{file_id}/summary.{extension}"
    assert (await client.get(url)).status_code == 401
    assert (await client.get(url, headers=auth_headers)).status_code == 409
    async with factory() as session:
        lecture = await session.get(AudioFile, file_id)
        assert lecture is not None
        lecture.status = LectureStatus.completed
        session.add(
            Summary(
                file_id=file_id,
                structured_markdown="# Фотосинтез<br>Растения используют **свет**.",
                key_points_json=["Образуется кислород."],
            )
        )
        await session.commit()
    result = await client.get(url, headers=auth_headers)
    assert result.status_code == 200
    assert result.headers["cache-control"] == "private, no-store"
    assert result.headers["x-content-type-options"] == "nosniff"
    assert unquote(result.headers["content-disposition"]) == (
        f"attachment; filename*=UTF-8''Экология — конспект.{extension}"
    )
    assert result.headers["content-type"] == (
        "application/pdf"
        if extension == "pdf"
        else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    content = _read(result.content, extension)
    assert "Фотосинтез" in content and "Растения используют свет." in content
    assert "Ключевые мысли" in content and "Образуется кислород." in content
    assert "<br>" not in content and "**" not in content

    other = await register_and_login(client, "other@example.com")
    other_headers = {"Authorization": f"Bearer {other['access_token']}"}
    assert (await client.get(url, headers=other_headers)).status_code == 404
    assert (await client.get(f"/api/v1/examples/{file_id}/summary.{extension}")).status_code == 404


async def test_export_limit_precedes_rendering(
    client: AsyncClient,
    auth_headers: dict[str, str],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.rate_limit_enabled = True
    limiter = AsyncMock()
    limiter.check.side_effect = HTTPException(429, "Too many requests")
    monkeypatch.setattr(app.state, "rate_limiter", limiter, raising=False)
    url = f"/api/v1/lectures/{uuid4()}/summary.pdf"
    assert (await client.get(url, headers=auth_headers)).status_code == 429
    assert limiter.check.call_args.args[0] == "export"


@pytest.mark.parametrize("extension", ["pdf", "docx"])
async def test_trial_download_requires_its_own_unexpired_cookie(
    client: AsyncClient,
    factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    extension: str,
) -> None:
    monkeypatch.setattr(app.state, "rate_limiter", AsyncMock(), raising=False)
    trial = await client.post(
        "/api/v1/trials/upload",
        headers={"X-EduFlow-Browser": "1"},
        files={"file": ("Эксперимент.wav", b"sample")},
    )
    assert trial.status_code == 202
    file_id = UUID(trial.json()["id"])
    url = f"/api/v1/trials/{file_id}/summary.{extension}"
    assert (await client.get(url)).status_code == 409
    async with factory() as session:
        lecture = await session.get(AudioFile, file_id)
        assert lecture is not None
        lecture.status = LectureStatus.completed
        session.add(
            Summary(
                file_id=file_id,
                structured_markdown="Наблюдаем за растением.",
                key_points_json=["Появился лист."],
            )
        )
        await session.commit()
        assert (await client.get(url, headers={"Cookie": ""})).status_code == 404
        result = await client.get(url)
        assert result.status_code == 200 and result.headers["cache-control"] == "private, no-store"
        assert "Появился лист." in _read(result.content, extension)
        lecture.trial_expires_at = datetime.now(UTC) - timedelta(minutes=1)
        await session.commit()
        assert (await client.get(url)).status_code == 404


@pytest.mark.parametrize("extension", ["pdf", "docx"])
async def test_public_downloads_use_only_the_packaged_examples(
    client: AsyncClient, extension: str
) -> None:
    path = Path(__file__).parents[1] / "app" / "web" / "assets" / "demo-lectures.json"
    examples = json.loads(path.read_text(encoding="utf-8"))
    assert len(examples) >= 6
    for example in examples:
        url = f"/api/v1/examples/{example['slug']}/summary.{extension}"
        result = await client.get(url, params={"markdown": "do not render"})
        assert result.status_code == 200
        assert result.headers["cache-control"].startswith("public")
        text = " ".join(_read(result.content, extension).split())
        assert "do not render" not in text
        for expected in [example["title"], example["markdown"], *example["key_points"]]:
            assert " ".join(expected.split()) in text
    assert (await client.get("/api/v1/examples/memory/summary.html")).status_code == 422


@pytest.mark.parametrize("extension", ["pdf", "docx"])
def test_long_summary_is_editable_or_paginated_and_treats_markup_as_text(extension: str) -> None:
    paragraph = 'Условие `x < y` & **вывод**. <img src="local.png"/>'
    markdown = (
        "# Логика\n## Условия\n1. Начало\n2. Решение\n### Примеры\n"
        + (paragraph + "\n") * 60
        + "1) Проверка\n2) Конец\x00"
    )
    data = export_summary("Лекция", markdown, ["Главная мысль."], extension)
    if extension == "docx":
        doc = Document(BytesIO(data))
        assert [p.style.name for p in doc.paragraphs[:5]] == [
            "Title",
            "Heading 1",
            "List Number",
            "List Number",
            "Heading 2",
        ]
        assert doc.paragraphs[-1].style.name == "List Bullet"
        assert any(run.bold and run.text == "вывод" for run in doc.paragraphs[5].runs)
        assert not doc.inline_shapes
        doc.paragraphs[0].text = "Новый заголовок"
        changed = BytesIO()
        doc.save(changed)
        assert _read(changed.getvalue(), extension).startswith("Новый заголовок")
    else:
        pages = PdfReader(BytesIO(data)).pages
        assert len(pages) >= 2
        assert "Логика" in pages[0].extract_text()
        assert "Главная мысль." in pages[-1].extract_text()
    text = _read(data, extension)
    assert text.count('Условие x < y & вывод. <img src="local.png"/>') == 60
    assert "Конец" in text and "Главная мысль." in text


@pytest.mark.parametrize("extension", ["pdf", "docx"])
def test_recovered_outline_is_not_duplicated(extension: str) -> None:
    data = export_summary("Запись", "# Тема\n\n- Вывод один.", ["Вывод один."], extension)
    text = _read(data, extension)
    assert text.count("Вывод один.") == text.count("Ключевые мысли") == 1
