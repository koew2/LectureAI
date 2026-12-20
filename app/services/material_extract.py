"""Local extraction for study materials. Complex decoders run in a bounded child process."""

import os
import re
import subprocess
import sys
import time
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path
from xml.etree.ElementTree import Element
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

DOCUMENT_EXTENSIONS = frozenset({".txt", ".pdf", ".docx", ".pptx"})
PHOTO_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
MAX_DOCUMENT_BYTES = 20 * 1024**2
MAX_PHOTO_BYTES = 12 * 1024**2
MAX_TEXT_CHARS = 300_000
MAX_PAGES = 300
MAX_PIXELS = 24_000_000
_TOO_LONG = "В материале больше 300 000 символов. Разделите его на части."
_DAMAGED = "Не удалось прочитать документ. Проверьте формат и сохраните файл заново."
_BAD_PHOTO = "Не удалось открыть фото. Загрузите исправное изображение JPEG, PNG или WebP."
_UNREADABLE = "Не удалось распознать текст. Попробуйте более чёткий снимок без бликов."
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f-\x9f\ud800-\udfff\ufffe\uffff]")


class MaterialError(ValueError):
    """Only fixed, user-facing messages may cross the worker boundary."""


def _validate_size(data: bytes, *, photo: bool) -> None:
    if not data:
        raise MaterialError("Файл пуст.")
    if len(data) > (MAX_PHOTO_BYTES if photo else MAX_DOCUMENT_BYTES):
        raise MaterialError("Фото больше 12 МиБ." if photo else "Документ больше 20 МиБ.")


def _decoder_env() -> dict[str, str]:
    # Neither the document decoders nor OCR need database or AI credentials.
    keys = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "LANG", "LC_ALL", "TESSDATA_PREFIX")
    return {key: os.environ[key] for key in keys if key in os.environ}


def _decode(data: bytes, kind: str) -> bytes:
    # No user-supplied paths or arguments. Passing the script path also works in a
    # checkout without installing the application itself into site-packages.
    try:
        result = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve()), kind],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
            env=_decoder_env(),
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise MaterialError("Обработка заняла слишком много времени. Уменьшите файл.") from None
    except OSError:
        raise MaterialError("Сервис чтения файлов временно недоступен.") from None
    if result.returncode == 2 and 0 < len(result.stdout) < 1024:
        raise MaterialError(result.stdout.decode("utf-8"))
    if result.returncode != 0:
        raise MaterialError(_BAD_PHOTO if kind == "photo" else _DAMAGED)
    return result.stdout


def normalize_photo(data: bytes) -> bytes:
    """Return one oriented, metadata-free JPEG, including for a photo tied to audio."""
    _validate_size(data, photo=True)
    return _decode(data, "photo")


def extract_photo_text(data: bytes) -> str:
    """Run local OCR over the output of normalize_photo, without a temporary file."""
    _validate_size(data, photo=True)
    if not data.startswith(b"\xff\xd8\xff") or not data.endswith(b"\xff\xd9"):
        raise MaterialError(_BAD_PHOTO)
    # Automatic page layout ignores many diagram strokes and notebook rules.
    # Very short labels sometimes need single-block mode, within the same budget.
    deadline = time.monotonic() + 30
    try:
        for mode in ("3", "6"):
            result = subprocess.run(
                ["tesseract", "stdin", "stdout", "-l", "rus+eng", "--psm", mode],
                input=data,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=max(0.0, deadline - time.monotonic()),
                env={**_decoder_env(), "OMP_THREAD_LIMIT": "1"},
                check=False,
            )
            if result.returncode:
                raise MaterialError("Сервис распознавания фото временно недоступен.")
            text = result.stdout.decode("utf-8", errors="replace")
            if any(char.isalnum() for char in text):
                return _checked_text(text, _UNREADABLE)
    except FileNotFoundError:
        raise MaterialError("На сервере не установлен Tesseract для распознавания фото.") from None
    except subprocess.TimeoutExpired:
        raise MaterialError("Распознавание заняло слишком много времени. Уменьшите фото.") from None
    except OSError:
        raise MaterialError("Не удалось запустить распознавание фото. Повторите позже.") from None
    raise MaterialError(_UNREADABLE)


def extract_material(path: Path) -> str:
    """Read a private, server-named upload and preserve page/slide markers in the text."""
    extension = path.suffix.lower()
    photo = extension in PHOTO_EXTENSIONS
    if not photo and extension not in DOCUMENT_EXTENSIONS:
        raise MaterialError("Поддерживаются PDF, DOCX, PPTX, TXT, JPEG, PNG и WebP.")
    try:
        with path.open("rb") as stream:
            data = stream.read((MAX_PHOTO_BYTES if photo else MAX_DOCUMENT_BYTES) + 1)
    except OSError:
        raise MaterialError("Не удалось прочитать файл. Повторите загрузку.") from None
    if photo:
        return extract_photo_text(normalize_photo(data))
    _validate_size(data, photo=False)
    if extension == ".txt":
        return _plain_text(data)
    return _decode(data, extension).decode("utf-8")


def _checked_text(value: str, empty_error: str = "В документе нет текста.") -> str:
    if len(value) > MAX_TEXT_CHARS:
        raise MaterialError(_TOO_LONG)
    text = _CONTROL.sub("", value).replace("\r\n", "\n").replace("\r", "\n").strip()
    if not any(char.isalnum() for char in text):
        raise MaterialError(empty_error)
    return text


def _plain_text(data: bytes) -> str:
    if len(data) > 4 * MAX_TEXT_CHARS + 4:
        raise MaterialError(_TOO_LONG)
    if data.startswith((b"%PDF-", b"PK\x03\x04", b"{\\rtf", b"\xff\xd8\xff", b"\x89PNG")):
        raise MaterialError("Формат файла не соответствует TXT.")
    encodings: tuple[str, ...]
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ("utf-16",)
    elif data.startswith(b"\xef\xbb\xbf"):
        encodings = ("utf-8-sig",)
    else:
        encodings = ("utf-8", "cp1251")
    for encoding in encodings:
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if _CONTROL.search(text):
            break
        return _checked_text(text)
    raise MaterialError("Проверьте кодировку TXT. Сохраните текст в UTF-8.")


def _numbered(pages: Iterator[str], label: str, empty_error: str) -> str:
    sections = []
    length = 0
    for index, value in enumerate(pages, 1):
        if index > MAX_PAGES:
            raise MaterialError("В документе больше 300 страниц или слайдов.")
        if not any(char.isalnum() for char in value):
            continue
        section = f"{label} {index}\n{value.strip()}"
        length += len(section)
        if length > MAX_TEXT_CHARS:
            raise MaterialError(_TOO_LONG)
        sections.append(section)
    return _checked_text("\n\n".join(sections), empty_error)


def _pdf(data: bytes) -> str:
    from pypdf import PdfReader

    if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-1024:]:
        raise MaterialError(_DAMAGED)
    reader = PdfReader(BytesIO(data))
    if reader.is_encrypted:
        raise MaterialError("PDF защищён паролем. Загрузите копию без пароля.")
    if len(reader.pages) > MAX_PAGES:
        raise MaterialError("В PDF больше 300 страниц. Разделите его на части.")
    return _numbered(
        (page.extract_text() for page in reader.pages),
        "Страница",
        "В PDF нет текста. Загрузите отсканированную страницу как фото.",
    )


def _part(archive: ZipFile, name: str, root: str) -> Element:
    from defusedxml.ElementTree import fromstring

    if archive.getinfo(name).file_size > 12 * 1024**2:
        raise MaterialError("Слишком большой раздел документа. Разделите его на части.")
    element = fromstring(archive.read(name), forbid_dtd=True)
    if element.tag.rsplit("}", 1)[-1] != root:
        raise MaterialError(_DAMAGED)
    return element


def _paragraphs(root: Element) -> str:
    # WordprocessingML, DrawingML and Office Math all use text runs. Concatenate
    # runs without artificial spaces, preserving paragraph, table and line breaks.
    parts = []
    for element in root.iter():
        name = element.tag.rsplit("}", 1)[-1]
        if name == "t" and element.text:
            parts.append(element.text)
        elif name in {"p", "br", "cr"}:
            parts.append("\n")
        elif name == "tab":
            parts.append("\t")
    return "".join(parts)


def _slides(archive: ZipFile) -> Iterator[str]:
    # The visible order is given by the presentation, not the slide filenames.
    presentation = _part(archive, "ppt/presentation.xml", "presentation")
    relations = _part(archive, "ppt/_rels/presentation.xml.rels", "Relationships")
    targets = {
        rel.attrib["Id"]: rel.attrib["Target"]
        for rel in relations
        if rel.get("Type", "").endswith("/slide") and rel.get("TargetMode") != "External"
    }
    for slide in presentation.findall("./{*}sldIdLst/{*}sldId"):
        rel_id = next((v for k, v in slide.attrib.items() if k.endswith("}id")), "")
        target = targets.get(rel_id, "").removeprefix("/ppt/")
        if not re.fullmatch(r"slides/slide[0-9]+\.xml", target):
            raise MaterialError(_DAMAGED)
        yield _paragraphs(_part(archive, f"ppt/{target}", "sld"))


def _office(data: bytes, extension: str) -> str:
    with ZipFile(BytesIO(data)) as archive:
        entries = archive.infolist()
        # Never extract to disk, read macros, resolve external references or open embedded media.
        if (
            len(entries) > 4096
            or sum(entry.file_size for entry in entries) > 96 * 1024**2
            or len(set(archive.namelist())) != len(entries)
            or any(
                item.flag_bits & 1 or item.compress_type not in {ZIP_STORED, ZIP_DEFLATED}
                for item in entries
            )
        ):
            raise MaterialError("Документ слишком сложный или защищён паролем.")
        if extension == ".docx":
            document = _part(archive, "word/document.xml", "document")
            body = document.find("./{*}body")
            if body is None:
                raise MaterialError(_DAMAGED)
            return _checked_text(_paragraphs(body))
        return _numbered(_slides(archive), "Слайд", "В презентации нет текста.")


def _jpeg(data: bytes) -> bytes:
    from PIL import Image, ImageOps

    # This process handles a single image. Let codecs that preflight dimensions
    # (notably WebP) reject huge frames before allocating their canvases.
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as source:
        if source.width * source.height > MAX_PIXELS or max(source.size) > 12_000:
            raise MaterialError("Уменьшите фото до 24 мегапикселей и 12 000 пикселей по стороне.")
        if getattr(source, "is_animated", False):
            raise MaterialError("Загрузите один снимок без анимации.")
        source.thumbnail((3200, 3200), Image.Resampling.LANCZOS)
        ImageOps.exif_transpose(source, in_place=True)
        # Paste only pixels, never EXIF/GPS, XMP, custom ICC profiles or trailing bytes.
        image = Image.new("RGB", source.size, "white")
        if source.has_transparency_data:
            rgba = source.convert("RGBA")
            image.paste(rgba, mask=rgba.getchannel("A"))
        else:
            image.paste(source.convert("RGB"))
        output = BytesIO()
        image.save(output, "JPEG", quality=90)
        jpeg = output.getvalue()
        _validate_size(jpeg, photo=True)
        return jpeg


def _decoder_main(kind: str) -> int:
    if sys.platform == "linux":
        import resource

        # Apply these limits only in the short-lived child, never to Celery or FastAPI.
        memory = 512 * 1024**2
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
        resource.setrlimit(resource.RLIMIT_CPU, (25, 25))
    try:
        data = sys.stdin.buffer.read(MAX_DOCUMENT_BYTES + 1)
        _validate_size(data, photo=kind == "photo")
        if kind == "photo":
            result = _jpeg(data)
        elif kind == ".pdf":
            result = _pdf(data).encode("utf-8")
        elif kind in {".docx", ".pptx"}:
            result = _office(data, kind).encode("utf-8")
        else:
            return 1
    except MaterialError as exc:
        sys.stdout.buffer.write(str(exc).encode("utf-8"))
        return 2
    except Exception:
        # No library diagnostics, filenames or source text in public errors.
        return 1
    sys.stdout.buffer.write(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(_decoder_main(sys.argv[1]))
