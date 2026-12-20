"""Use real document/image decoders. Only the Tesseract executable is stubbed here."""

import subprocess
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from docx import Document
from PIL import Image
from pypdf import PdfWriter

from app.services import material_extract as material
from app.services.exports import export_summary
from app.services.material_extract import (
    MaterialError,
    extract_material,
    extract_photo_text,
    normalize_photo,
)


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-8", "utf-16", "cp1251"])
def test_txt_preserves_cyrillic_and_line_breaks(tmp_path: Path, encoding: str) -> None:
    file = tmp_path / "Поиск.TXT"
    file.write_bytes("Двоичный поиск\r\nЕсли x < 3, идём влево.".encode(encoding))
    assert extract_material(file) == "Двоичный поиск\nЕсли x < 3, идём влево."


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("bad.txt", b"\x00binary"),
        ("bad.txt", b"PK\x03\x04archive"),
        ("bad.txt", b" \t\r\n"),
        ("empty.docx", b""),
        ("bad.docx", b"plain"),
        ("bad.pptx", b"plain"),
        ("bad.pdf", b"%PDF-1.6\nshort"),
        ("bad.png", b"%PDF-1.6\nshort"),
        ("bad.jpg", b"<svg></svg>"),
        ("unsupported.rtf", b"plain"),
    ],
)
def test_damaged_and_empty_inputs_have_safe_errors(tmp_path: Path, name: str, data: bytes) -> None:
    file = tmp_path / name
    file.write_bytes(data)
    with pytest.raises(MaterialError) as error:
        extract_material(file)
    assert name not in str(error.value)
    assert any("а" <= c <= "я" for c in str(error.value))


def test_size_and_text_limits_precede_expensive_processing(tmp_path: Path) -> None:
    file = tmp_path / "long.txt"
    file.write_bytes(b"a" * (material.MAX_TEXT_CHARS + 1))
    with pytest.raises(MaterialError, match="символов"):
        extract_material(file)
    for extension, maximum in (
        ("jpeg", material.MAX_PHOTO_BYTES),
        ("pdf", material.MAX_DOCUMENT_BYTES),
    ):
        large = tmp_path / f"large.{extension}"
        with large.open("wb") as stream:
            stream.truncate(maximum + 1)
        with pytest.raises(MaterialError, match="МиБ"):
            extract_material(large)


def test_multipage_pdf_keeps_the_last_paragraph(tmp_path: Path) -> None:
    file = tmp_path / "Климат.pdf"
    body = "# Как меняется климат\n" + ("Температура растёт.\n" * 70) + "Заключение."
    file.write_bytes(export_summary("Климат", body, [], "pdf"))
    text = extract_material(file)
    assert "Страница 1" in text and "Страница 2" in text
    assert text.count("Температура растёт.") == 70
    assert text.index("Страница 2") < text.index("Заключение.")


@pytest.mark.parametrize(
    ("count", "encrypted", "message"),
    [(1, False, "нет текста"), (301, False, "300 страниц"), (1, True, "паролем")],
)
def test_pdf_without_usable_text(tmp_path: Path, count: int, encrypted: bool, message: str) -> None:
    file = tmp_path / "document.pdf"
    writer = PdfWriter()
    for _ in range(count):
        writer.add_blank_page(80, 80)
    if encrypted:
        writer.encrypt("sample")
    writer.write(file)
    with pytest.raises(MaterialError, match=message):
        extract_material(file)


def test_docx_includes_table_and_formatting_runs(tmp_path: Path) -> None:
    file = tmp_path / "Физика.docx"
    doc = Document()
    paragraph = doc.add_paragraph("Скор")
    paragraph.add_run("ость").bold = True
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Путь"
    table.cell(0, 1).text = "300 метров"
    doc.add_paragraph("Время\t60 секунд")
    doc.save(file)
    text = extract_material(file)
    assert text == "Скорость\nПуть\n300 метров\nВремя\t60 секунд"


def test_presentation_follows_reordered_slides_and_keeps_numbering(tmp_path: Path) -> None:
    file = tmp_path / "Круговорот.pptx"
    with ZipFile(file, "w", ZIP_DEFLATED) as archive:
        archive.writestr(
            "ppt/presentation.xml",
            '<p:presentation xmlns:p="urn:p" xmlns:r="urn:r"><p:sldIdLst>'
            '<p:sldId r:id="r3"/><p:sldId r:id="r2"/><p:sldId r:id="r1"/>'
            "</p:sldIdLst></p:presentation>",
        )
        links = ["<Relationships>"]
        for i, text in enumerate(["Осадки", "", "Испарение"], 1):
            links.append(
                f'<Relationship Id="r{i}" Type="urn:r/slide" Target="slides/slide{i}.xml"/>'
            )
            archive.writestr(
                f"ppt/slides/slide{i}.xml",
                f'<sld xmlns:a="urn:a"><a:p><a:r><a:t>{text}</a:t></a:r></a:p></sld>',
            )
        archive.writestr("ppt/_rels/presentation.xml.rels", "".join(links) + "</Relationships>")
    assert extract_material(file) == "Слайд 1\nИспарение\n\nСлайд 3\nОсадки"


def test_office_rejects_doctype_and_large_compressed_xml(tmp_path: Path) -> None:
    for i, xml in enumerate(
        [
            "<!DOCTYPE document><document><body><p><t>Задание</t></p></body></document>",
            "<document><body><t>Вопрос</t>" + " " * (12 * 1024**2) + "</body></document>",
        ]
    ):
        file = tmp_path / f"bad{i}.docx"
        with ZipFile(file, "w", ZIP_DEFLATED) as archive:
            archive.writestr("word/document.xml", xml)
        with pytest.raises(MaterialError):
            extract_material(file)


@pytest.mark.parametrize("image_format", ["JPEG", "PNG", "WEBP"])
def test_normalized_jpeg_drops_private_metadata_and_corrects_rotation(image_format: str) -> None:
    image = Image.new("RGB", (200, 120), "navy")
    info = Image.Exif()
    info[274] = 6
    info[315] = "private-author"
    source = BytesIO()
    image.save(source, image_format, exif=info)
    cleaned = normalize_photo(source.getvalue() + b"private-suffix")
    assert b"private" not in cleaned
    with Image.open(BytesIO(cleaned)) as output:
        assert output.format == "JPEG" and output.size == (120, 200)
        assert not output.getexif()


def test_photo_limits_and_transparency() -> None:
    transparent = BytesIO()
    Image.new("RGBA", (6400, 240), (0, 0, 0, 0)).save(transparent, "PNG")
    with Image.open(BytesIO(normalize_photo(transparent.getvalue()))) as output:
        assert output.size == (3200, 120)
        assert output.getpixel((0, 0)) == (255, 255, 255)
    panoramic = BytesIO()
    Image.new("RGB", (12_001, 50)).save(panoramic, "PNG")
    with pytest.raises(MaterialError, match="пикселей"):
        normalize_photo(panoramic.getvalue())


def test_ocr_uses_normalized_bytes_and_handles_interruption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = BytesIO()
    Image.new("RGB", (50, 50)).save(source, "PNG")
    jpeg = normalize_photo(source.getvalue())
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    run.return_value = subprocess.CompletedProcess([], 0, stdout="Тема 1\n".encode())
    assert extract_photo_text(jpeg) == "Тема 1"
    assert run.call_count == 1
    assert run.call_args.args[0][-2:] == ["--psm", "3"]
    assert run.call_args.args[0][:3] == ["tesseract", "stdin", "stdout"]
    assert "rus+eng" in run.call_args.args[0]
    assert run.call_args.kwargs["input"] == jpeg
    assert "DATABASE_URL" not in run.call_args.kwargs["env"]
    assert "JWT_SECRET" not in run.call_args.kwargs["env"]
    run.return_value.stdout = b"  \n"
    with pytest.raises(MaterialError, match="чёткий снимок"):
        extract_photo_text(jpeg)
    run.reset_mock()
    run.side_effect = [
        subprocess.CompletedProcess([], 0, stdout=b" | --- "),
        subprocess.CompletedProcess([], 0, stdout="Тема 2".encode()),
    ]
    assert extract_photo_text(jpeg) == "Тема 2"
    first, fallback = run.call_args_list
    assert fallback.args[0][-2:] == ["--psm", "6"]
    assert 0 < fallback.kwargs["timeout"] <= first.kwargs["timeout"] <= 30
    run.side_effect = subprocess.TimeoutExpired("tesseract", 30)
    with pytest.raises(MaterialError, match="Уменьшите фото"):
        extract_photo_text(jpeg)
    with pytest.raises(MaterialError, match="много времени"):
        normalize_photo(source.getvalue())
