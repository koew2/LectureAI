"""Access to study tools, document accounting and durable user-authored text."""

import csv
import html
import re
from datetime import UTC, date, datetime
from io import StringIO
from uuid import UUID

from fastapi import HTTPException
from pydantic import TypeAdapter
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.material_models import MaterialEdit
from app.models import AudioFile, Flashcard, LectureStatus, Summary, User
from app.schemas import MaterialAccess, MaterialNotes, SummaryMarkdown
from app.services.billing import active_plan

_MARKDOWN = TypeAdapter(SummaryMarkdown)
FREE_DOCUMENTS = 3


def _month() -> date:
    return datetime.now(UTC).date().replace(day=1)


async def material_access(
    session: AsyncSession, settings: Settings, owner: UUID, *, lock: bool = False
) -> MaterialAccess:
    if lock:
        await session.scalar(
            select(User.id).where(User.id == owner).with_for_update(key_share=True)
        )
    plan, _ = await active_plan(session, settings, owner)
    pro = settings.billing_mode == "off" or plan == "pro"
    student = pro or plan == "student"
    left = None
    if not student:
        # Keep a slot for queued work. Release failures unless this was a regeneration.
        used = await session.scalar(
            select(func.count(AudioFile.id)).where(
                AudioFile.user_id == owner,
                AudioFile.document_month == _month(),
                or_(AudioFile.status != LectureStatus.failed, AudioFile.summary.has()),
            )
        )
        left = max(0, FREE_DOCUMENTS - (used or 0))
    return MaterialAccess(
        photos=student, maps=student, translate=student, speech=pro, documents_left=left
    )


async def authorize_source(
    session: AsyncSession, settings: Settings, owner: UUID, lecture: AudioFile
) -> None:
    access = await material_access(session, settings, owner, lock=True)
    if lecture.source_kind == "photo":
        if not access.photos:
            raise HTTPException(403, "Фотографии доступны с тарифа Student.")
    elif lecture.source_kind == "document":
        # Re-generating an existing document never uses a second slot.
        if await session.scalar(select(Summary.id).where(Summary.file_id == lecture.id)):
            return
        if access.documents_left == 0:
            raise HTTPException(403, "На Free доступно 3 документа за календарный месяц.")
        lecture.document_month = None if access.documents_left is None else _month()


def material_notes(summary: Summary, edit: MaterialEdit | None) -> MaterialNotes:
    original = _MARKDOWN.validate_python(summary.structured_markdown)
    return MaterialNotes(
        text=edit.text if edit else original,
        edited=bool(edit),
        original=original,
        version=str(summary.id) + ("/" + str(edit.version) if edit else ""),
    )


def snippet(content: str | None, term: str) -> str | None:
    if not content:
        return None
    match = re.search(re.escape(term), content, flags=re.IGNORECASE)
    if not match:
        return None
    start, end = max(0, match.start() - 42), match.end() + 85
    return ("…" if start else "") + content[start:end].strip() + ("…" if end < len(content) else "")


def _anki_field(text: str) -> str:
    # Preserve literal markup and control characters without introducing TSV columns,
    # directives or Anki media references from model output.
    value = html.escape(text.replace("\r\n", "\n").replace("\r", "\n"), quote=False)
    return value.replace("\n", "<br>").replace("\t", "&#9;").replace("[", "&#91;")


def anki_tsv(cards: list[Flashcard]) -> bytes:
    output = StringIO(newline="")
    output.write("#separator:tab\n#html:true\n")
    writer = csv.writer(output, delimiter="\t", lineterminator="\n", quoting=csv.QUOTE_ALL)
    for card in cards:
        writer.writerow([_anki_field(card.question), _anki_field(card.answer)])
    return output.getvalue().encode("utf-8")
