"""Resolve chat-scoped attachments and read bounded previews from local files."""
import hashlib
import io
import re
import zipfile
from pathlib import Path


def digest(path, algorithm="sha256"):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, algorithm).hexdigest()


def local_files(index, title, size, md5):
    matches = index.get(title, [])
    if size.isdigit():
        matches = [p for p in matches if Path(p).stat().st_size == int(size)]
    if re.fullmatch("[a-fA-F0-9]{32}", md5):
        matches = [p for p in matches if digest(Path(p), "md5") == md5.lower()]
    return matches


def archived_path(cfg, row):
    media = (cfg["archive"] / "media").resolve()
    path = cfg["archive"] / row["rel_path"]
    if (media.parent != cfg["archive"] or path.is_symlink() or media not in path.resolve().parents
            or not path.is_file() or digest(path) != row["sha256"]):
        raise ValueError("Missing or invalid archived attachment")
    return path


def document_lines(path):
    suffix = path.suffix.lower()
    if path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("File too large for a preview")
    if suffix in (".docx", ".pptx", ".xlsx"):
        with zipfile.ZipFile(path) as z:
            if sum(f.file_size for f in z.infolist()) > 128 * 1024 * 1024:
                raise ValueError("Expanded document exceeds the preview limit")
    if suffix == ".pdf":
        from pypdf import PdfReader
        document = PdfReader(path)
        for n, page in enumerate(document.pages, 1):
            yield f"[page {n}] " + (page.extract_text() or "[no text layer]")
    elif suffix == ".docx":
        from docx import Document
        doc = Document(path)
        for paragraph in doc.paragraphs:
            yield paragraph.text
        for table in doc.tables:
            for row in table.rows:
                yield " | ".join(c.text for c in row.cells)
    elif suffix == ".pptx":
        from pptx import Presentation
        for n, slide in enumerate(Presentation(path).slides, 1):
            yield f"[slide {n}]"
            for shape in slide.shapes:
                if shape.has_text_frame:
                    yield shape.text
                if shape.has_table:
                    for row in shape.table.rows:
                        yield " | ".join(c.text for c in row.cells)
    elif suffix == ".xlsx":
        from openpyxl import load_workbook
        book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
        try:
            for sheet in book:
                yield f"[sheet {sheet.title}]"
                for row in sheet.values:
                    yield " | ".join("" if c is None else str(c) for c in row)
        finally:
            book.close()
    elif suffix in (".md", ".txt", ".csv", ".json"):
        with path.open(encoding="utf-8-sig", errors="replace") as handle:
            yield from (line.rstrip("\n") for line in handle)
    else:
        raise ValueError("No text preview for this file type")


def preview(path, offset=0):
    if offset < 0:
        raise ValueError("offset must be nonnegative")
    text = ""
    for line in document_lines(path):
        text += line + "\n"
        if len(text) > offset + 48000:
            break
    return {"text": text[offset:offset+48000], "truncated": len(text) > offset + 48000}


def picture(path):
    from PIL import Image, ImageOps
    from fastmcp.utilities.types import Image as MCPImage
    with Image.open(path) as image:
        image = ImageOps.exif_transpose(image)
        if image.convert("L").getextrema() == (255, 255):
            raise ValueError("White frame detected. Check the local media decoder")
        if image.format in ("PNG", "JPEG") and path.stat().st_size <= 1800000:
            return MCPImage(data=path.read_bytes(), format=image.format.lower())
        image.thumbnail((2000, 2000))
        out = io.BytesIO()
        image.convert("RGB").save(out, "JPEG", quality=88)
        return MCPImage(data=out.getvalue(), format="jpeg")
