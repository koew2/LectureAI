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
from docx.enum.text import WD_ALIGN_PARAGRAPH
from fastapi import HTTPException
from httpx import AsyncClient
from pypdf import PdfReader
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.main import app
from app.models import AudioFile, LectureStatus, Summary
from app.services.exports import export_summary
from app.services.note_text import NoteTable, note_blocks, visible_notes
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


@pytest.mark.parametrize("extension", ["pdf", "docx"])
async def test_user_edits_are_not_repaired_as_generated_markdown(
    client: AsyncClient,
    auth_headers: dict[str, str],
    factory: async_sessionmaker[AsyncSession],
    extension: str,
) -> None:
    client.headers.update(auth_headers)
    upload = await client.post(
        "/api/v1/materials/upload", files={"file": ("Код.txt", b"Code examples")}
    )
    file_id = UUID(upload.json()["id"])
    async with factory() as session:
        lecture = await session.get(AudioFile, file_id)
        assert lecture is not None
        lecture.status = LectureStatus.completed
        summary = Summary(file_id=file_id, structured_markdown="# Код", key_points_json=[])
        session.add(summary)
        await session.commit()
        version = str(summary.id)

    for heading in ("Тег <br> в HTML", "Пример x{"):
        saved = await client.put(
            f"/api/v1/materials/{file_id}/notes",
            json={"text": "# " + heading, "version": version},
        )
        assert saved.status_code == 200
        version = saved.json()["version"]
        result = await client.get(f"/api/v1/lectures/{file_id}/summary.{extension}")
        assert result.status_code == 200
        assert heading in _read(result.content, extension)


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
    wrapped = export_summary("Запись", "# Тема\n\n- Вывод один.", ["Вывод\nодин."], extension)
    assert _read(wrapped, extension).count("Вывод") == 1


_POINTS = (
    "# Движение велосипеда\n## Контрольные точки\n\n"
    "| Точка | Путь, м | Время, с |\n"
    "|:---|:---:|---:|\n"
    "| Старт | 0 | 0 |\n"
    "| **Мост** | ==150== | 30 |\n"
    "| Финиш | 300 | 60 |"
)


def test_word_table_is_editable_with_repeated_header_and_alignment() -> None:
    data = export_summary("Запись", _POINTS, ["Скорость равна 5 м/с."], "docx")
    doc = Document(BytesIO(data))
    assert doc.core_properties.title == "Движение велосипеда"
    assert doc.paragraphs[1].text == "Контрольные точки"
    assert doc.paragraphs[-1].text == "Скорость равна 5 м/с."
    (table,) = doc.tables
    assert [[cell.text for cell in row.cells] for row in table.rows] == [
        ["Точка", "Путь, м", "Время, с"],
        ["Старт", "0", "0"],
        ["Мост", "150", "30"],
        ["Финиш", "300", "60"],
    ]
    assert table.rows[0]._tr.xpath("./w:trPr/w:tblHeader")
    assert all(c.paragraphs[0].runs[0].bold for c in table.rows[0].cells)
    assert all(c._tc.xpath("./w:tcPr/w:shd") for c in table.rows[0].cells)
    assert table.cell(2, 0).paragraphs[0].runs[0].bold
    assert table.cell(2, 1).paragraphs[0].runs[0].font.highlight_color is not None
    assert table.cell(1, 1).paragraphs[0].alignment == WD_ALIGN_PARAGRAPH.CENTER
    assert table.cell(1, 2).paragraphs[0].alignment == WD_ALIGN_PARAGRAPH.RIGHT


def test_pdf_and_search_include_visible_table_content_without_separators() -> None:
    markdown = _POINTS + "\n\n## Формулы\n| Код | Условие |\n|---|---|\n| `x**2` | x < y & z |"
    expected = (
        "Движение велосипеда\nКонтрольные точки\nТочка Путь, м Время, с\n"
        "Старт 0 0\nМост 150 30\nФиниш 300 60\nФормулы\nКод Условие\nx**2 x < y & z"
    )
    assert visible_notes(markdown) == expected
    pdf = export_summary("Запись", markdown, [], "pdf")
    assert " ".join(expected.split()) in " ".join(_read(pdf, "pdf").split())
    assert PdfReader(BytesIO(pdf)).metadata.title == "Движение велосипеда"


def test_page_sized_cell_and_many_rows_wrap_without_losing_text() -> None:
    text = "щ" * 4096
    markdown = f"| Точка | Измерения |\n|---|---|\n| Начало | {text} |\n" + "".join(
        f"| Пункт {number} | {number} |\n" for number in range(1, 100)
    )
    pages = PdfReader(BytesIO(export_summary("Путь", markdown, [], "pdf"))).pages
    assert len(pages) > 2
    page_texts = [page.extract_text() for page in pages]
    assert all("Измерения" in content for content in page_texts)
    assert "".join(page_texts).count("щ") == len(text)
    assert "Пункт 99" in page_texts[-1]
    (table,) = Document(BytesIO(export_summary("Путь", markdown, [], "docx"))).tables
    assert len(table.rows) == 101 and table.cell(1, 1).text == text


def test_oversized_repeated_header_can_span_pages() -> None:
    header = "|" + ("Ш" * 256 + "|") * 10
    markdown = header + "\n|" + "---|" * 10 + "\n|" + "Данные|" * 10
    pdf = export_summary("Длинные названия", markdown, [], "pdf")
    content = _read(pdf, "pdf")
    assert content.count("Ш") == 2560 and content.count("Данные") == 10


@pytest.mark.parametrize(
    "source",
    [
        "| A | B |\n| --- | --- |",
        "| A |\n|---|\n| 1 |",
        "|" + "A|" * 11 + "\n|" + "---|" * 11 + "\n|" + "1|" * 11,
        "| A | B |\n| --- | -- |\n| 1 | 2 |",
        "| A | B |\n| - - - | --- |\n| 1 | 2 |",
        "| A | B |\n| --- |\n| 1 | 2 |",
        "| | |\n|---|---|\n| 1 | 2 |",
        "| A | B |\n|---|---|\n| | |",
        "| A | B |\n|---|---|\n| 1 | 2 |\n| 3 | 4 | 5 |",
        "| A | B |\n|---|---|\n| 1 | 2 |\n| 3 | 4",
        "| A | B |\n|---|---|\n| 1 \\| 2 |",
        "| A | B |\n|---|---|" + "\n| 1 | 2 |" * 101,
        "|" + "A" * 257 + "| B |\n|---|---|\n| 1 | 2 |",
        "| A | B |\n|---|---|\n| 1 |" + "B" * 4097 + "|",
    ],
)
def test_invalid_or_unbounded_tables_remain_literal(source: str) -> None:
    assert list(note_blocks(source)) == source.splitlines()
    assert visible_notes(source) == source


@pytest.mark.parametrize("extension", ["pdf", "docx"])
def test_partial_table_is_literal_and_does_not_invalidate_adjacent_table(extension: str) -> None:
    broken = "| А | Б |\n|---|---|\n| **Мост** | 2 |\n| Обрыв |"
    valid = '| Значение | |\n|---|---|\n| | `<img src="no.png"/>` |'
    source = broken + "\n\n" + valid
    assert isinstance(list(note_blocks(source))[-1], NoteTable)
    assert visible_notes(source) == broken + '\nЗначение\n<img src="no.png"/>'
    data = export_summary("Проверка", source, [], extension)
    assert " ".join(broken.split()) in " ".join(_read(data, extension).split())
    if extension == "docx":
        doc = Document(BytesIO(data))
        assert not doc.inline_shapes and len(doc.tables) == 1
        assert doc.tables[0].cell(1, 1).text == '<img src="no.png"/>'
    else:
        assert '<img src="no.png"/>' in _read(data, extension)
