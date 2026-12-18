"""Map a key point to a real Whisper cue without asking a model to estimate time."""

import math
import re
from bisect import bisect_right
from collections.abc import Sequence
from typing import TypeGuard

# Older notes sometimes omit spoken fillers. Keep numbers, comparisons and negatives.
_FILLERS = frozenset({"ну", "вот", "итак", "э", "эм", "uh", "um"})
_TOKEN = re.compile(r"\d+(?:[.,]\d+)?|\w+|[≠=<>≤≥±%]")


def _words(text: str, skip_fillers: bool) -> str:
    words = _TOKEN.findall(text.casefold().replace("ё", "е"))
    if skip_fillers:
        words = [word for word in words if word not in _FILLERS]
    return " ".join(words)


def _valid_time(value: object) -> TypeGuard[float]:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def _index(
    segments: Sequence[dict[str, str | float]], skip_fillers: bool
) -> tuple[str, list[int], list[int]]:
    """Keep offsets in one normalized transcript so quotes may cross cue boundaries."""
    pieces: list[str] = []
    offsets: list[int] = []
    indices: list[int] = []
    previous_end: float | None = None
    position = 0
    for i, segment in enumerate(segments):
        start, end, text = segment.get("start"), segment.get("end"), segment.get("text")
        if (
            not _valid_time(start)
            or not _valid_time(end)
            or not isinstance(text, str)
            or not text.strip()
            or end <= start
        ):
            previous_end = None
            continue
        # A long pause or a missing timestamp breaks the quote.
        if previous_end is None or abs(start - previous_end) > 2:
            pieces.append(" \n")
            position += 2
        previous_end = end
        words = _words(text, skip_fillers)
        if words:
            offsets.append(position)
            indices.append(i)
            pieces.append(" " + words)
            position += 1 + len(words)
    return "".join(pieces) + " ", offsets, indices


def match_points(
    points: Sequence[str], segments: Sequence[dict[str, str | float]]
) -> list[int | None]:
    """Only link phrases found in order. Never infer offsets from a lecture's length."""
    result: list[int | None] = [None] * len(points)
    for skip_fillers in (False, True):
        if None not in result:
            break
        transcript, offsets, indices = _index(segments, skip_fillers)
        for i, point in enumerate(points):
            if result[i] is not None:
                continue
            words = _words(point, skip_fillers)
            if not words or (skip_fillers and words.count(" ") < 2):
                continue
            hit = transcript.find(" " + words + " ")
            if hit >= 0:
                result[i] = indices[bisect_right(offsets, hit) - 1]
    return result
