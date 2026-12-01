"""Plain text from the files that Brightspace serves."""

from __future__ import annotations

import io
import re
import zipfile
from html.parser import HTMLParser
from pathlib import PurePosixPath
from xml.etree import ElementTree

MAX_XML_BYTES = 50 * 1024 * 1024

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"

TEXT_EXTENSIONS = {".txt", ".md", ".csv", ".json", ".xml", ".ics", ".rtf"}
HTML_EXTENSIONS = {".html", ".htm", ".xhtml"}


class UnsupportedDocument(ValueError):
    pass


class _TextExtractor(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "ul", "ol", "table", "section", "article", "blockquote"}
    HEADING = {f"h{n}": "#" * n + " " for n in range(1, 7)}
    SKIP = {"script", "style", "title", "noscript", "template"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.skip = 0
        self.first_cell = True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.HEADING:
            self.parts.append("\n" + self.HEADING[tag])
        elif tag in self.BLOCK:
            self.parts.append("\n")
            if tag == "li":
                self.parts.append("- ")
            if tag == "tr":
                self.first_cell = True
        elif tag in ("td", "th"):
            if not self.first_cell:
                self.parts.append(" | ")
            self.first_cell = False

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in self.HEADING:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.parts.append(" ".join(data.split()) if data.strip() else " ")


def _clean_lines(text: str) -> str:
    lines = (re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    return _clean_lines("".join(parser.parts))


def _tidy_pdf_page(text: str) -> str:
    lines = [re.sub(r"[ \t]{2,}", " ", line).strip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def pdf_to_text(data: bytes) -> str:
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    try:
        reader = PdfReader(io.BytesIO(data))
        pages = [_tidy_pdf_page(page.extract_text() or "") for page in reader.pages]
    except (PyPdfError, ValueError, KeyError) as exc:
        raise UnsupportedDocument(f"Cannot read the PDF: {exc}") from exc
    if len(pages) == 1:
        return pages[0]
    return "\n\n".join(f"[Page {n}]\n{text}" for n, text in enumerate(pages, 1) if text)


def _read_xml(archive: zipfile.ZipFile, name: str) -> ElementTree.Element:
    if archive.getinfo(name).file_size > MAX_XML_BYTES:
        raise UnsupportedDocument(f"{name} is too large.")
    return ElementTree.fromstring(archive.read(name))


def _docx_paragraph(p: ElementTree.Element) -> str:
    parts = []
    for el in p.iter():
        if el.tag == W + "t":
            parts.append(el.text or "")
        elif el.tag == W + "tab":
            parts.append("\t")
        elif el.tag in (W + "br", W + "cr"):
            parts.append("\n")
    text = "".join(parts)
    style = p.find(f"{W}pPr/{W}pStyle")
    level = re.fullmatch(r"Heading(\d)", style.get(W + "val", "")) if style is not None else None
    if level and text.strip():
        return "#" * int(level[1]) + " " + text
    if p.find(f"{W}pPr/{W}numPr") is not None and text.strip():
        return "- " + text
    return text


def _docx_block(el: ElementTree.Element, lines: list[str]) -> None:
    if el.tag == W + "p":
        lines.append(_docx_paragraph(el))
    elif el.tag == W + "tbl":
        for row in el.findall(W + "tr"):
            cells = [
                " ".join(_docx_paragraph(p) for p in cell.iter(W + "p")).strip()
                for cell in row.findall(W + "tc")
            ]
            lines.append(" | ".join(cells))
    elif el.tag == W + "sdt":
        for child in el.find(W + "sdtContent") or []:
            _docx_block(child, lines)


def docx_to_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        root = _read_xml(archive, "word/document.xml")
    body = root.find(W + "body")
    lines: list[str] = []
    for el in body if body is not None else []:
        _docx_block(el, lines)
    return _clean_lines("\n".join(lines))


def pptx_to_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        slides = sorted(
            (n for n in archive.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
            key=lambda n: int(re.sub(r"\D", "", n)),
        )
        sections = []
        for number, name in enumerate(slides, 1):
            root = _read_xml(archive, name)
            paragraphs = (
                "".join(t.text or "" for t in p.iter(A + "t")) for p in root.iter(A + "p")
            )
            text = _clean_lines("\n".join(paragraphs))
            if text:
                sections.append(f"[Slide {number}]\n{text}")
    return "\n\n".join(sections)


def _decode(data: bytes, content_type: str) -> str:
    charset = re.search(r"charset=([\w-]+)", content_type)
    try:
        return data.decode(charset[1] if charset else "utf-8-sig", errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


def _kind(data: bytes, content_type: str, filename: str) -> str | None:
    mime = content_type.split(";")[0].strip().lower()
    ext = PurePosixPath(filename.lower()).suffix
    if mime == "application/pdf" or ext == ".pdf" or data.startswith(b"%PDF-"):
        return "pdf"
    if mime in ("text/html", "application/xhtml+xml") or ext in HTML_EXTENSIONS:
        return "html"
    if "wordprocessingml" in mime or ext == ".docx":
        return "docx"
    if "presentationml" in mime or ext == ".pptx":
        return "pptx"
    if mime.startswith("text/") or mime == "application/json" or ext in TEXT_EXTENSIONS:
        return "text"
    if data.startswith(b"PK"):
        return _office_kind(data)
    return None


def _office_kind(data: bytes) -> str | None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
    except zipfile.BadZipFile:
        return None
    if "word/document.xml" in names:
        return "docx"
    if any(n.startswith("ppt/slides/") for n in names):
        return "pptx"
    return None


def to_text(data: bytes, content_type: str = "", filename: str = "") -> str:
    """Return the text of an HTML, PDF, Word, PowerPoint or plain text file."""
    kind = _kind(data, content_type, filename)
    try:
        if kind == "pdf":
            return pdf_to_text(data)
        if kind == "html":
            return html_to_text(_decode(data, content_type))
        if kind == "docx":
            return docx_to_text(data)
        if kind == "pptx":
            return pptx_to_text(data)
        if kind == "text":
            return _decode(data, content_type).strip()
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError) as exc:
        raise UnsupportedDocument(f"Cannot read the {kind} file: {exc}") from exc
    raise UnsupportedDocument(
        f"Cannot read this file type ({content_type or 'unknown'}, {filename or 'no name'})."
    )
