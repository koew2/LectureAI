"""Minute reservations follow the terminal worker outcome, not Celery delivery attempts."""

import asyncio
import os
import shutil
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from kombu import Connection, Producer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.billing_models import SandboxEntry
from app.checkout_models import Payment, Quote
from app.core.config import Settings
from app.models import AudioFile, LectureProcessingResult, LectureStatus, Summary
from app.recovery import _queued_ids, is_stalled, recover_due, schedule_lecture, watch_lectures
from app.services.ai import AIService, AIUnavailable
from app.services.billing import reserve_minutes
from app.services.checkout import finish_lecture
from app.services.processing import process_lecture
from app.services.transcription import (
    SAMPLE_RATE,
    FasterWhisperTranscriber,
    InvalidAudio,
    Transcript,
)
from app.worker import celery_app, enqueue_lecture
from tests.test_processing import new_lecture, study_notes

Factory = async_sessionmaker[AsyncSession]


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs FFmpeg")
def test_quote_counts_decoded_samples_and_rejects_one_extra_sample(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.max_audio_seconds = 60
    meter = FasterWhisperTranscriber(settings)
    recording = tmp_path / "lecture.wav"
    with wave.open(str(recording), "wb") as target:
        target.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        target.writeframes(b"\x01\x00" * 60 * SAMPLE_RATE)
    assert meter.measure_seconds(recording) == 60
    # Even if the header substantially understates the length, the limit still applies.
    monkeypatch.setattr(meter, "_duration", lambda path: 1.0)
    with wave.open(str(recording), "wb") as target:
        target.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        target.writeframes(b"\x01\x00" * (60 * SAMPLE_RATE + 1))
    with pytest.raises(InvalidAudio):
        meter.measure_seconds(recording)
    settings.max_audio_seconds = 61
    assert meter.measure_seconds(recording) == 60 + 1 / SAMPLE_RATE


@pytest.mark.parametrize("progress", ["", "total_size=32\nprogress=continue", "progress=end"])
def test_incomplete_measurement_cannot_create_a_quote(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, progress: str
) -> None:
    meter = FasterWhisperTranscriber(settings)
    monkeypatch.setattr(meter, "_duration", lambda path: 30)
    monkeypatch.setattr(
        "app.services.transcription.subprocess.run", Mock(return_value=Mock(stdout=progress))
    )
    with pytest.raises(InvalidAudio):
        meter.measure_seconds(Path("lecture.wav"))


@pytest.fixture
async def reserved(settings: Settings, factory: Factory) -> UUID:
    settings.billing_mode = "demo"
    file_id = await new_lecture(factory)
    async with factory() as session:
        lecture = await session.get(AudioFile, file_id)
        assert lecture and lecture.user_id
        lecture.duration = 60.5
        await reserve_minutes(session, settings, lecture.user_id, file_id, 2)
        await session.commit()
    return file_id


async def history(factory: Factory) -> list[str]:
    async with factory() as session:
        query = select(SandboxEntry.kind).order_by(SandboxEntry.id)
        return list((await session.scalars(query)).all())


async def test_language_review_and_redelivery_keep_one_reservation(
    reserved: UUID, factory: Factory, settings: Settings
) -> None:
    speech = Mock()
    speech.transcribe.return_value = Transcript("Text", 61, [], "en", 0.1)
    ai = Mock(spec=AIService)
    ai.generate_notes = AsyncMock(return_value=study_notes())
    await process_lecture(reserved, factory, speech, ai, settings)
    assert await history(factory) == ["reserve"]
    async with factory() as session:
        lecture = await session.get(AudioFile, reserved)
        assert lecture and lecture.status == LectureStatus.needs_review
        assert lecture.duration == 60.5
        schedule_lecture(lecture, settings)
        await session.commit()
    await process_lecture(reserved, factory, speech, ai, settings)
    await process_lecture(reserved, factory, speech, ai, settings)
    assert await history(factory) == ["reserve", "charge"]
    speech.transcribe.assert_called_once()
    ai.generate_notes.assert_awaited_once()
    async with factory() as session:
        lecture = await session.get(AudioFile, reserved)
        assert lecture
        lecture.requested_language = "en"
        schedule_lecture(lecture, settings)
        await session.commit()
    await process_lecture(reserved, factory, speech, ai, settings)
    assert await history(factory) == ["reserve", "charge"]


@pytest.mark.parametrize("failure", [InvalidAudio, AIUnavailable])
async def test_worker_failure_releases_once_then_retry_charges_once(
    reserved: UUID, factory: Factory, settings: Settings, failure: type[Exception]
) -> None:
    speech = Mock()
    speech.transcribe.return_value = Transcript("Text", 61, [])
    ai = Mock(spec=AIService)
    ai.generate_notes = AsyncMock(return_value=study_notes())
    failed_step = speech.transcribe if failure is InvalidAudio else ai.generate_notes
    failed_step.side_effect = failure("unavailable")
    with pytest.raises(failure):
        await process_lecture(reserved, factory, speech, ai, settings)
    await process_lecture(reserved, factory, speech, ai, settings)
    assert await history(factory) == ["reserve", "release"]
    async with factory() as session:
        lecture = await session.get(AudioFile, reserved)
        assert lecture and lecture.user_id and lecture.status == LectureStatus.failed
        await reserve_minutes(session, settings, lecture.user_id, reserved, 2)
        schedule_lecture(lecture, settings)
        await session.commit()
    failed_step.side_effect = None
    await process_lecture(reserved, factory, speech, ai, settings)
    assert await history(factory) == ["reserve", "release", "reserve", "charge"]
    assert speech.transcribe.call_count == (2 if failure is InvalidAudio else 1)


async def test_stale_worker_cannot_charge_after_recovery(
    reserved: UUID, factory: Factory, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def lose_claim(*args: object, **kwargs: object) -> object:
        # A replacement worker took over after a lost PostgreSQL connection.
        assert await recover_due(factory, settings, force=True) == 1
        return study_notes()

    monkeypatch.setattr("app.recovery.enqueue_lecture", Mock())
    speech = Mock()
    speech.transcribe.return_value = Transcript("Text", 61, [])
    ai = Mock(spec=AIService)
    ai.generate_notes = AsyncMock(side_effect=lose_claim)
    await process_lecture(reserved, factory, speech, ai, settings)
    assert await history(factory) == ["reserve"]
    async with factory() as session:
        assert await session.scalar(select(Summary)) is None
    ai.generate_notes = AsyncMock(return_value=study_notes())
    await process_lecture(reserved, factory, speech, ai, settings)
    assert await history(factory) == ["reserve", "charge"]
    speech.transcribe.assert_called_once()


async def test_failure_after_charge_rolls_back_notes_and_releases_minutes(
    reserved: UUID, factory: Factory, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def interrupt(
        session: AsyncSession, config: Settings, lecture: AudioFile, *, success: bool
    ) -> None:
        await finish_lecture(session, config, lecture, success=success)
        if success:
            await session.flush()
            raise RuntimeError("interrupted before commit")

    monkeypatch.setattr("app.services.processing.finish_lecture", interrupt)
    speech = Mock()
    speech.transcribe.return_value = Transcript("Text", 61, [])
    ai = Mock(spec=AIService)
    ai.generate_notes = AsyncMock(return_value=study_notes())
    with pytest.raises(RuntimeError, match="interrupted before commit"):
        await process_lecture(reserved, factory, speech, ai, settings)
    async with factory() as session:
        assert await session.scalar(select(Summary)) is None
        assert await session.scalar(select(LectureProcessingResult.successful)) is False
    assert await history(factory) == ["reserve", "release"]


async def test_priority_survives_requeue_and_terminal_timeout_releases_once(
    reserved: UUID, factory: Factory, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.lecture_recovery_limit = 1
    enqueue = Mock(side_effect=OSError("broker unavailable"))
    monkeypatch.setattr("app.recovery.enqueue_lecture", enqueue)
    async with factory() as session:
        lecture = await session.get(AudioFile, reserved)
        assert lecture
        lecture.billing_priority = True
        await session.commit()
    assert await recover_due(factory, settings) == 1
    enqueue.assert_called_once_with(reserved, priority=True)
    assert await history(factory) == ["reserve"]
    async with factory() as session:
        lecture = await session.get(AudioFile, reserved)
        assert lecture and lecture.status == LectureStatus.pending
        lecture.next_dispatch_at = lecture.created_at
        await session.commit()
    assert await recover_due(factory, settings) == 0
    assert await recover_due(factory, settings, force=True) == 0
    assert await history(factory) == ["reserve", "release"]


@pytest.mark.parametrize("success", [True, False])
async def test_single_lecture_waits_for_capture_or_requests_cancellation(
    settings: Settings,
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    success: bool,
) -> None:
    settings.billing_mode = "demo"
    file_id = await new_lecture(factory)
    now = datetime.now(UTC)
    async with factory() as session:
        lecture = await session.get(AudioFile, file_id)
        assert lecture and lecture.user_id
        session.add(
            Quote(
                id=file_id,
                user_id=lecture.user_id,
                language="en",
                duration=60,
                state="single",
                filename="lecture.wav",
                file_path=lecture.file_path,
                digest="a" * 64,
                expires_at=now + timedelta(hours=24),
            )
        )
        session.add(
            Payment(
                request_id=uuid4(),
                user_id=lecture.user_id,
                quote_id=file_id,
                lecture_id=file_id,
                provider="demo",
                price=settings.billing_single_price,
                minutes=1,
                questions=0,
                product="single",
                status="authorized",
                created_at=now,
            )
        )
        await session.commit()
    speech = Mock()
    speech.transcribe.return_value = Transcript("Text", 60, [])
    ai = Mock(spec=AIService)
    notify = AsyncMock()
    enqueue = Mock()
    monkeypatch.setattr("app.services.processing.notify_lecture_owner", notify)
    monkeypatch.setattr("app.recovery.enqueue_lecture", enqueue)
    if success:
        ai.generate_notes = AsyncMock(return_value=study_notes())
        await process_lecture(file_id, factory, speech, ai, settings)
        notify.assert_not_called()
    else:
        ai.generate_notes = AsyncMock(side_effect=AIUnavailable())
        with pytest.raises(AIUnavailable):
            await process_lecture(file_id, factory, speech, ai, settings)
    assert await recover_due(factory, settings, force=True) == 0
    enqueue.assert_not_called()
    await process_lecture(file_id, factory, speech, ai, settings)
    ai.generate_notes.assert_awaited_once()
    assert await history(factory) == []
    async with factory() as session:
        payment = await session.scalar(select(Payment))
        assert payment and payment.next_check_at
        assert payment.status == ("capturing" if success else "canceling")
        lecture = await session.get(AudioFile, file_id)
        assert lecture and lecture.awaiting_capture is success
        assert lecture.status == (LectureStatus.processing if success else LectureStatus.failed)
        lecture.updated_at = now - timedelta(days=1)
        assert not is_stalled(lecture, settings)
        assert await session.scalar(select(LectureProcessingResult.successful)) is (
            None if success else False
        )


async def test_slow_provider_cannot_block_recovery(
    settings: Settings, factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.billing_mode = "demo"
    polling = asyncio.Event()
    recovered = asyncio.Event()

    async def poll(*args: object) -> None:
        polling.set()
        await asyncio.Event().wait()

    async def recover(*args: object, **kwargs: object) -> None:
        await polling.wait()
        recovered.set()

    monkeypatch.setattr("app.recovery.reconcile_payments", poll)
    monkeypatch.setattr("app.recovery.recover_due", recover)
    task = asyncio.create_task(watch_lectures(factory, settings))
    try:
        await asyncio.wait_for(recovered.wait(), timeout=3)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_real_redis_dispatch_and_recovery_recognize_both_priorities(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = os.environ.get("TEST_REDIS_URL", "")
    if not url:
        pytest.skip("TEST_REDIS_URL is not configured")
    settings.billing_mode = "demo"
    settings.redis_url = url
    app = Mock()
    queue = f"billing-{uuid4().hex}"
    app.conf.task_default_queue = queue
    monkeypatch.setattr("app.recovery.celery_app", app)
    monkeypatch.setattr("app.worker.celery_app", app)
    monkeypatch.setattr("app.worker.get_settings", lambda: settings)
    regular, pro = uuid4(), uuid4()
    enqueue_lecture(regular)
    enqueue_lecture(pro, priority=True)

    # Use the configured Kombu transport with a private queue and no shared bindings.
    options = celery_app.conf.broker_transport_options
    with Connection(url, transport_options=options) as connection:
        channel = connection.channel()
        producer = Producer(channel, routing_key=queue)
        for task in app.send_task.call_args_list:
            headers = {"id": task.kwargs["task_id"], "task": task.args[0]}
            producer.publish({}, headers=headers, priority=task.kwargs["priority"])
        assert await _queued_ids(settings) == {str(pro), str(regular)}
        assert channel.basic_get(queue, no_ack=True).headers["id"] == str(pro)
        assert channel.basic_get(queue, no_ack=True).headers["id"] == str(regular)
        assert not await _queued_ids(settings)
