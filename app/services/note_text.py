"""Plain text and inline styles shared by library search and the file exporters."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal

_INLINE = re.compile(r"((?<![\w)])\*\*[^*]+\*\*|(?<![\w)])==(?:[^=]|=(?!=))+==|`[^`]+`)")
_PREFIX = re.compile(r"^(?:#{1,6}|[-*+]|\d+[.)])\s+")
_DIVIDER = re.compile(r":?-{3,}:?")
Alignment = Literal["left", "center", "right"]


@dataclass(frozen=True)
class NoteTable:
    """A complete, bounded table. The first row contains the column headings."""

    rows: tuple[tuple[str, ...], ...]
    alignments: tuple[Alignment, ...]


def _alignment(divider: str) -> Alignment:
    if not divider.endswith(":"):
        return "left"
    return "center" if divider.startswith(":") else "right"


def _table(lines: list[str]) -> NoteTable | None:
    if not 3 <= len(lines) <= 102:
        return None
    columns = lines[0].count("|") - 1
    if not 2 <= columns <= 10:
        return None
    rows = []
    for index, line in enumerate(lines):
        if not (line.startswith("|") and line.endswith("|")) or r"\|" in line:
            return None
        if line.count("|") != columns + 1:
            return None
        cells = tuple(value.strip() for value in line[1:-1].split("|"))
        if not any(cells) or any(len(cell) > (256 if index == 0 else 4096) for cell in cells):
            return None
        rows.append(cells)
    if not all(_DIVIDER.fullmatch(cell) for cell in rows[1]):
        return None
    return NoteTable((rows[0], *rows[2:]), tuple(_alignment(cell) for cell in rows[1]))


def pipe_line(line: str) -> bool:
    return line.startswith("|") or line.endswith("|")


def note_blocks(markdown: str) -> Iterator[str | NoteTable]:
    """Parse adjacent pipe rows as a unit so a malformed tail never loses text."""
    pending: list[str] = []
    for raw in markdown.splitlines() + [""]:
        line = raw.strip()
        if pipe_line(line):
            pending.append(line)
            continue
        if pending:
            if table := _table(pending):
                yield table
            else:
                yield from pending
            pending = []
        if line:
            yield line


def inline_runs(text: str) -> Iterator[tuple[str, str]]:
    # Valid table cells have already been separated. Preserve malformed rows literally.
    if pipe_line(text):
        yield "plain", text
        return
    for index, part in enumerate(_INLINE.split(text)):
        if not part:
            continue
        if index % 2 == 0:
            yield "plain", part
        elif part.startswith("**") and part.endswith("**") and len(part) > 4:
            yield "bold", part[2:-2]
        elif part.startswith("==") and part.endswith("==") and len(part) > 4:
            yield "highlight", part[2:-2]
        elif part.startswith("`") and part.endswith("`") and len(part) > 2:
            yield "code", part[1:-1]


def visible_notes(markdown: str | None) -> str:
    """Match the reader's rendered lines, preserving literal operators such as x**2."""
    lines: list[str] = []
    for block in note_blocks(markdown or ""):
        if isinstance(block, NoteTable):
            for row in block.rows:
                cells = ("".join(part for _, part in inline_runs(cell)) for cell in row)
                lines.append(" ".join(cell for cell in cells if cell))
            continue
        text = block if pipe_line(block) else _PREFIX.sub("", block)
        if text:
            lines.append("".join(part for _, part in inline_runs(text)))
    return "\n".join(lines)
