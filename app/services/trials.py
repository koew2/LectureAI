"""Server-owned temporary files and retention of unclaimed guest lectures."""

import asyncio
import logging
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.models import AudioFile
from app.services.storage import ALLOWED_EXTENSIONS, has_upload_space
from app.services.transcription import PREVIEW_SECONDS, SAMPLE_RATE, FasterWhisperTranscriber

logger = logging.getLogger(__name__)
TRIAL_LIFETIME = timedelta(hours=24)


def incoming_directory(settings: Settings) -> Path:
    return settings.upload_dir.resolve() / ".trial-input"


def preview_path(settings: Settings, file_id: UUID) -> Path:
    return settings.upload_dir.resolve() / f"{file_id}.wav"


def decode_preview(settings: Settings, file_id: UUID, source: Path) -> tuple[float, bytes]:
    if source.suffix not in ALLOWED_EXTENSIONS or source != (
        incoming_directory(settings) / f"{file_id}{source.suffix}"
    ):
        raise ValueError("Invalid trial source")
    preview = preview_path(settings, file_id)
    if not has_upload_space(
        preview.parent, PREVIEW_SECONDS * SAMPLE_RATE * 2 + 44, settings.upload_min_free_bytes
    ):
        raise OSError("Insufficient preview storage")
    return FasterWhisperTranscriber(settings).decode_preview(source)


def write_preview(preview: Path, samples: bytes) -> float:
    with wave.open(str(preview), "wb") as target:
        target.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        target.writeframes(samples)
    return len(samples) / (2 * SAMPLE_RATE)


def _sweep_inputs(settings: Settings, before: datetime) -> None:
    # A worker or API crash can leave an unreferenced incoming upload after commit.
    directory = incoming_directory(settings)
    if not directory.is_dir() or directory.is_symlink():
        return
    for path in directory.iterdir():
        if path.suffix not in ALLOWED_EXTENSIONS:
            continue
        try:
            if str(UUID(path.stem)) == path.stem and path.lstat().st_mtime < before.timestamp():
                path.unlink(missing_ok=True)
        except ValueError:
            continue
        except OSError:
            logger.warning("Stale trial input cleanup will be retried")


def _remove_trial_files(settings: Settings, file_id: UUID) -> None:
    # Never unlink a path read from the database, even if a row is corrupted.
    for extension in ALLOWED_EXTENSIONS:
        (incoming_directory(settings) / f"{file_id}{extension}").unlink(missing_ok=True)
    preview_path(settings, file_id).unlink(missing_ok=True)


async def expire_trials(factory: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    """Serialize expiry against a claim. FK cascades also remove the private study material."""
    now = datetime.now(UTC)
    async with factory() as session:
        expired = await session.scalars(
            select(AudioFile)
            .where(AudioFile.user_id.is_(None), AudioFile.trial_expires_at <= now)
            .order_by(AudioFile.trial_expires_at)
            .limit(50)
            .with_for_update(skip_locked=True)
        )
        for trial in expired.all():
            try:
                await asyncio.to_thread(_remove_trial_files, settings, trial.id)
            except OSError:
                logger.warning("Trial cleanup will be retried for %s", trial.id)
                continue
            await session.delete(trial)
        await session.commit()
    await asyncio.to_thread(_sweep_inputs, settings, now - TRIAL_LIFETIME)
