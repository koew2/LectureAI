"""Study sources share the audio library, but never consume a minute or a trial."""

import asyncio
import csv
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from docx import Document
from docx.enum.text import WD_COLOR_INDEX
from httpx import AsyncClient, Response
from PIL import Image
from pypdf import PdfReader
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.billing_models import SandboxEntry
from app.core.config import Settings
from app.db import get_session
from app.main import app
from app.models import AudioFile
from app.services.ai import AIService, AIUnavailable
from app.services.material_extract import MaterialError
from app.services.processing import process_lecture
from tests.conftest import register_and_login
from tests.test_checkout import _buy, _confirm
from tests.test_postgres import postgres_factory as postgres_factory
from tests.test_processing import study_notes

Factory = async_sessionmaker[AsyncSession]
FILES = "/api/v1/lectures"
M = "/api/v1/materials"
INPUT = "Планета движется по орбите.\nПериод (Земля) — 365 дней."
EDIT = "# Орбита\n## Сутки\n- Планета **Земля**\n- ==E = mc²==\n<script>текст</script>"


async def upload(
    client: AsyncClient, name: str = "Занятие.txt", content: bytes = INPUT.encode()
) -> Response:
    return await client.post(f"{M}/upload", files={"file": (name, content)})


async def finish(
    file: str, factory: Factory, settings: Settings, body: str = "# Механика\nТезис"
) -> None:
    notes = study_notes()
    notes.structured_markdown = body
    notes.flashcards[0].question = '# Как "стать" <первым>?\tПроверка'
    notes.flashcards[0].answer = "Кириллица\n5 > 4 & [sound:пример]"
    ai = Mock()
    ai.generate_notes = AsyncMock(return_value=notes)
    transcriber = Mock()
    await process_lecture(UUID(file), factory, transcriber, ai, settings)
    transcriber.transcribe.assert_not_called()
    ai.generate_notes.assert_awaited_once_with(INPUT, language=None)


@pytest.fixture
async def student(client: AsyncClient, auth_headers: dict[str, str]) -> AsyncClient:
    client.headers.update(auth_headers)
    return client


async def test_recording_idempotent_after_lost_first_response(
    student: AsyncClient, queue: Mock
) -> None:
    key = "c460d384-39b7-4155-81f9-0fefa78811bb"

    async def record() -> str:
        result = await student.post(
            FILES + "/upload",
            files={"file": ("lecture.wav", b"data")},
            headers={"X-Recording-Id": key},
        )
        assert result.status_code == 202
        return str(result.json()["id"])

    ident = await record()
    assert await record() == ident
    queue.assert_called_once()
    other = await register_and_login(student, "second@example.com")
    student.headers["Authorization"] = "Bearer " + other["access_token"]
    assert await record() != ident
    assert (await student.get(FILES + "/" + ident)).status_code == 404
    assert queue.call_count == 2


async def test_photo_source_is_normalized_private_and_limited(
    student: AsyncClient, factory: Factory, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = BytesIO()
    metadata = Image.Exif()
    metadata[315] = "Private name"
    Image.new("RGB", (80, 60), "white").save(raw, format="PNG", exif=metadata)
    settings.max_upload_bytes = 100000
    monkeypatch.setattr("app.services.material_extract.extract_photo_text", lambda _: INPUT)
    assert (await upload(student, "scan.png", b"bad")).status_code == 422
    file = (await upload(student, "Доска.png", raw.getvalue())).json()["id"]
    await finish(file, factory, settings)
    async with factory() as session:
        lecture = await session.get(AudioFile, UUID(file))
        assert lecture and lecture.filename == "Доска.png" and lecture.source_kind == "photo"
        with Image.open(Path(lecture.file_path)) as stored:
            assert stored.format == "JPEG" and not stored.getexif()
    path = f"{M}/{file}/image"
    image = await student.get(path)
    assert (
        image.headers["content-type"] == "image/jpeg"
        and "no-store" in image.headers["cache-control"]
    )
    assert b"Private name" not in image.content
    settings.billing_mode = "demo"
    assert (await student.get(path)).status_code == 403
    other = await register_and_login(student, "photo@example.com")
    student.headers["Authorization"] = "Bearer " + other["access_token"]
    assert (await student.get(path)).status_code == 404


async def test_search_distinguishes_formulas_and_paired_markup_before_paging(
    student: AsyncClient, factory: Factory, settings: Settings
) -> None:
    first = (await upload(student, "Алгебра.txt")).json()["id"]
    await finish(first, factory, settings, "Пример **x2** и ==итог==")
    second = (await upload(student, "Физика.txt")).json()["id"]
    await finish(
        second,
        factory,
        settings,
        "Пример x**2 и **итог**\n\n| Точка | Путь |\n|---|---|\n| Мост | 150 |",
    )
    # SQLite timestamps can tie within one second. Force the false positive
    # ahead of the actual match even when the UUID tie-breaker changes.
    async with factory.begin() as session:
        original = await session.get(AudioFile, UUID(first))
        assert original
        original.created_at = datetime(2020, 1, 1, tzinfo=UTC)

    async def ids(term: str, offset: int = 0) -> list[str]:
        r = await student.get(FILES, params={"q": term, "limit": 1, "offset": offset})
        assert r.status_code == 200
        return [row["id"] for row in r.json()]

    assert await ids("x2") == [first]
    assert await ids("x**2 и итог") == [second]
    assert await ids("итог", 1) == [first]
    assert await ids("==итог==") == []
    assert await ids("физика") == [second]
    assert await ids("Мост 150") == [second]
    assert await ids("|---|") == []


async def test_documents_in_library_search_edits_regeneration_and_exports(
    student: AsyncClient, factory: Factory, settings: Settings
) -> None:
    file = (await upload(student)).json()["id"]
    await finish(file, factory, settings)
    path = f"{FILES}/{file}"
    tools = f"{M}/{file}"
    item = (await student.get(path)).json()
    assert item["source_kind"] == "document" and item["status"] == "completed"
    assert item["duration"] is None and all(point is None for point in item["point_segments"])
    assert item["transcription"] == {"raw_text": INPUT, "clean_text": INPUT, "timestamps_json": []}
    assert (await student.get(path + "/audio")).status_code == 404
    assert (await student.post(path + "/retry", json={"language": "ru"})).status_code == 422
    version = item["notes"]["version"]
    for value in ("  ", "a\x00b", "a" * 100001):
        assert (
            await student.put(tools + "/notes", json={"text": value, "version": version})
        ).status_code == 422
    payload = {"text": EDIT, "version": version}
    first = await student.put(tools + "/notes", json=payload)
    assert first.status_code == 200 and first.json()["edited"]
    assert (await student.put(tools + "/notes", json=payload)).status_code == 409
    assert (await student.get(path)).json()["notes"]["text"] == EDIT
    for term, field in (("планета земля", "summary_match"), ("(земля)", "transcript_match")):
        results = (await student.get(FILES, params={"q": term})).json()
        assert len(results) == 1 and term in results[0][field].lower()
    for term in (".*", "механика", "[А-Я]"):
        assert not (await student.get(FILES, params={"q": term})).json()
    assert (await student.post(path + "/retry", json={})).status_code == 202
    assert (await student.get(FILES, params={"q": "Период"})).json() == []
    assert (await student.get(path)).json()["notes"]["text"] == EDIT
    await finish(file, factory, settings, "# Замена\nИзменённый конспект")
    notes = (await student.get(path)).json()["notes"]
    assert notes["version"] != first.json()["version"]
    assert notes["text"] == EDIT and "Замена" in notes["original"]
    pdf = PdfReader(BytesIO((await student.get(path + "/summary.pdf")).content))
    assert "E = mc²" in pdf.pages[0].extract_text() and "==E" not in pdf.pages[0].extract_text()
    doc = Document(BytesIO((await student.get(path + "/summary.docx")).content))
    runs = [r for p in doc.paragraphs for r in p.runs]
    assert any(
        r.font.highlight_color == WD_COLOR_INDEX.YELLOW and r.text == "E = mc²" for r in runs
    )
    assert any(r.bold and r.text == "Земля" for r in runs)
    assert "<script>текст</script>" in [p.text for p in doc.paragraphs]


async def test_anki_and_private_materials_are_owner_only(
    student: AsyncClient, settings: Settings, factory: Factory
) -> None:
    file = (await upload(student)).json()["id"]
    tools = f"{M}/{file}"
    assert (await student.get(tools + "/anki")).status_code == 404
    await finish(file, factory, settings)
    notes = (await student.get(f"{FILES}/{file}")).json()["notes"]
    response = await student.get(tools + "/anki")
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    assert response.text.startswith("#separator:tab\n#html:true\n")
    cards = list(csv.reader(StringIO(response.text.split("\n", 2)[2]), delimiter="\t"))
    assert cards == [
        [
            '# Как "стать" &lt;первым&gt;?&#9;Проверка',
            "Кириллица<br>5 &gt; 4 &amp; &#91;sound:пример]",
        ]
    ]
    other = await register_and_login(student, "another@example.com")
    student.headers["Authorization"] = "Bearer " + other["access_token"]
    assert not (await student.get(FILES, params={"q": "Период"})).json()
    assert not (await student.get(FILES, params={"q": "Тезис"})).json()
    assert (await student.get(tools + "/anki")).status_code == 404
    assert (
        await student.put(tools + "/notes", json={"text": EDIT, "version": notes["version"]})
    ).status_code == 404
    translate = {"language": "fr", "version": notes["version"]}
    assert (await student.post(tools + "/translation", json=translate)).status_code == 404


async def test_translation_uses_only_saved_version_and_checks_current_plan(
    student: AsyncClient, factory: Factory, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.billing_mode = "demo"
    file = (await upload(student)).json()["id"]
    await finish(file, factory, settings)
    version = (await student.get(f"{FILES}/{file}")).json()["notes"]["version"]
    tools = f"{M}/{file}"
    request = {"version": version, "language": "en"}
    call = AsyncMock(return_value="Translated")
    monkeypatch.setattr(AIService, "_completion", call)
    assert (await student.post(tools + "/translation", json=request)).status_code == 403
    call.assert_not_awaited()
    paid = await _buy(student)
    await _confirm(student, paid.json()["id"])
    access = (await student.get(M + "/access")).json()
    assert access["maps"] and access["photos"] and access["translate"] and not access["speech"]
    assert access["documents_left"] is None
    changed = await student.put(tools + "/notes", json={"version": version, "text": EDIT})
    assert (await student.post(tools + "/translation", json=request)).status_code == 409
    request.update(version=changed.json()["version"])
    assert (
        await student.post(tools + "/translation", json={**request, "language": "zz"})
    ).status_code == 422
    assert (await student.post(tools + "/translation", json=request)).json()["text"] == "Translated"
    assert "English" in call.await_args.args[0] and call.await_args.args[1] == EDIT
    call.side_effect = AIUnavailable("sensitive provider error")
    error = await student.post(tools + "/translation", json=request)
    assert error.status_code == 503 and "sensitive" not in error.text
    assert (await student.get(f"{FILES}/{file}")).json()["notes"]["text"] == EDIT


async def test_translation_keeps_tail_respects_input_budget_and_rejects_partial_result(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = AIService(settings)
    settings.ai_chunk_chars = 1000
    source = "Тема. " * 240 + "Последняя строка."
    call = AsyncMock(side_effect=lambda instruction, content, **kwargs: content)
    monkeypatch.setattr(service, "_completion", call)
    translated = await service.translate_notes(source, "French")
    assert " ".join(translated.split()) == " ".join(source.split())
    assert call.await_count == 2 and all("French" in item.args[0] for item in call.await_args_list)
    call.reset_mock()
    call.side_effect = ["start", AIUnavailable()]
    with pytest.raises(AIUnavailable):
        await service.translate_notes(source, "Spanish")
    settings.ai_max_chunks = 1
    call.reset_mock()
    with pytest.raises(AIUnavailable):
        await service.translate_notes(source, "Spanish")
    call.assert_not_awaited()


async def test_free_document_limits_release_failure_and_renew_without_billing_minutes(
    student: AsyncClient, factory: Factory, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.billing_mode = "demo"
    assert (await upload(student, "scan.png")).status_code == 403
    assert (await upload(student, "file.wav")).status_code == 415
    assert (await upload(student, content=b"")).status_code == 400
    assert (await upload(student, content=b"x" * 2049)).status_code == 413
    ids = [(await upload(student)).json()["id"] for _ in range(2)]
    failed = (await upload(student, "broken.pdf")).json()["id"]
    assert (await upload(student)).status_code == 403
    with pytest.raises(MaterialError):
        await process_lecture(UUID(failed), factory, Mock(), Mock(), settings)
    assert (await student.get(M + "/access")).json()["documents_left"] == 1
    assert (await upload(student)).status_code == 202
    assert (await student.post(f"{FILES}/{failed}/retry", json={})).status_code == 403
    await finish(ids[0], factory, settings)
    assert (await student.post(f"{FILES}/{ids[0]}/retry", json={})).status_code == 202
    await finish(ids[0], factory, settings)
    async with factory() as session:
        assert await session.scalar(select(func.count(SandboxEntry.id))) == 0
    monkeypatch.setattr("app.services.materials._month", lambda: date(2038, 1, 1))
    assert (await student.get(M + "/access")).json()["documents_left"] == 3
    assert (await upload(student)).status_code == 202
    assert (await student.get(M + "/access")).json()["documents_left"] == 2


async def test_unauthenticated_and_subject_rejections(
    client: AsyncClient, auth_headers: dict[str, str], settings: Settings
) -> None:
    assert (await upload(client)).status_code == 401
    assert (await client.get(M + "/access")).status_code == 401
    client.headers.update(auth_headers)
    result = await client.post(
        M + "/upload",
        files={"file": ("a.txt", b"data")},
        data={"subject_id": "d2b13363-7d59-42d2-8b12-da92eb64b14d"},
    )
    assert result.status_code == 404
    settings.upload_quota_bytes = len(INPUT.encode())
    assert (await upload(client)).status_code == 202
    assert (await upload(client)).status_code == 409
    assert (
        await client.post(FILES + "/upload", files={"file": ("a.wav", b"data")})
    ).status_code == 409


@pytest.mark.postgres
async def test_concurrent_free_limit_and_optimistic_edit_lock(
    client: AsyncClient, settings: Settings, postgres_factory: Factory
) -> None:
    async def override() -> AsyncIterator[AsyncSession]:
        async with postgres_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override
    settings.billing_mode = "demo"
    tokens = await register_and_login(client)
    client.headers["Authorization"] = "Bearer " + tokens["access_token"]
    results = await asyncio.gather(*(upload(client) for _ in range(4)))
    assert sorted(r.status_code for r in results) == [202, 202, 202, 403]
    file = next(r.json()["id"] for r in results if r.status_code == 202)
    await finish(file, postgres_factory, settings)
    version = (await client.get(f"{FILES}/{file}")).json()["notes"]["version"]
    saves = await asyncio.gather(
        *(
            client.put(f"{M}/{file}/notes", json={"version": version, "text": text})
            for text in ("Черновик 1", "Черновик 2")
        )
    )
    assert sorted(r.status_code for r in saves) == [200, 409]
    hits = (await client.get(FILES, params={"q": "ЧЕРНОВИК"})).json()
    assert hits[0]["summary_match"].startswith("Черновик")
