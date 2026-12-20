"""Exercise the API across draft, processing, payment and regeneration boundaries."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from io import BytesIO
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from httpx import AsyncClient, Response
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import material_moments
from app.checkout_models import Quote
from app.core.config import Settings
from app.db import get_session
from app.main import app
from app.material_models import MaterialPhoto
from app.services.checkout import reconcile_payments
from app.services.material_extract import MaterialError
from app.services.processing import process_lecture
from app.services.transcription import FasterWhisperTranscriber, Transcript
from tests.conftest import register_and_login
from tests.test_checkout import _buy, _confirm
from tests.test_postgres import postgres_factory as postgres_factory
from tests.test_processing import study_notes

Factory = async_sessionmaker[AsyncSession]
FILES = "/api/v1/lectures"
MATERIALS = "/api/v1/materials"
BILLING = "/api/v1/billing"
LABEL = {"seconds": 1.25, "label": "Наклон оси"}


@pytest.fixture
def snapshot(monkeypatch: pytest.MonkeyPatch) -> bytes:
    # Keep real metadata removal and JPEG encoding. No external model or OCR engine needed.
    monkeypatch.setattr(material_moments, "extract_photo_text", lambda _: "Земля")
    image = BytesIO()
    metadata = Image.Exif()
    metadata[315] = "private-author"
    Image.new("RGB", (100, 60), "navy").save(image, "PNG", exif=metadata)
    return image.getvalue()


@pytest.fixture
def owner(client: AsyncClient, auth_headers: dict[str, str]) -> AsyncClient:
    client.headers.update(auth_headers)
    return client


async def _upload(client: AsyncClient, data: bytes = b"sample") -> str:
    response = await client.post(f"{FILES}/upload", files={"file": ("orbit.wav", data)})
    assert response.status_code == 202, response.text
    return str(response.json()["id"])


async def _process(file_id: str, factory: Factory, settings: Settings, start: float = 1) -> None:
    speech = Mock()
    speech.transcribe.return_value = Transcript(
        "Земля вращается.", 12.5, [{"start": start, "end": 11.0, "text": "Земля вращается."}]
    )
    ai = Mock()
    ai.generate_notes = AsyncMock(return_value=study_notes())
    await process_lecture(UUID(file_id), factory, speech, ai, settings)


async def _attach(
    client: AsyncClient, file_id: str, data: bytes, seconds: float = 4.375
) -> Response:
    return await client.post(
        f"{MATERIALS}/{file_id}/photo",
        params={"seconds": seconds},
        files={"file": ("Доска.PNG", data)},
    )


async def test_pending_snapshots_reopen_in_order_and_keep_diagrams_without_ocr(
    owner: AsyncClient,
    snapshot: bytes,
    factory: Factory,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file_id = await _upload(owner)
    base = f"{MATERIALS}/{file_id}"
    assert (await owner.get(f"{base}/moments")).status_code == 409
    assert (await owner.post(f"{base}/bookmarks", json=LABEL)).status_code == 409
    photo = await _attach(owner, file_id, snapshot)
    assert photo.status_code == 201 and photo.json()["text"] == "Земля"
    assert (await _attach(owner, file_id, snapshot)).json() == photo.json()
    monkeypatch.setattr(
        material_moments, "extract_photo_text", Mock(side_effect=MaterialError("Нет текста"))
    )
    diagram = await _attach(owner, file_id, snapshot, 0)
    assert diagram.status_code == 201 and diagram.json()["text"] == ""
    # The unmetered worker measures duration only after the recorder sent its photos.
    late = await _attach(owner, file_id, snapshot, 12.55)
    assert late.status_code == 201
    await _process(file_id, factory, settings)
    photos = (await owner.get(f"{base}/moments")).json()["photos"]
    assert photos[:2] == [diagram.json(), photo.json()]
    assert len(photos) == 3 and photos[2]["id"] == late.json()["id"]
    assert 4.375 < photos[2]["seconds"] <= 12.5
    assert (await _attach(owner, file_id, snapshot, 14)).status_code == 422
    image = await owner.get(f"{base}/photos/{photo.json()['id']}")
    assert image.status_code == 200 and image.headers["content-type"] == "image/jpeg"
    assert image.headers["cache-control"] == "private, no-store"
    assert image.headers["x-content-type-options"] == "nosniff"
    assert image.headers["cross-origin-resource-policy"] == "same-origin"
    assert b"private-author" not in image.content
    with Image.open(BytesIO(image.content)) as decoded:
        assert decoded.format == "JPEG" and decoded.size == (100, 60)


async def test_bookmarks_and_photos_are_bound_to_one_owner_and_recording(
    client: AsyncClient,
    auth_headers: dict[str, str],
    snapshot: bytes,
    factory: Factory,
    settings: Settings,
) -> None:
    assert (await client.get(f"{MATERIALS}/{uuid4()}/moments")).status_code == 401
    client.headers.update(auth_headers)
    file_id = await _upload(client)
    await _process(file_id, factory, settings)
    second = await _upload(client, b"other")
    await _process(second, factory, settings)
    base = f"{MATERIALS}/{file_id}"
    photo = (await _attach(client, file_id, snapshot)).json()
    latest = await client.post(f"{base}/bookmarks", json={"label": "Год", "seconds": 11})
    first = await client.post(f"{base}/bookmarks", json=LABEL)
    assert latest.status_code == first.status_code == 201
    mark_path = f"/bookmarks/{first.json()['id']}"
    photo_path = f"/photos/{photo['id']}"
    other_file = f"{MATERIALS}/{second}"
    assert (await client.get(other_file + photo_path)).status_code == 404
    assert (await client.delete(other_file + mark_path)).status_code == 404
    other = await register_and_login(client, "other@example.com")
    client.headers["authorization"] = f"Bearer {other['access_token']}"
    assert (await client.get(f"{base}/moments")).status_code == 404
    assert (await client.get(base + photo_path)).status_code == 404
    assert (await client.delete(base + mark_path)).status_code == 404
    assert (await client.post(f"{base}/bookmarks", json=LABEL)).status_code == 404
    assert (await _attach(client, file_id, snapshot)).status_code == 404
    client.headers.update(auth_headers)
    assert (await client.get(f"{base}/moments")).json() == {
        "bookmarks": [first.json(), latest.json()],
        "photos": [photo],
    }
    assert (await client.delete(base + mark_path)).status_code == 204
    assert (await client.delete(base + mark_path)).status_code == 404
    assert (await client.get(f"{base}/moments")).json()["bookmarks"] == [latest.json()]


async def test_times_types_body_size_and_count_limits(
    owner: AsyncClient,
    snapshot: bytes,
    factory: Factory,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file_id = await _upload(owner)
    await _process(file_id, factory, settings)
    base = f"{MATERIALS}/{file_id}"
    for seconds in ("nan", "inf", "-1", "12.501"):
        assert (await owner.post(f"{base}/photo?seconds={seconds}")).status_code == 422
        response = await owner.post(f"{base}/bookmarks", json={**LABEL, "seconds": seconds})
        assert response.status_code == 422
    for label in ("я" * 121, "ноль\x00"):
        response = await owner.post(f"{base}/bookmarks", json={**LABEL, "label": label})
        assert response.status_code == 422
    response = await owner.post(f"{base}/photo?seconds=0", files={"file": ("x.svg", snapshot)})
    assert response.status_code == 415
    assert (await _attach(owner, file_id, b"broken")).status_code == 422
    large = b"!" * (settings.max_upload_bytes + 1)
    assert (await _attach(owner, file_id, large)).status_code == 413
    monkeypatch.setattr(material_moments, "MAX_PHOTOS", 1)
    monkeypatch.setattr(material_moments, "MAX_BOOKMARKS", 1)
    photo = await _attach(owner, file_id, snapshot)
    assert photo.status_code == 201
    assert (await _attach(owner, file_id, snapshot)).json() == photo.json()
    assert (await _attach(owner, file_id, snapshot, 8)).status_code == 409
    assert (await owner.post(f"{base}/bookmarks", json=LABEL)).status_code == 201
    assert (await owner.post(f"{base}/bookmarks", json=LABEL)).status_code == 409
    document = await owner.post(f"{MATERIALS}/upload", files={"file": ("law.txt", b"Notes")})
    doc_id = document.json()["id"]
    assert (await _attach(owner, doc_id, snapshot)).status_code == 404
    assert (await owner.get(f"{MATERIALS}/{doc_id}/moments")).status_code == 404
    assert (await owner.post(f"{MATERIALS}/{doc_id}/bookmarks", json=LABEL)).status_code == 404


async def test_photo_storage_rate_limit_and_free_plan(
    owner: AsyncClient,
    snapshot: bytes,
    factory: Factory,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file_id = await _upload(owner)
    await _process(file_id, factory, settings)
    base = f"{MATERIALS}/{file_id}"
    photo = (await _attach(owner, file_id, snapshot)).json()
    image_url = f"{base}/photos/{photo['id']}"
    image = await owner.get(image_url)
    settings.upload_quota_bytes = len(b"sample") + len(image.content)
    assert (await _attach(owner, file_id, snapshot)).json() == photo
    assert (await _attach(owner, file_id, snapshot, 8)).status_code == 409
    upload = await owner.post(f"{FILES}/upload", files={"file": ("new.wav", b"x")})
    assert upload.status_code == 409
    limiter = AsyncMock()
    limiter.check.side_effect = HTTPException(429, "Too many requests")
    monkeypatch.setattr(app.state, "rate_limiter", limiter, raising=False)
    settings.rate_limit_enabled = True
    assert (await _attach(owner, file_id, snapshot)).status_code == 429
    assert limiter.check.call_args.args[0] == "material-photo"
    settings.rate_limit_enabled = False
    settings.billing_mode = "demo"
    assert (await _attach(owner, file_id, snapshot)).status_code == 403
    assert (await owner.get(image_url)).status_code == 403
    assert (await owner.post(f"{base}/bookmarks", json=LABEL)).status_code == 201
    moments = (await owner.get(f"{base}/moments")).json()
    assert not moments["photos"] and moments["bookmarks"][0]["label"] == LABEL["label"]


async def _student(
    client: AsyncClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.billing_mode = "demo"
    monkeypatch.setattr(FasterWhisperTranscriber, "measure_seconds", lambda *_: 12.5)
    order = await _buy(client)
    assert await _confirm(client, order.json()["id"]) == "succeeded"


@pytest.mark.parametrize("single", [False, True])
async def test_quote_photos_keep_their_ids_through_confirmation_and_regeneration(
    owner: AsyncClient,
    snapshot: bytes,
    factory: Factory,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    single: bool,
) -> None:
    await _student(owner, settings, monkeypatch)
    file_id = await _upload(owner)
    base = f"{MATERIALS}/{file_id}"
    assert (await _attach(owner, file_id, snapshot, 13)).status_code == 422
    photo = (await _attach(owner, file_id, snapshot)).json()
    image_url = f"{base}/photos/{photo['id']}"
    assert await _upload(owner) == file_id
    assert (await _attach(owner, file_id, snapshot)).json() == photo
    assert (await owner.get(image_url)).status_code == 404
    async with factory() as session:
        row = await session.get(MaterialPhoto, UUID(photo["id"]))
        assert row and row.quote_id == UUID(file_id) and row.file_id is None
    if single:
        order = await _buy(owner, file_id)
        assert await _confirm(owner, order.json()["id"]) == "authorized"
    else:
        assert (await owner.post(f"{BILLING}/quotes/{file_id}/start")).status_code == 202
    async with factory() as session:
        row = await session.get(MaterialPhoto, UUID(photo["id"]))
        assert row and row.file_id == UUID(file_id) and row.quote_id is None
    assert (await _attach(owner, file_id, snapshot)).json() == photo
    await _process(file_id, factory, settings)
    if single:
        assert (await owner.get(image_url)).status_code == 409
        await reconcile_payments(factory, settings)
    mark = await owner.post(f"{base}/bookmarks", json=LABEL)
    assert mark.status_code == 201
    notes_before = (await owner.get(f"{FILES}/{file_id}")).json()["notes"]
    image_before = await owner.get(image_url)
    assert image_before.status_code == 200
    retry = await owner.post(f"{FILES}/{file_id}/retry", json={"language": "ru"})
    assert retry.status_code == 202
    await _process(file_id, factory, settings, start=3.0)
    new = (await owner.get(f"{FILES}/{file_id}")).json()
    assert new["notes"]["version"] != notes_before["version"]
    assert new["transcription"]["timestamps_json"][0]["start"] == 3.0
    assert (await owner.get(f"{base}/moments")).json() == {
        "bookmarks": [mark.json()],
        "photos": [photo],
    }
    assert (await owner.get(image_url)).content == image_before.content


async def test_expired_or_foreign_quote_cannot_receive_photos(
    owner: AsyncClient,
    auth_headers: dict[str, str],
    snapshot: bytes,
    factory: Factory,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _student(owner, settings, monkeypatch)
    file_id = await _upload(owner)
    other = await register_and_login(owner, "other@example.com")
    owner.headers["authorization"] = f"Bearer {other['access_token']}"
    assert (await _attach(owner, file_id, snapshot)).status_code == 404
    owner.headers.update(auth_headers)
    async with factory.begin() as session:
        quote = await session.get(Quote, UUID(file_id))
        assert quote
        quote.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert (await _attach(owner, file_id, snapshot)).status_code == 409


@pytest.mark.postgres
async def test_concurrent_photo_retries_during_checkout_and_expiry(
    client: AsyncClient,
    snapshot: bytes,
    postgres_factory: Factory,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def session_override() -> AsyncIterator[AsyncSession]:
        async with postgres_factory() as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    tokens = await register_and_login(client)
    client.headers["authorization"] = f"Bearer {tokens['access_token']}"
    await _student(client, settings, monkeypatch)
    file_id = await _upload(client)
    first, duplicate, start = await asyncio.gather(
        _attach(client, file_id, snapshot),
        _attach(client, file_id, snapshot),
        client.post(f"{BILLING}/quotes/{file_id}/start"),
    )
    assert start.status_code == 202
    assert first.status_code == duplicate.status_code == 201
    assert first.json() == duplicate.json()
    abandoned = await _upload(client, b"another audio")
    assert (await _attach(client, abandoned, snapshot)).status_code == 201
    async with postgres_factory.begin() as session:
        quote = await session.get(Quote, UUID(abandoned))
        assert quote
        quote.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await reconcile_payments(postgres_factory, settings)
    async with postgres_factory() as session:
        photo = (await session.scalars(select(MaterialPhoto))).one()
        assert photo.id == UUID(first.json()["id"])
        assert photo.file_id == UUID(file_id) and photo.quote_id is None
