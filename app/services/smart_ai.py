"""Only the server may supply reference labels, URLs and playback times."""

import re

_UNVERIFIED = re.compile(
    r"\x00|https?://|#study/|\b\d+:\d\d\b"
    r"|\b(?:фрагмент\w*|источник\w*|excerpt|source)(?:\s+(?:индекс\w*|index|id))?"
    r"\s*[:№#]?\s*\d+\b"
    r"|\[\d+(?:\s*,\s*\d+)*\]",
    re.IGNORECASE,
)
_PARENTHETICAL = re.compile(
    r"[ \t]*\((?:(?:см\.|по|согласно|соответствует)\s+)?"
    r"(?:источник(?:у|и|ам|е|ах|а)?|фрагмент(?:у|ы|ам|е|ах|а)?|sources?|excerpts?)"
    r"\s*[:№#]?\s*\d+(?:(?:\s*[,;]\s*|\s+и\s+)\d+)*\)",
    re.IGNORECASE,
)


def remove_labels(text: str) -> str:
    """Drop isolated model labels. Links still come only from the verified sources array."""
    return _PARENTHETICAL.sub("", text).strip()


def has_reference(text: str) -> bool:
    return _UNVERIFIED.search(text) is not None


def text_offset(text: str, quote: str) -> int:
    """Translate a verified excerpt position into the browser's UTF-16 code units."""
    start = text.index(quote)
    return len(text[:start].encode("utf-16-le")) // 2
