"""Export the same small Markdown subset as the reader, without evaluating supplied markup."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from io import BytesIO
from pathlib import Path
from threading import Lock
from xml.sax.saxutils import escape

from docx import Document
from docx.document import Document as WordDocument
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_COLOR_INDEX, WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt, RGBColor
from pydantic import TypeAdapter
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import registerFont, registerFontFamily
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import BaseDocTemplate, Flowable, Paragraph, SimpleDocTemplate

from app.schemas import SummaryMarkdown

_MARKDOWN = TypeAdapter(SummaryMarkdown)
_INLINE = re.compile(r"(\*\*[^*]+\*\*|==(?:[^=]|=(?!=))+==|`[^`]+`)")
_FONT_DIR = Path(__file__).resolve().parents[1] / "fonts"
_PDF_LOCK = Lock()
_ACCENT = "6137CB"
_INK = "1C1B20"
_MUTED = "605E67"


@dataclass(frozen=True)
class _Block:
    style: str
    text: str
    marker: str | None = None


def _clean(text: str) -> str:
    """Keep control characters that delimit paragraphs, discard invalid XML code points."""
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "", text).strip()


def _blocks(title: str, markdown: str, key_points: list[str]) -> Iterator[_Block]:
    # Older saved summaries need the same newline repair as the lecture detail API.
    body = _clean(_MARKDOWN.validate_python(markdown))
    outline = "\n".join(f"- {point}" for point in key_points)
    if outline and (body == outline or body.endswith("\n" + outline)):
        body = body.removesuffix(outline).rstrip()

    lines = [line.strip() for line in body.splitlines() if line.strip()]
    # Prefer the lecture topic to a recorder's machine-generated filename.
    if lines and lines[0].startswith("# "):
        title = lines.pop(0)[2:].strip()
    yield _Block("Title", _clean(title) or "Конспект лекции")
    number = 0
    for line in lines:
        if numbered := re.fullmatch(r"\d+[.)]\s+(.+)", line):
            number += 1
            yield _Block("List Number", numbered[1], f"{number}.")
            continue
        number = 0
        if heading := re.fullmatch(r"(#{1,6})\s+(.+)", line):
            yield _Block("Heading 1" if len(heading[1]) <= 2 else "Heading 2", heading[2])
        elif bullet := re.fullmatch(r"[-*+]\s+(.+)", line):
            yield _Block("List Bullet", bullet[1], "•")
        else:
            yield _Block("Normal", line)
    if key_points:
        if body.rpartition("\n")[2].lstrip("# ").casefold() != "ключевые мысли":
            yield _Block("Heading 1", "Ключевые мысли")
        for point in key_points:
            yield _Block("List Bullet", _clean(point), "•")


def _runs(text: str) -> Iterator[tuple[str, str]]:
    for part in _INLINE.split(text):
        if part.startswith("**") and part.endswith("**") and len(part) > 4:
            yield "bold", part[2:-2]
        elif part.startswith("==") and part.endswith("==") and len(part) > 4:
            yield "highlight", part[2:-2]
        elif part.startswith("`") and part.endswith("`") and len(part) > 2:
            yield "code", part[1:-1]
        elif part:
            yield "plain", part


def _pdf_text(text: str) -> str:
    result = []
    for kind, value in _runs(text):
        safe = escape(value)
        if kind == "bold":
            safe = f"<b>{safe}</b>"
        elif kind == "highlight":
            safe = f'<span backColor="#FFE978">{safe}</span>'
        elif kind == "code":
            safe = f'<font color="#{_ACCENT}">{safe}</font>'
        result.append(safe)
    return "".join(result)


def _page(canvas: Canvas, doc: BaseDocTemplate) -> None:
    canvas.saveState()
    canvas.setFont("DejaVuSans-Bold", 10)
    canvas.setFillColor(HexColor("#" + _ACCENT))
    canvas.drawString(22 * mm, A4[1] - 15 * mm, "LectureAI")
    canvas.setFont("DejaVuSans", 9)
    canvas.setFillColor(HexColor("#" + _MUTED))
    canvas.drawRightString(A4[0] - 22 * mm, A4[1] - 15 * mm, "Конспект лекции")
    canvas.drawCentredString(A4[0] / 2, 12 * mm, str(doc.page))
    canvas.restoreState()


def _pdf(blocks: list[_Block]) -> bytes:
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=20 * mm,
        rightMargin=20 * mm,
        topMargin=23 * mm,
        bottomMargin=20 * mm,
        author="LectureAI",
        title=blocks[0].text,
    )
    normal = ParagraphStyle(
        "Normal",
        fontName="DejaVuSans",
        fontSize=11,
        leading=16,
        spaceAfter=7,
        textColor=HexColor("#" + _INK),
        allowWidows=0,
    )
    heading = ParagraphStyle(
        "Heading 1",
        normal,
        fontName="DejaVuSans-Bold",
        fontSize=15,
        leading=20,
        spaceBefore=12,
        keepWithNext=True,
    )
    item = ParagraphStyle(
        "List",
        normal,
        leftIndent=22,
        bulletFontName="DejaVuSans-Bold",
        bulletFontSize=10,
        bulletColor=HexColor("#" + _ACCENT),
    )
    styles = {
        "Normal": normal,
        "Title": ParagraphStyle("Title", heading, fontSize=21, leading=27, spaceAfter=14),
        "Heading 1": heading,
        "Heading 2": ParagraphStyle("Heading 2", heading, fontSize=12, leading=17),
        "List Bullet": item,
        "List Number": item,
    }
    story: list[Flowable] = [
        Paragraph(_pdf_text(block.text), styles[block.style], bulletText=block.marker)
        for block in blocks
    ]
    doc.build(story, onFirstPage=_page, onLaterPages=_page)
    return buffer.getvalue()


def _word_layout(doc: WordDocument) -> None:
    section = doc.sections[0]
    section.page_width, section.page_height = Mm(210), Mm(297)
    section.left_margin = section.right_margin = Mm(22)
    section.top_margin, section.bottom_margin = Mm(25), Mm(22)
    section.header_distance = section.footer_distance = Mm(12)
    for name, size in (("Normal", 12), ("Title", 21), ("Heading 1", 15), ("Heading 2", 13)):
        style = doc.styles[name]
        style.font.name = "Arial"
        style.font.size = Pt(size)
        style.font.color.rgb = RGBColor.from_string(_INK)
        style.font.bold = name != "Normal"
        for font in style.element.xpath("./w:rPr/w:rFonts"):
            for attr in ("asciiTheme", "hAnsiTheme"):
                font.attrib.pop(qn("w:" + attr), None)
        spacing = style.paragraph_format
        spacing.line_spacing = 1.15
        spacing.space_after = Pt(14 if name == "Title" else 7)
        spacing.space_before = Pt(12 if name.startswith("Heading") else 0)
        spacing.keep_with_next = name != "Normal"
        spacing.widow_control = True
    for border in doc.styles["Title"].element.xpath("./w:pPr/w:pBdr/w:bottom"):
        border.set(qn("w:val"), "nil")
    for name in ("List Number", "List Bullet"):
        for spacing_rule in doc.styles[name].element.xpath("./w:pPr/w:contextualSpacing"):
            spacing_rule.set(qn("w:val"), "0")
    tabs = doc.styles["Header"].paragraph_format.tab_stops
    tabs.clear_all()
    tabs.add_tab_stop(Mm(166), WD_TAB_ALIGNMENT.RIGHT)
    header = section.header.paragraphs[0]
    brand = header.add_run("LectureAI")
    brand.bold = True
    brand.font.size = Pt(10)
    brand.font.color.rgb = RGBColor.from_string(_ACCENT)
    label = header.add_run("\tКонспект лекции")
    label.font.size = Pt(10)
    label.font.color.rgb = RGBColor.from_string(_MUTED)
    footer = section.footer.paragraphs[0]
    doc.styles["Footer"].font.size = Pt(10)
    doc.styles["Footer"].font.color.rgb = RGBColor.from_string(_MUTED)
    footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
    page = OxmlElement("w:fldSimple")
    page.set(qn("w:instr"), "PAGE")
    footer._p.append(page)


def _docx(blocks: list[_Block]) -> bytes:
    doc = Document()
    _word_layout(doc)
    props = doc.core_properties
    props.title = blocks[0].text[:255]
    props.author = props.last_modified_by = "LectureAI"
    props.comments = ""
    props.created = props.modified = datetime.now(UTC)
    numbering = doc.part.numbering_part.element
    list_id = 0
    for block in blocks:
        paragraph = doc.add_paragraph(style=block.style)
        if block.style == "List Number":
            if block.marker == "1.":
                # Restart each list with Word's own editable decimal numbering definition.
                definition = numbering.xpath(
                    './w:abstractNum[w:lvl/w:pStyle/@w:val="ListNumber"]/@w:abstractNumId'
                )[0]
                sequence = numbering.add_num(int(definition))
                sequence.add_lvlOverride(0).add_startOverride(1)
                list_id = sequence.numId
            num = paragraph._p.get_or_add_pPr().get_or_add_numPr()
            num.get_or_add_numId().val = list_id
        for kind, value in _runs(block.text):
            run = paragraph.add_run(value)
            if kind == "bold":
                run.bold = True
            elif kind == "highlight":
                run.font.highlight_color = WD_COLOR_INDEX.YELLOW
            elif kind == "code":
                run.font.name = "Consolas"
                run.font.color.rgb = RGBColor.from_string(_ACCENT)
    buffer = BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def export_summary(title: str, markdown: str, key_points: list[str], format: str) -> bytes:
    """Build an attachment in memory; no private document is written to a shared path."""
    blocks = list(_blocks(title, markdown, key_points))
    if format == "docx":
        return _docx(blocks)
    if format == "pdf":
        # ReportLab's dynamic font subsets must not be shared by concurrent documents.
        with _PDF_LOCK:
            _register_fonts()
            return _pdf(blocks)
    raise ValueError("Unsupported summary format")


@cache
def _register_fonts() -> None:
    for name in ("DejaVuSans", "DejaVuSans-Bold"):
        registerFont(TTFont(name, str(_FONT_DIR / f"{name}.ttf")))
    registerFontFamily("DejaVuSans", normal="DejaVuSans", bold="DejaVuSans-Bold")
