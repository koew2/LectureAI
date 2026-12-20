"""Bounded duration checks for quotes and worker-only Faster-Whisper transcription."""

import json
import math
import os
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

from app.core.config import Settings

AUDIO_FORMATS = {
    ".mp3": {"mp3"},
    ".wav": {"wav"},
    ".m4a": {"mov", "mp4", "m4a"},
    ".ogg": {"ogg"},
}
# Keep the API independent of the worker-only Faster-Whisper runtime.
SUPPORTED_LANGUAGES = frozenset(
    (
        "af am ar as az ba be bg bn bo br bs ca cs cy da de el en es et eu fa fi fo fr gl gu "
        "ha haw he hi hr ht hu hy id is it ja jw ka kk km kn ko la lb ln lo lt lv mg mi mk ml "
        "mn mr ms mt my ne nl nn no oc pa pl ps pt ro ru sa sd si sk sl sn so sq sr su sv sw "
        "ta te tg th tk tl tr tt uk ur uz vi yi yo zh yue"
    ).split()
)
LANGUAGE_REVIEW_THRESHOLD = 0.70
PREVIEW_SECONDS = 300
SAMPLE_RATE = 16000


class InvalidAudio(Exception):
    """An unsupported, empty, damaged or excessively long media file."""


@dataclass(frozen=True)
class Transcript:
    raw_text: str
    duration: float
    timestamps: list[dict[str, str | float]]
    detected_language: str | None = None
    language_probability: float | None = None


class Transcriber(Protocol):
    def transcribe(self, path: Path, *, language: str = "auto") -> Transcript: ...


@lru_cache(maxsize=1)
def whisper_model(model: str, device: str, compute_type: str) -> Any:
    # Optional heavy dependency: API-only installations do not load CTranslate2.
    from faster_whisper import WhisperModel

    return WhisperModel(model, device=device, compute_type=compute_type)


class FasterWhisperTranscriber:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _duration(self, path: Path) -> float:
        try:
            result = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-format_whitelist",
                    "ogg" if path.suffix == ".ogg" else "mp3,wav,mov",
                    "-protocol_whitelist",
                    "file",
                    "-show_entries",
                    "format=duration,format_name:stream=codec_type",
                    "-of",
                    "json",
                    str(path),
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
            data = json.loads(result.stdout)
            duration = float(data["format"]["duration"])
            formats = set(data["format"]["format_name"].split(","))
            has_audio = any(s.get("codec_type") == "audio" for s in data["streams"])
            if not has_audio or not formats.intersection(AUDIO_FORMATS.get(path.suffix, set())):
                raise InvalidAudio("File contents do not match a supported audio format")
        except (subprocess.SubprocessError, KeyError, ValueError, TypeError) as exc:
            raise InvalidAudio("Unable to decode the audio file") from exc
        if not math.isfinite(duration) or not 0 < duration <= self.settings.max_audio_seconds:
            raise InvalidAudio("Audio duration exceeds the configured limit or is invalid")
        return duration

    def measure_seconds(self, path: Path) -> float:
        """Count decoded mono samples in the first audio stream, just like Whisper.

        Tags and packet timestamps can disagree with the actual audio. Stream PCM
        directly to the null device and read only FFmpeg's bounded progress output.
        One extra sample distinguishes an exact fit from a clipped overlong input.
        """
        self._duration(path)  # Check the container and stream before decoding.
        limit = self.settings.max_audio_seconds * SAMPLE_RATE
        try:
            result = subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-y",
                    "-v",
                    "error",
                    "-xerror",
                    "-threads",
                    "1",
                    "-filter_threads",
                    "1",
                    "-format_whitelist",
                    "ogg" if path.suffix == ".ogg" else "mp3,wav,mov",
                    "-protocol_whitelist",
                    "file",
                    "-i",
                    str(path),
                    "-map",
                    "0:a:0",
                    "-vn",
                    "-sn",
                    "-dn",
                    "-af",
                    f"aresample={SAMPLE_RATE},atrim=end_sample={limit + 1},asetpts=N/SR/TB",
                    "-ac",
                    "1",
                    "-f",
                    "s16le",
                    "-stats_period",
                    "2",
                    "-progress",
                    "pipe:1",
                    "-nostats",
                    os.devnull,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                check=True,
                timeout=90,
            )
            # Only the last report counts. Reject incomplete progress on cancellation.
            report = dict(line.split("=", 1) for line in result.stdout.splitlines())
            size = int(report["total_size"])
            if report["progress"] != "end" or size % 2:
                raise InvalidAudio("Unable to decode the audio file")
        except (subprocess.SubprocessError, KeyError, ValueError) as exc:
            raise InvalidAudio("Unable to decode the audio file") from exc
        if not 0 < size <= 2 * limit:
            raise InvalidAudio("Audio duration exceeds the configured limit or is invalid")
        return size / (2 * SAMPLE_RATE)

    def decode_preview(self, path: Path) -> tuple[float, bytes]:
        """Decode only the first five minutes. Never copy input tags or extra streams."""
        duration = self._duration(path)
        limit = SAMPLE_RATE * min(PREVIEW_SECONDS, self.settings.max_audio_seconds)
        try:
            result = subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-threads",
                    "1",
                    "-format_whitelist",
                    "ogg" if path.suffix == ".ogg" else "mp3,wav,mov",
                    "-protocol_whitelist",
                    "file",
                    "-i",
                    str(path),
                    "-map",
                    "0:a:0",
                    "-vn",
                    "-sn",
                    "-dn",
                    "-af",
                    f"aresample={SAMPLE_RATE},atrim=end_sample={limit}",
                    "-ac",
                    "1",
                    "-f",
                    "s16le",
                    "-fs",
                    str(2 * limit),
                    "pipe:1",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=60,
            )
        except subprocess.SubprocessError as exc:
            raise InvalidAudio("Unable to decode the audio file") from exc
        samples = result.stdout[: 2 * limit]
        if not samples:
            raise InvalidAudio("Unable to decode the audio file")
        return duration, samples

    def transcribe(self, path: Path, *, language: str = "auto") -> Transcript:
        duration = self._duration(path)
        model = whisper_model(
            self.settings.whisper_model,
            self.settings.whisper_device,
            self.settings.whisper_compute_type,
        )
        selected = None if language == "auto" else language
        if selected and selected not in model.supported_languages:
            raise InvalidAudio("The selected language is unavailable for this speech model")
        segments, info = model.transcribe(
            str(path), language=selected, vad_filter=True, beam_size=5
        )
        timestamps: list[dict[str, str | float]] = [
            {
                "start": float(s.start),
                "end": min(float(s.end), duration),
                "text": str(s.text).strip(),
            }
            for s in segments
            if 0 <= s.start < min(s.end, duration)
        ]
        raw_text = " ".join(str(s["text"]) for s in timestamps).strip()
        if not raw_text:
            raise InvalidAudio("No speech was detected in the recording")
        # A manually supplied language gets 1.0 from Whisper even though detection never ran.
        auto_detected = selected is None and info.all_language_probs is not None
        return Transcript(
            raw_text=raw_text,
            duration=duration,
            timestamps=timestamps,
            detected_language=info.language,
            language_probability=float(info.language_probability) if auto_detected else None,
        )
