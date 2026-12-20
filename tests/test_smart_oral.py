"""Oral tickets, scoped answers, speech normalization and charging on publication."""

import asyncio
import json
import shutil
import subprocess
import wave
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db import get_session
from app.exam_models import Exam
from app.main import app
from app.models import AudioFile, Flashcard, LectureStatus, Subject, Summary, Transcription, User
from app.services.ai import AIService, AIUnavailable
from app.services.billing import activate_plan
from app.services.smart_oral import allowance, evidence
from app.services.smart_oral_jobs import expire_oral_jobs, process_oral, transcribe_answer
from app.services.transcription import FasterWhisperTranscriber, InvalidAudio, Transcript
from app.smart_oral_models import SmartOralExam
from tests.conftest import register_and_login
from tests.test_postgres import postgres_factory as postgres_factory

Factory = async_sessionmaker[AsyncSession]
ROOT = "/api/v1/smart/oral"
AUDIO = {"file": ("voice.webm", b"speech")}
SPOKEN = "Один год равен обороту Земли вокруг Солнца."
FOLLOWUP = {"question": "Чем отличается год от суток?"}
MARK = {
    "grade": 4,
    "covered": "Верно определён год.",
    "missed": "Нужны подробности о вращении Земли.",
    "explanation": "Дано определение, но не полностью раскрыто сравнение.",
    "sources": [1],
}


async def _seed(factory: Factory) -> dict:
    async with factory.begin() as session:
        student = await session.scalar(select(User).where(User.email == "student@example.com"))
        subject = Subject(user_id=student.id, name="Астрономия", name_key="астрономия")
        session.add(subject)
        await session.flush()
        lecture = AudioFile(
            user_id=student.id,
            subject_id=subject.id,
            status=LectureStatus.completed,
            file_path="year.wav",
            duration=90.0,
            summary=Summary(
                structured_markdown="# Время\n" + SPOKEN,
                key_points_json=[SPOKEN],
                flashcards=[Flashcard(question="Что такое год?", answer=SPOKEN)],
            ),
            transcription=Transcription(
                raw_text=SPOKEN,
                clean_text=SPOKEN,
                timestamps_json=[
                    {"start": -1, "end": 0, "text": "Поломанный фрагмент."},
                    {"start": 2, "end": 7, "text": "Вступление."},
                    {"start": 46.5, "end": 53, "text": SPOKEN},
                    {"start": 89, "end": 95, "text": "Поломанный фрагмент."},
                ],
            ),
        )
        session.add(lecture)
        return {"request_id": str(uuid4()), "subject_id": str(subject.id), "difficulty": "strict"}


@pytest.fixture
async def ticket(factory: Factory, tokens: dict) -> dict:
    return await _seed(factory)


@pytest.fixture
def publish(monkeypatch: pytest.MonkeyPatch) -> Mock:
    queue = Mock()
    monkeypatch.setattr("app.api.smart_oral.enqueue_oral", queue)
    return queue


@pytest.fixture
def speech(monkeypatch: pytest.MonkeyPatch) -> Mock:
    mock = Mock(side_effect=[SPOKEN, "Сутки соответствуют обороту вокруг оси."])
    monkeypatch.setattr("app.services.smart_oral_jobs.transcribe_answer", mock)
    return mock


@pytest.fixture
def ai(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(side_effect=[json.dumps(FOLLOWUP), json.dumps(MARK)])
    monkeypatch.setattr(AIService, "_completion", mock)
    return mock


async def _create(client: AsyncClient, headers: dict, body: dict) -> str:
    attempt = await client.post(ROOT, headers=headers, json=body)
    assert attempt.status_code == 201, attempt.text
    return ROOT + "/" + attempt.json()["id"]


async def _run(publish: Mock, factory: Factory, settings: Settings) -> None:
    exam, job, _ = publish.call_args.args
    await process_oral(exam, job, factory, settings)
    async with factory() as session:
        assert (
            await session.scalar(select(SmartOralExam.audio).where(SmartOralExam.id == exam))
            is None
        )


async def test_exam_complete_reopen_and_bill_exactly_once(
    client: AsyncClient,
    auth_headers: dict,
    factory: Factory,
    settings: Settings,
    ticket: dict,
    publish: Mock,
    speech: Mock,
    ai: AsyncMock,
) -> None:
    headers = auth_headers
    url = await _create(client, headers, ticket)
    assert await _create(client, headers, ticket) == url
    other = await _create(client, headers, {**ticket, "request_id": str(uuid4())})
    exam = (await client.get(url, headers=headers)).json()
    assert "Что такое год?" in exam["ticket"] and exam["state"] == "ticket"
    assert (await client.post(url + "/answer/2", headers=headers, files=AUDIO)).status_code == 409
    assert (await client.post(url + "/retry/1", headers=headers)).status_code == 409
    first = await client.post(url + "/answer/1", headers=headers, files=AUDIO)
    assert first.status_code == 202 and first.json()["state"] == "pending"
    assert (await client.post(url + "/answer/1", headers=headers, files=AUDIO)).status_code == 409
    assert (await client.post(other + "/answer/1", headers=headers, files=AUDIO)).status_code == 409
    await _run(publish, factory, settings)
    again = await client.get(url, headers=headers)
    assert again.headers["cache-control"] == "private, no-store"
    state = again.json()
    assert state["state"] == "followup" and state["followup"] == FOLLOWUP["question"], state
    assert state["answer"] == SPOKEN and not state["quota"]["used"]
    assert "Строгий преподаватель" in ai.await_args.args[0]
    assert json.loads(ai.await_args.args[1])["answer"] == SPOKEN
    assert (await client.post(url + "/answer/1", headers=headers, files=AUDIO)).status_code == 409
    assert (await client.post(url + "/answer/2", headers=headers, files=AUDIO)).status_code == 202
    await _run(publish, factory, settings)
    await _run(publish, factory, settings)
    assert speech.call_count == ai.await_count == 2
    exam = (await client.get(url, headers=headers)).json()
    assert exam["state"] == "completed" and exam["feedback"] == MARK, exam
    assert exam["moments"] == [{"start": 46.5, "text": SPOKEN}]
    assert exam["quota"] == {"used": 1, "limit": 1, "plan": "free"}
    body = json.loads(ai.await_args.args[1])
    assert body["second_answer"] == exam["second_answer"] and body["followup"] == exam["followup"]
    assert all("Поломанный" not in m["text"] for m in body["sources"])
    assert (await client.post(other + "/answer/1", headers=headers, files=AUDIO)).status_code == 403
    assert (await client.post(ROOT, headers=headers, json=ticket)).status_code == 403
    assert (await client.get(url, headers=headers)).json() == exam


async def test_retry_uses_saved_text_and_rejects_made_up_sources(
    client: AsyncClient,
    auth_headers: dict,
    factory: Factory,
    settings: Settings,
    ticket: dict,
    publish: Mock,
    speech: Mock,
    ai: AsyncMock,
) -> None:
    ai.side_effect = [
        AIUnavailable("sensitive"),
        json.dumps(FOLLOWUP),
        json.dumps({**MARK, "sources": [42]}),
        json.dumps({**MARK, "sources": [42]}),
        json.dumps(MARK),
    ]
    url = await _create(client, auth_headers, ticket)
    for step in (1, 2):
        response = await client.post(url + f"/answer/{step}", files=AUDIO, headers=auth_headers)
        assert response.status_code == 202
        await _run(publish, factory, settings)
        view = (await client.get(url, headers=auth_headers)).json()
        assert "ИИ" in view["error_message"] and "sensitive" not in str(view)
        assert view["quota"]["used"] == 0
        again = await client.post(url + f"/retry/{step}", headers=auth_headers)
        assert again.status_code == 202
        await _run(publish, factory, settings)
    assert speech.call_count == 2 and ai.await_count == 5
    assert (await client.get(url, headers=auth_headers)).json()["feedback"] == MARK


async def test_invalid_followup_is_retried_and_missing_evidence_never_spends_attempt(
    client: AsyncClient,
    auth_headers: dict,
    factory: Factory,
    settings: Settings,
    ticket: dict,
    publish: Mock,
    speech: Mock,
    ai: AsyncMock,
) -> None:
    ai.side_effect = [
        json.dumps({"question": "Повторите фрагмент 9 в 03:15?"}),
        json.dumps(FOLLOWUP),
        json.dumps({**MARK, "grade": 0, "sources": []}),
        json.dumps({**MARK, "covered": "По источнику 8 всё верно."}),
        json.dumps({**MARK, "covered": "Верно определён год (соответствует источнику 2)."}),
    ]
    path = await _create(client, auth_headers, ticket)
    for step in (1, 2):
        response = await client.post(f"{path}/answer/{step}", files=AUDIO, headers=auth_headers)
        assert response.status_code == 202
        await _run(publish, factory, settings)
        current = (await client.get(path, headers=auth_headers)).json()
        assert current["followup"] == FOLLOWUP["question"]
        assert current["quota"]["used"] == 0 and current["feedback"] is None
    assert "недостаточно данных" in current["error_message"]
    assert (await client.post(path + "/retry/2", headers=auth_headers)).status_code == 202
    await _run(publish, factory, settings)
    done = (await client.get(path, headers=auth_headers)).json()
    assert done["feedback"] == MARK and done["quota"]["used"] == 1
    assert ai.await_count == 5 and speech.call_count == 2


async def test_bad_audio_queue_loss_and_expiry_are_recoverable(
    client: AsyncClient,
    auth_headers: dict,
    factory: Factory,
    settings: Settings,
    ticket: dict,
    publish: Mock,
    speech: Mock,
    ai: AsyncMock,
) -> None:
    speech.side_effect = [InvalidAudio("no words"), SPOKEN]
    url = await _create(client, auth_headers, ticket)
    submit = url + "/answer/1"
    for filename, content, status in (
        ("a.flac", b"n", 415),
        ("a.wav", b"", 422),
        ("a.mp3", b"0" * 2049, 413),
    ):
        result = await client.post(
            submit, files={"file": (filename, content)}, headers=auth_headers
        )
        assert result.status_code == status
    publish.assert_not_called()
    publish.side_effect = TimeoutError
    assert (await client.post(submit, files=AUDIO, headers=auth_headers)).status_code == 503
    publish.side_effect = None
    assert (await client.post(submit, files=AUDIO, headers=auth_headers)).status_code == 202
    async with factory.begin() as session:
        await session.execute(
            update(SmartOralExam).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    await expire_oral_jobs(factory)
    await _run(publish, factory, settings)
    speech.assert_not_called()
    for _ in range(2):
        assert (await client.post(submit, files=AUDIO, headers=auth_headers)).status_code == 202
        await _run(publish, factory, settings)
        view = (await client.get(url, headers=auth_headers)).json()
        if view["error_message"]:
            assert "речь" in view["error_message"]
            ai.assert_not_awaited()
    assert view["state"] == "followup" and view["quota"]["used"] == 0


async def test_ticket_owner_only_and_changes_invalidate_unfinished_exam(
    client: AsyncClient, auth_headers: dict, ticket: dict, factory: Factory, publish: Mock
) -> None:
    assert (await client.get(ROOT)).status_code == 401
    other = await register_and_login(client, "other@example.com")
    stranger = {"Authorization": "Bearer " + other["access_token"]}
    url = await _create(client, auth_headers, ticket)
    assert (await client.post(ROOT, json=ticket, headers=stranger)).status_code == 404
    assert (await client.get(ROOT, headers=stranger)).json()["items"] == []
    assert (await client.get(url, headers=stranger)).status_code == 404
    assert (await client.post(url + "/answer/1", files=AUDIO, headers=stranger)).status_code == 404
    assert (await client.post(url + "/retry/1", headers=stranger)).status_code == 404
    async with factory.begin() as session:
        await session.execute(update(AudioFile).values(subject_id=None))
    assert not (await client.get(url, headers=auth_headers)).json()["current"]
    assert (
        await client.post(url + "/answer/1", files=AUDIO, headers=auth_headers)
    ).status_code == 409
    publish.assert_not_called()


async def test_legacy_notes_and_current_exam_guide_do_not_invent_offsets(
    client: AsyncClient,
    auth_headers: dict,
    factory: Factory,
    settings: Settings,
    ticket: dict,
    publish: Mock,
    speech: Mock,
    ai: AsyncMock,
) -> None:
    async with factory.begin() as session:
        await session.execute(update(Transcription).values(timestamps_json=[]))
        lecture = await session.scalar(select(AudioFile))
        summary = await session.scalar(select(Summary))
        session.add(
            Exam(
                user_id=lecture.user_id,
                subject_id=lecture.subject_id,
                subject_name="Астрономия",
                exam_date=date.today(),
                lecture_ids=[str(lecture.id)],
                summary_ids=[str(summary.id)],
                status="completed",
                materials={"questions": ["Что такое время?"]},
            )
        )
    url = await _create(client, auth_headers, {**ticket, "difficulty": "easy"})
    for step in (1, 2):
        result = await client.post(url + f"/answer/{step}", headers=auth_headers, files=AUDIO)
        assert result.status_code == 202
        await _run(publish, factory, settings)
    view = (await client.get(url, headers=auth_headers)).json()
    assert view["ticket"].startswith("Что такое время?")
    assert view["moments"][0]["start"] is None
    async with factory.begin() as session:
        await session.execute(update(AudioFile).values(status=LectureStatus.processing))
    reopened = (await client.get(url, headers=auth_headers)).json()
    assert reopened["moments"] == [] and reopened["feedback"] == MARK


@pytest.mark.parametrize("kind", ["document", "photo"])
async def test_oral_exam_uses_untimed_source_and_persists_exact_position(
    client: AsyncClient,
    auth_headers: dict,
    factory: Factory,
    settings: Settings,
    ticket: dict,
    publish: Mock,
    speech: Mock,
    ai: AsyncMock,
    kind: str,
) -> None:
    text = "📚 Введение. " * 1200 + SPOKEN
    async with factory.begin() as session:
        await session.execute(update(AudioFile).values(source_kind=kind, duration=None))
        await session.execute(
            update(Transcription).values(raw_text=text, clean_text=text, timestamps_json=[])
        )
        await session.execute(update(Summary).values(structured_markdown="# Краткие заметки"))
    url = await _create(client, auth_headers, ticket)
    for step in (1, 2):
        response = await client.post(url + f"/answer/{step}", headers=auth_headers, files=AUDIO)
        assert response.status_code == 202
        await _run(publish, factory, settings)
    item = (await client.get(url, headers=auth_headers)).json()
    assert item["state"] == "completed" and item["quota"]["used"] == 1
    moment = item["moments"][0]
    assert moment["start"] is None and moment["offset"] > 0
    assert SPOKEN in moment["text"]
    assert text.encode("utf-16-le")[moment["offset"] * 2 :].decode("utf-16-le") == moment["text"]
    assert (await client.get(url, headers=auth_headers)).json()["moments"] == [moment]


async def test_summary_only_legacy_ticket_does_not_link_an_absent_transcript(
    client: AsyncClient, auth_headers: dict, factory: Factory, ticket: dict
) -> None:
    await _create(client, auth_headers, ticket)
    async with factory.begin() as session:
        exam = await session.scalar(select(SmartOralExam))
        await session.execute(update(Transcription).values(clean_text="", timestamps_json=[]))
        source = await evidence(session, exam, 1000)
        assert source.moments[0].start is None and source.moments[0].offset is None
        assert SPOKEN in source.moments[0].text


async def test_monthly_student_cap_and_configurable_free_trial(
    client: AsyncClient,
    auth_headers: dict,
    ticket: dict,
    settings: Settings,
    factory: Factory,
) -> None:
    settings.smart_oral_free_limit = 0
    assert (await client.post(ROOT, headers=auth_headers, json=ticket)).status_code == 403
    settings.billing_mode = "demo"
    async with factory.begin() as session:
        owner = await session.scalar(select(User.id))
        await activate_plan(session, settings, owner, "student", uuid4())
    await _create(client, auth_headers, ticket)
    now = datetime.now(UTC)
    async with factory.begin() as session:
        exam = await session.scalar(select(SmartOralExam))
        exam.plan = "student"
        exam.completed_at = now
        exam.feedback = MARK
        await session.flush()
        quota = await allowance(session, settings, owner, now)
        assert quota.limit == 5 and quota.used == 1
        settings.smart_oral_student_limit = 1
        assert not (await allowance(session, settings, owner, now)).allowed
        exam.completed_at = now.replace(day=1) - timedelta(days=1)
        await session.flush()
        reset = await allowance(session, settings, owner, now)
        assert reset.used == 0 and reset.allowed


async def test_long_lecture_search_preserves_late_passages_and_spreads_ties(
    client: AsyncClient, auth_headers: dict, factory: Factory, ticket: dict
) -> None:
    await _create(client, auth_headers, ticket)
    async with factory.begin() as session:
        exam = await session.scalar(select(SmartOralExam))
        cues = [{"start": 10 * i, "end": 10 * i + 5, "text": f"Фрагмент {i}"} for i in range(120)]
        await session.execute(update(AudioFile).values(duration=1200))
        await session.execute(update(Transcription).values(timestamps_json=cues))
        result = await evidence(session, exam, 1000)
        assert any(m.start == 1190 for m in result.moments)
        cues[113]["text"] = SPOKEN
        await session.execute(update(Transcription).values(timestamps_json=cues))
        result = await evidence(session, exam, 1000)
        assert result.moments[0].start == 1130
        assert sum(len(m.text) for m in result.moments) <= 1000


@pytest.mark.postgres
async def test_concurrent_uploads_claim_one_job(
    client: AsyncClient,
    postgres_factory: Factory,
    publish: Mock,
    speech: Mock,
    ai: AsyncMock,
    settings: Settings,
) -> None:
    async def session_override() -> AsyncIterator[AsyncSession]:
        async with postgres_factory() as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    tokens = await register_and_login(client)
    headers = {"Authorization": "Bearer " + tokens["access_token"]}
    request = await _seed(postgres_factory)
    first, second = await asyncio.gather(*[_create(client, headers, request) for _ in range(2)])
    assert first == second
    for step in (1, 2):
        results = await asyncio.gather(
            *[
                client.post(first + f"/answer/{step}", files=AUDIO, headers=headers)
                for _ in range(2)
            ]
        )
        assert sorted(r.status_code for r in results) == [202, 409]
        exam_id, job_id, _ = publish.call_args.args
        await asyncio.gather(
            *[process_oral(exam_id, job_id, postgres_factory, settings) for _ in range(2)]
        )
        # A duplicate may exit while the winning worker is still transcribing.
        async with postgres_factory() as session:
            assert await session.scalar(select(SmartOralExam.audio)) is None
    assert speech.call_count == ai.await_count == 2
    assert (await client.get(first, headers=headers)).json()["quota"]["used"] == 1


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required")
@pytest.mark.parametrize("ext", ["webm", "wav", "ogg", "m4a", "mp3"])
def test_normalization_and_silence_rejection(
    ext: str, tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / ("speech." + ext)

    def generate(source: str) -> bytes:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                source,
                "-t",
                "1.5",
                "-vn",
                str(path),
            ],
            check=True,
        )
        return path.read_bytes()

    def mock_transcribe(self: object, audio: Path) -> Transcript:
        with wave.open(str(audio), "rb") as wav:
            assert wav.getnchannels() == 1 and wav.getframerate() == 16000
        return Transcript(SPOKEN, 1.5, [])

    monkeypatch.setattr(FasterWhisperTranscriber, "transcribe", mock_transcribe)
    voice = generate("sine=frequency=340")
    assert transcribe_answer(voice, settings) == SPOKEN
    settings.max_audio_seconds = 1
    with pytest.raises(InvalidAudio):
        transcribe_answer(voice, settings)
    settings.max_audio_seconds = 180
    with pytest.raises(InvalidAudio):
        transcribe_answer(generate("anullsrc"), settings)
