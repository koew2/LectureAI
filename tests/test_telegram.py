"""Telegram transport tests. Nothing here contacts a bot or a model provider."""

import asyncio
import re
import shutil
import subprocess
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from httpx import AsyncClient, MockTransport, Response
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from telegram import Bot, Update
from telegram.error import BadRequest, NetworkError

from app.checkout_models import Quote
from app.core.config import Settings
from app.db import get_session
from app.main import app
from app.models import AudioFile, User
from app.services.processing import process_lecture
from app.services.rate_limit import RateLimiter
from app.services.telegram import TelegramService
from app.services.transcription import FasterWhisperTranscriber, InvalidAudio, Transcript
from app.telegram_bot import ConfigurationError, check_bot, poll, run
from app.telegram_models import TelegramLink, TelegramUpload
from tests.conftest import register_and_login
from tests.test_postgres import postgres_factory as postgres_factory
from tests.test_processing import study_notes

API = "/api/v1/telegram"
CHAT = 9_876_543_210
FILE = "https://api.telegram.org/file/bottest/voice/file_42.oga"
VOICE = {"file_id": "file1", "file_unique_id": "unique1", "duration": 12}
Factory = async_sessionmaker[AsyncSession]


def event(
    index: int = 1, chat: int = CHAT, callback: str = "", group: bool = False, **kwargs: Any
) -> Update:
    user = {"id": chat, "first_name": "Аня", "is_bot": False, "username": "student"}
    body = {
        "message_id": index,
        "date": int(time.time()),
        "chat": {"id": chat, "type": "group" if group else "private"},
        "from": user,
        **kwargs,
    }
    if callback:
        query = {
            "id": "123",
            "chat_instance": "private",
            "data": callback,
            "from": user,
            "message": body,
        }
        return Update.de_json({"update_id": index, "callback_query": query}, None)
    return Update.de_json({"update_id": index, "message": body}, None)


@pytest.fixture
def bot() -> AsyncMock:
    mock = AsyncMock(spec=Bot)
    mock.username = "lecture_test_bot"
    mock.get_file.return_value = SimpleNamespace(file_path=FILE, file_size=None)
    return mock


@pytest.fixture
async def service(
    settings: Settings,
    factory: Factory,
    bot: AsyncMock,
) -> AsyncIterator[TelegramService]:
    settings.telegram_bot_username = "lecture_test_bot"
    settings.telegram_public_url = "https://lectures.example"
    settings.telegram_test_chat_id = None
    async with AsyncClient(
        transport=MockTransport(lambda _: Response(200, content=b"audio"))
    ) as http:
        yield TelegramService(settings, factory, AsyncMock(spec=RateLimiter), bot, http)


def reply(bot: AsyncMock) -> str:
    return bot.send_message.call_args.kwargs["text"]


def button(bot: AsyncMock) -> str:
    return bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data


async def link(
    client: AsyncClient,
    headers: dict[str, str],
    service: TelegramService,
    chat: int = CHAT,
) -> str:
    response = await client.post(f"{API}/link", headers=headers)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    token = response.json()["url"].split("?start=")[1]
    assert len(token) == 43
    await service.handle(event(chat=chat, text=f"/start {token}"))
    pending = (await client.get(API, headers=headers)).json()
    assert pending["awaiting_code"] and pending["username"] is None
    code = re.search(r"[0-9]{6}", reply(service.bot))[0]
    result = await client.post(f"{API}/confirm", headers=headers, json={"code": code})
    assert result.status_code == 200 and result.json()["linked"]
    assert result.json()["username"] == "student"
    assert "url" not in result.json() and token not in result.text
    return code


async def _work(factory: Factory, settings: Settings, *, fail: bool = False) -> AudioFile:
    async with factory() as session:
        lecture = (await session.scalars(select(AudioFile))).one()
    transcriber = Mock()
    transcriber.transcribe.return_value = Transcript("lecture topic", 12, [])
    if fail:
        transcriber.transcribe.side_effect = InvalidAudio("invalid recording")
    ai = Mock(generate_notes=AsyncMock(return_value=study_notes()))
    if fail:
        with pytest.raises(InvalidAudio):
            await process_lecture(lecture.id, factory, transcriber, ai, settings)
    else:
        await process_lecture(lecture.id, factory, transcriber, ai, settings)
    await process_lecture(lecture.id, factory, transcriber, ai, settings)
    return lecture


async def test_bot_is_opt_in_and_does_not_change_webhooks(
    client: AsyncClient, auth_headers: dict[str, str], settings: Settings, bot: AsyncMock
) -> None:
    settings.telegram_bot_username = ""
    assert (await client.get(API)).status_code == 401
    assert not (await client.get(API, headers=auth_headers)).json()["enabled"]
    assert (await client.post(f"{API}/link", headers=auth_headers)).status_code == 503
    with pytest.raises(ConfigurationError, match="BOT_TOKEN"):
        await run(settings)
    with pytest.raises(ConfigurationError, match="does not match"):
        await check_bot(bot, settings)
    settings.telegram_bot_username = bot.username
    bot.get_webhook_info.return_value = SimpleNamespace(url="https://existing.example")
    with pytest.raises(ConfigurationError, match="active webhook"):
        await check_bot(bot, settings)
    bot.delete_webhook.assert_not_called()
    bot.set_webhook.assert_not_called()
    bot.get_updates.assert_not_called()


async def test_code_is_single_use_expires_and_cannot_rebind(
    client: AsyncClient,
    auth_headers: dict[str, str],
    service: TelegramService,
    factory: Factory,
    bot: AsyncMock,
) -> None:
    token = (await client.post(f"{API}/link", headers=auth_headers)).json()["url"].split("=")[1]
    await service.handle(event(text=f"/start {token}", group=True))
    bot.send_message.assert_not_called()
    await service.handle(event(text=f"/start {token}"))
    code = re.search(r"[0-9]{6}", reply(bot))[0]
    await service.handle(event(2, CHAT + 1, text=f"/start {token}"))
    assert code not in reply(bot)
    await service.handle(event(3, voice=VOICE))
    bot.get_file.assert_not_called()
    async with factory() as session:
        stored = (await session.scalars(select(TelegramLink))).one()
        assert stored.start_digest is None and stored.code_digest != code and not stored.chat_id
    wrong = f"{(int(code) + 1) % 1_000_000:06}"
    for attempt in range(5):
        response = await client.post(f"{API}/confirm", headers=auth_headers, json={"code": wrong})
        assert response.status_code == (410 if attempt == 4 else 400)
    assert (
        await client.post(f"{API}/confirm", headers=auth_headers, json={"code": code})
    ).status_code == 410
    await client.post(f"{API}/link", headers=auth_headers)
    async with factory() as session:
        stored = (await session.scalars(select(TelegramLink))).one()
        stored.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    assert (await client.get(API, headers=auth_headers)).json()["expires_at"] is None
    code = await link(client, auth_headers, service)
    other = await register_and_login(client, "other@example.com")
    headers = {"Authorization": f"Bearer {other['access_token']}"}
    token = (await client.post(f"{API}/link", headers=headers)).json()["url"].split("=")[1]
    await service.handle(event(text=f"/start {token}"))
    assert code not in reply(bot) and not (await client.get(API, headers=headers)).json()["linked"]
    assert (await client.post(f"{API}/link", headers=auth_headers)).status_code == 409
    assert (
        await client.post(f"{API}/confirm", headers=auth_headers, json={"code": code})
    ).status_code == 410
    await service.handle(event(text="/unlink"))
    assert not (await client.get(API, headers=auth_headers)).json()["linked"]


@pytest.mark.parametrize(
    "url",
    [
        "http://lecture.example",
        "https://user@lecture.example",
        "https://lecture.example/materials",
        "https://lecture.example?redirect=elsewhere",
        "https://lecture.example/#fragment",
        "http://localhost:0",
    ],
)
def test_bot_links_use_only_a_configured_site_origin(settings: Settings, url: str) -> None:
    config = settings.model_dump()
    with pytest.raises(ValidationError):
        Settings.model_validate({**config, "telegram_public_url": url})
    valid = Settings.model_validate({**config, "telegram_public_url": "https://lecture.example/"})
    assert valid.telegram_public_url == "https://lecture.example"


async def test_same_file_from_website_and_telegram_preserves_subject_and_language(
    client: AsyncClient,
    auth_headers: dict[str, str],
    service: TelegramService,
    factory: Factory,
    bot: AsyncMock,
    settings: Settings,
    queue: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.billing_mode = "demo"
    monkeypatch.setattr(FasterWhisperTranscriber, "measure_seconds", lambda *_: 44)
    await link(client, auth_headers, service)
    subject = await client.post(
        "/api/v1/subjects", headers=auth_headers, json={"name": "Математика"}
    )
    assert subject.status_code == 201
    fields = {"subject_id": subject.json()["id"], "language": "ru"}

    async def upload() -> dict[str, Any]:
        response = await client.post(
            "/api/v1/lectures/upload",
            headers=auth_headers,
            data=fields,
            files={"file": ("sample.mp3", b"audio")},
        )
        assert response.status_code == 202
        return response.json()

    quote = await upload()
    await service.handle(event(2, audio={**VOICE, "file_name": "copy.mp3"}))
    await service.handle(event(3, callback=button(bot)))
    assert (await upload())["id"] == quote["id"]
    async with factory() as session:
        lecture = (await session.scalars(select(AudioFile))).one()
        assert str(lecture.subject_id) == fields["subject_id"]
        assert lecture.language == fields["language"]
        queue.assert_called_once_with(lecture.id)
    account = (await client.get("/api/v1/billing/account", headers=auth_headers)).json()
    assert account["minutes_reserved"] == 1


async def test_metered_file_needs_confirmation_and_charges_once(
    client: AsyncClient,
    auth_headers: dict[str, str],
    service: TelegramService,
    factory: Factory,
    bot: AsyncMock,
    settings: Settings,
    queue: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.billing_mode = "demo"
    monkeypatch.setattr(FasterWhisperTranscriber, "measure_seconds", lambda *_: 60.1)
    await link(client, auth_headers, service)
    settings.rate_limit_enabled = True
    message = event(2, audio={**VOICE, "file_name": "../Механика.mp3", "mime_type": "audio/mpeg"})
    await service.handle(message)
    key = button(bot)
    assert "2 мин." in reply(bot) and "Механика.mp3" in reply(bot)
    await service.handle(message)
    bot.get_file.assert_awaited_once()
    queue.assert_not_called()
    async with factory() as session:
        assert not await session.scalar(select(AudioFile))
        quote = (await session.scalars(select(Quote))).one()
    service.limiter.check.assert_awaited_once_with("upload", str(quote.user_id), 10, 3600)
    await service.handle(event(3, chat=CHAT + 1, callback=key))
    assert "недоступна" in reply(bot)
    queue.assert_not_called()
    settings.billing_free_minutes = 1
    await service.handle(event(4, callback=key))
    assert "Не хватает минут" in reply(bot)
    queue.assert_not_called()
    settings.billing_free_minutes = 2
    await service.handle(event(5, callback=key))
    await service.handle(event(5, callback=key))
    assert "очереди" in reply(bot)
    queue.assert_called_once_with(quote.id)
    settings.rate_limit_enabled = False
    # This URL, the bot button and duplicate file deliveries share one quote.
    result = await client.post(f"/api/v1/billing/quotes/{quote.id}/start", headers=auth_headers)
    assert result.status_code == 202
    await service.handle(event(6, document={**VOICE, "file_name": "copy.mp3"}))
    queue.assert_called_once_with(quote.id)
    account = (await client.get("/api/v1/billing/account", headers=auth_headers)).json()
    assert account["minutes_reserved"] == 2 and account["minutes_available"] == 0
    await service.notify()
    await _work(factory, settings)
    account = (await client.get("/api/v1/billing/account", headers=auth_headers)).json()
    assert [entry["kind"] for entry in account["history"]] == ["charge", "reserve"]
    assert account["minutes_reserved"] == 0 and account["minutes_used"] == 2
    sent = bot.send_message.await_count
    settings.telegram_test_chat_id = CHAT + 1
    await service.notify()
    assert bot.send_message.await_count == sent
    settings.telegram_test_chat_id = CHAT
    await service.notify()
    await service.notify()
    assert bot.send_message.await_count == sent + 1
    assert f"/#study/lecture/{quote.id}/summary" in reply(bot) and "A useful fact" in reply(bot)
    assert bot.send_message.call_args.kwargs["protect_content"]
    assert bot.send_message.call_args.kwargs["link_preview_options"].is_disabled
    await service.handle(event(7, text="/status"))
    assert "Готово!" in reply(bot)
    assert (await client.get(f"/api/v1/lectures/{quote.id}")).status_code == 401
    other = await register_and_login(client, "other@example.com")
    headers = {"Authorization": f"Bearer {other['access_token']}"}
    assert (await client.get(f"/api/v1/lectures/{quote.id}", headers=headers)).status_code == 404


async def test_failure_refund_and_disconnection_during_processing(
    client: AsyncClient,
    auth_headers: dict[str, str],
    service: TelegramService,
    factory: Factory,
    bot: AsyncMock,
    settings: Settings,
    queue: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.billing_mode = "demo"
    monkeypatch.setattr(FasterWhisperTranscriber, "measure_seconds", lambda *_: 60)
    await link(client, auth_headers, service)
    await service.handle(event(2, voice=VOICE))
    key = button(bot)
    await service.handle(event(3, callback=key))
    queue.assert_called_once()
    await client.delete(API, headers=auth_headers)
    await _work(factory, settings, fail=True)
    await link(client, auth_headers, service, CHAT + 1)
    sent = bot.send_message.await_count
    await service.notify()
    assert bot.send_message.await_count == sent
    await service.handle(event(4, CHAT + 1, callback=key))
    assert "недоступна" in reply(bot)
    await service.handle(event(5, CHAT + 1, text="/status"))
    assert "Пока нет" in reply(bot)
    account = (await client.get("/api/v1/billing/account", headers=auth_headers)).json()
    assert [entry["kind"] for entry in account["history"]] == ["release", "reserve"]
    queue.assert_called_once()


async def test_bad_media_limits_and_restriction_to_one_chat(
    client: AsyncClient,
    auth_headers: dict[str, str],
    service: TelegramService,
    factory: Factory,
    bot: AsyncMock,
    settings: Settings,
    queue: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await link(client, auth_headers, service)
    settings.telegram_test_chat_id = CHAT
    sent = bot.send_message.await_count
    await service.handle(event(2, CHAT + 1, voice=VOICE))
    await service.handle(event(3, CHAT + 1, callback="minutes:123"))
    await service.handle(event(4, group=True, voice=VOICE))
    await service.handle(event(5, date=1, voice=VOICE))
    assert bot.send_message.await_count == sent
    bot.answer_callback_query.assert_not_called()
    await service.handle(event(6, document={**VOICE, "file_name": "bad.exe"}))
    assert "MP3" in reply(bot)
    await service.handle(event(7, voice={**VOICE, "file_size": 2049}))
    assert "Лимит" in reply(bot)
    bot.get_file.assert_not_called()
    bot.get_file.return_value.file_size = 2049
    await service.handle(event(8, voice=VOICE))
    assert "Лимит" in reply(bot)
    bot.get_file.return_value.file_size = None
    service.limit = 4
    await service.handle(event(9, voice=VOICE))
    assert "Лимит" in reply(bot)
    service.limit = 2048
    bot.get_file.return_value.file_path = "file:///private.txt"
    await service.handle(event(10, voice=VOICE))
    assert "временно недоступен" in reply(bot)
    bot.get_file.return_value.file_path = FILE
    bot.get_file.side_effect = [BadRequest("file is too big"), NetworkError("hidden detail")]
    await service.handle(event(11, voice=VOICE))
    assert "Лимит" in reply(bot)
    await service.handle(event(12, voice=VOICE))
    assert "hidden detail" not in reply(bot)
    bot.get_file.side_effect = None
    monkeypatch.setattr(
        FasterWhisperTranscriber, "measure_seconds", Mock(side_effect=InvalidAudio("bad"))
    )
    await service.handle(event(13, voice=VOICE))
    assert "Не удалось прочитать" in reply(bot)
    settings.rate_limit_enabled = True
    service.limiter.check.side_effect = HTTPException(429)
    await service.handle(event(14, voice=VOICE))
    assert "Слишком много" in reply(bot)
    settings.rate_limit_enabled = False
    monkeypatch.setattr(FasterWhisperTranscriber, "measure_seconds", lambda *_: 60)
    settings.upload_quota_bytes = 4
    await service.handle(event(15, voice=VOICE))
    assert "свободное место" in reply(bot)
    async with factory() as session:
        assert not await session.scalar(select(TelegramUpload))
        assert not await session.scalar(select(AudioFile))
        assert not await session.scalar(select(Quote))
    assert not list(settings.upload_dir.iterdir())
    queue.assert_not_called()


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg")
async def test_real_ogg_opus_probed_and_playable_by_owner_only(
    client: AsyncClient,
    auth_headers: dict[str, str],
    service: TelegramService,
    factory: Factory,
    bot: AsyncMock,
    settings: Settings,
    queue: Mock,
) -> None:
    source = await asyncio.to_thread(
        subprocess.check_output,
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=300:duration=1",
            "-c:a",
            "libopus",
            "-b:a",
            "6k",
            "-f",
            "ogg",
            "pipe:1",
        ],
        timeout=15,
    )
    settings.max_upload_bytes = service.limit = 50_000
    await link(client, auth_headers, service)
    async with AsyncClient(
        transport=MockTransport(lambda _: Response(200, content=source))
    ) as http:
        service.http = http
        message = event(2, voice={**VOICE, "mime_type": "audio/ogg", "file_size": len(source)})
        await service.handle(message)
        await service.handle(message)
    assert "очереди" in reply(bot)
    queue.assert_called_once()
    async with factory() as session:
        lecture = (await session.scalars(select(AudioFile))).one()
        assert lecture.filename.endswith(".ogg") and 0.9 < lecture.duration < 1.1
        assert not await session.scalar(select(Quote))
    path = f"/api/v1/lectures/{lecture.id}/audio"
    result = await client.get(path, headers=auth_headers)
    assert result.content == source and result.headers["content-type"] == "audio/ogg"
    assert (await client.get(path)).status_code == 401
    await _work(factory, settings)
    bot.send_message.side_effect = NetworkError("offline")
    await service.notify()
    bot.send_message.side_effect = None
    async with factory() as session:
        receipt = (await session.scalars(select(TelegramUpload))).one()
        assert receipt.retry_at and receipt.notified_at is None
        receipt.retry_at = datetime.now(UTC) - timedelta(minutes=5)
        await session.commit()
    await service.notify()
    assert "Готово!" in reply(bot)


async def test_poll_acknowledges_after_handling(service: TelegramService, bot: AsyncMock) -> None:
    bot.get_updates.side_effect = [[event(25, text="/start")], asyncio.CancelledError]
    with pytest.raises(asyncio.CancelledError):
        await poll(service)
    bot.send_message.assert_awaited_once()
    assert bot.get_updates.await_args.kwargs["offset"] == 26


@pytest.mark.postgres
async def test_racing_deliveries_and_confirmations_share_one_reservation(
    client: AsyncClient,
    service: TelegramService,
    postgres_factory: Factory,
    bot: AsyncMock,
    settings: Settings,
    queue: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def override_session() -> AsyncIterator[AsyncSession]:
        async with postgres_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    service.factory = postgres_factory
    settings.billing_mode = "demo"
    monkeypatch.setattr(FasterWhisperTranscriber, "measure_seconds", lambda *_: 60)
    tokens = await register_and_login(client)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    await link(client, headers, service)
    await asyncio.gather(*(service.handle(event(2, voice=VOICE)) for _ in range(3)))
    key = button(bot)
    async with postgres_factory() as session:
        receipt = (await session.scalars(select(TelegramUpload))).one()
        assert await session.scalar(select(func.count()).select_from(Quote)) == 1
    await asyncio.gather(
        service.handle(event(3, callback=key)),
        service.handle(event(3, callback=key)),
        client.post(f"/api/v1/billing/quotes/{receipt.file_id}/start", headers=headers),
    )
    queue.assert_called_once_with(receipt.file_id)
    account = (await client.get("/api/v1/billing/account", headers=headers)).json()
    assert account["minutes_reserved"] == 1 and len(account["history"]) == 1
    await _work(postgres_factory, settings)
    sent = bot.send_message.await_count
    await service.notify()
    await service.notify()
    assert bot.send_message.await_count == sent + 1
    async with postgres_factory() as session:
        user = (await session.scalars(select(User))).one()
        user.is_active = False
        await session.commit()
    await service.handle(event(4, text="/status"))
    assert "A useful fact" not in reply(bot)
