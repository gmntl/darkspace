import io
import zipfile

import pytest

from darkspace.documents import UnsupportedDocument, html_to_text, to_text

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"


def make_pdf(pages: list[str]) -> bytes:
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [%s] /Count %d >>"
        % (b" ".join(b"%d 0 R" % (4 + 2 * i) for i in range(len(pages))), len(pages)),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, text in enumerate(pages):
        stream = b"BT /F1 12 Tf 72 720 Td (%s) Tj ET" % text.encode()
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % (5 + 2 * i)
        )
        objects.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
    out = b"%PDF-1.4\n"
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, obj)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return out


def make_zip(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def make_docx() -> bytes:
    body = f"""<w:document xmlns:w="{W_NS}"><w:body>
      <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>CS 180 Syllabus</w:t></w:r></w:p>
      <w:p><w:r><w:t xml:space="preserve">Office hours: </w:t></w:r>
        <w:r><w:t>Mon 2pm</w:t></w:r></w:p>
      <w:p><w:pPr><w:numPr/></w:pPr><w:r><w:t>Bring a laptop</w:t></w:r></w:p>
      <w:tbl>
        <w:tr><w:tc><w:p><w:r><w:t>Exams</w:t></w:r></w:p></w:tc>
              <w:tc><w:p><w:r><w:t>40%</w:t></w:r></w:p></w:tc></w:tr>
      </w:tbl>
    </w:body></w:document>"""
    return make_zip({"word/document.xml": body})


def make_pptx() -> bytes:
    def slide(*lines: str) -> str:
        paragraphs = "".join(f"<a:p><a:r><a:t>{line}</a:t></a:r></a:p>" for line in lines)
        return f'<p:sld xmlns:p="urn:p" xmlns:a="{A_NS}"><a:txBody>{paragraphs}</a:txBody></p:sld>'

    return make_zip(
        {
            "ppt/slides/slide10.xml": slide("Last"),
            "ppt/slides/slide2.xml": slide("Second"),
            "ppt/slides/slide1.xml": slide("Title", "Subtitle"),
        }
    )


def test_html_tables_headings_and_scripts():
    html = """<html><head><title>x</title><style>p{}</style></head><body>
      <h2>Grading</h2><table><tr><th>Item</th><th>Weight</th></tr>
      <tr><td>Exams</td><td>40%</td></tr></table><script>alert(1)</script></body></html>"""
    assert html_to_text(html) == "## Grading\nItem | Weight\nExams | 40%"


def test_pdf():
    text = to_text(make_pdf(["Late work policy", "Final exam"]), "application/pdf")
    assert text == "[Page 1]\nLate work policy\n\n[Page 2]\nFinal exam"


def test_pdf_detected_from_bytes():
    assert to_text(make_pdf(["Hello"]), "application/octet-stream", "file") == "Hello"


def test_docx():
    text = to_text(make_docx(), "", "syllabus.docx")
    assert text == "# CS 180 Syllabus\nOffice hours: Mon 2pm\n- Bring a laptop\nExams | 40%"


def test_pptx_slides_in_order():
    text = to_text(make_pptx(), "", "deck.pptx")
    assert text == "[Slide 1]\nTitle\nSubtitle\n\n[Slide 2]\nSecond\n\n[Slide 3]\nLast"


def test_plain_text_charset():
    assert to_text("café".encode("latin-1"), "text/plain; charset=latin-1") == "café"


def test_unsupported():
    with pytest.raises(UnsupportedDocument):
        to_text(b"\x89PNG", "image/png", "a.png")
    with pytest.raises(UnsupportedDocument):
        to_text(b"not a zip", "", "a.docx")
