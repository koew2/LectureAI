"""Export the same small Markdown subset as the reader, without evaluating supplied markup."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from io import BytesIO
from pathlib import Path
from threading import Lock
from typing import Literal
from xml.sax.saxutils import escape

from docx import Document
from docx.document import Document as WordDocument
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_COLOR_INDEX, WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt, RGBColor
from docx.text.paragraph import Paragraph as WordParagraph
from reportlab.lib.colors import HexColor
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import registerFont, registerFontFamily
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import (
    BaseDocTemplate,
    Flowable,
    LongTable,
    Paragraph,
    SimpleDocTemplate,
    TableStyle,
)

from app.services.note_text import NoteTable, inline_runs, note_blocks, pipe_line

_FONT_DIR = Path(__file__).resolve().parents[1] / "fonts"
_PDF_LOCK = Lock()
_ACCENT = "6137CB"
_INK = "1C1B20"
_MUTED = "605E67"
_HEADER_FILL = "F0ECFC"
_GRID = "D1C9E6"


@dataclass(frozen=True)
class _Block:
    style: str
    text: str
    marker: str | None = None
    table: NoteTable | None = None


def _clean(text: str) -> str:
    """Keep control characters that delimit paragraphs, discard invalid XML code points."""
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "", text).strip()


def _blocks(title: str, markdown: str, key_points: list[str]) -> Iterator[_Block]:
    body = _clean(markdown)
    for points in (key_points, [" ".join(point.split()) for point in key_points]):
        outline = "\n".join(f"- {point}" for point in points)
        if outline and (body == outline or body.endswith("\n" + outline)):
            body = body.removesuffix(outline).rstrip()
            break

    lines = list(note_blocks(body))
    # Prefer the lecture topic to a recorder's machine-generated filename.
    first = lines[0] if lines else None
    if isinstance(first, str) and first.startswith("# ") and not pipe_line(first):
        title = first[2:].strip()
        lines = lines[1:]
    yield _Block("Title", _clean(title) or "Конспект лекции")
    number = 0
    for line in lines:
        if isinstance(line, NoteTable):
            number = 0
            yield _Block("Table", "", table=line)
            continue
        if pipe_line(line):
            number = 0
            yield _Block("Normal", line)
            continue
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


def _pdf_text(text: str) -> str:
    result = []
    for kind, value in inline_runs(text):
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


def _column_shares(table: NoteTable) -> list[float]:
    """Reserve space for every column and give the rest to longer explanations."""
    weights = [
        max(8, min(44, max(len(cell) for cell in column)))
        for column in zip(*table.rows, strict=True)
    ]
    total = sum(weights)
    return [0.6 / len(weights) + 0.4 * weight / total for weight in weights]


def _pdf_table(table: NoteTable, width: float) -> LongTable:
    columns = len(table.alignments)
    widths = [width * share for share in _column_shares(table)]
    align: dict[str, Literal[0, 1, 2]] = {"left": TA_LEFT, "center": TA_CENTER, "right": TA_RIGHT}
    size = 9.5 if columns <= 6 else 8
    rows = []
    for index, row in enumerate(table.rows):
        cells = []
        for value, alignment in zip(row, table.alignments, strict=True):
            style = ParagraphStyle(
                "Cell",
                fontName="DejaVuSans-Bold" if index == 0 else "DejaVuSans",
                fontSize=size,
                leading=size + 3,
                textColor=HexColor("#" + _INK),
                alignment=align[alignment],
                splitLongWords=True,
                allowOrphans=1,
                allowWidows=1,
            )
            cells.append(Paragraph(_pdf_text(value), style))
        rows.append(cells)
    # A huge repeated heading can leave no room for even one data row on a new page.
    # Allow such headings to span pages once instead of causing a layout error.
    repeat = all(
        cell.wrap(col_width - 8, A4[1])[1] < A4[1] / 3
        for cell, col_width in zip(rows[0], widths, strict=True)
    )
    return LongTable(
        rows,
        colWidths=widths,
        repeatRows=int(repeat),
        splitInRow=1,
        spaceAfter=10,
        style=TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), HexColor("#" + _HEADER_FILL)),
                ("GRID", (0, 0), (-1, -1), 0.5, HexColor("#" + _GRID)),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        ),
    )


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
    story: list[Flowable] = []
    for block in blocks:
        if block.table is not None:
            # SimpleDocTemplate gives its frame six points of padding on either side.
            story.append(_pdf_table(block.table, doc.width - 12))
        else:
            story.append(
                Paragraph(_pdf_text(block.text), styles[block.style], bulletText=block.marker)
            )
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


def _word_runs(
    paragraph: WordParagraph, text: str, *, header: bool = False, size: float | None = None
) -> None:
    for kind, value in inline_runs(text):
        run = paragraph.add_run(value)
        if header or kind == "bold":
            run.bold = True
        if size is not None:
            run.font.size = Pt(size)
        if kind == "highlight":
            run.font.highlight_color = WD_COLOR_INDEX.YELLOW
        elif kind == "code":
            run.font.name = "Consolas"
            run.font.color.rgb = RGBColor.from_string(_ACCENT)


def _word_table(doc: WordDocument, source: NoteTable) -> None:
    columns = len(source.alignments)
    table = doc.add_table(rows=len(source.rows), cols=columns)
    table.autofit = False
    widths = [Mm(166 * share) for share in _column_shares(source)]
    for column, width in zip(table.columns, widths, strict=True):
        column.width = width
    borders = OxmlElement("w:tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        edge = OxmlElement("w:" + side)
        edge.set(qn("w:val"), "single")
        edge.set(qn("w:sz"), "4")
        edge.set(qn("w:color"), _GRID)
        borders.append(edge)
    table._tbl.tblPr.insert_element_before(borders, "w:tblLayout", "w:tblLook")
    align = {
        "left": WD_ALIGN_PARAGRAPH.LEFT,
        "center": WD_ALIGN_PARAGRAPH.CENTER,
        "right": WD_ALIGN_PARAGRAPH.RIGHT,
    }
    repeat = max(map(len, source.rows[0])) * columns <= 1024
    for index, (row, values) in enumerate(zip(table.rows, source.rows, strict=True)):
        if index == 0 and repeat:
            row._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
        for cell, value, alignment, width in zip(
            row.cells, values, source.alignments, widths, strict=True
        ):
            cell.width = width
            if index == 0:
                shade = OxmlElement("w:shd")
                shade.set(qn("w:fill"), _HEADER_FILL)
                cell._tc.get_or_add_tcPr().append(shade)
            paragraph = cell.paragraphs[0]
            paragraph.alignment = align[alignment]
            spacing = paragraph.paragraph_format
            spacing.space_before = spacing.space_after = Pt(4)
            spacing.keep_with_next = index == 0 and repeat
            spacing.widow_control = False
            _word_runs(paragraph, value, header=index == 0, size=10 if columns <= 6 else 8)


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
        if block.table is not None:
            _word_table(doc, block.table)
            continue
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
        _word_runs(paragraph, block.text)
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
