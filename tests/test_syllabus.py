import httpx
import pytest

from darkspace import server
from tests.test_documents import make_docx, make_pdf

pytestmark = pytest.mark.anyio

LE = "/d2l/api/le/1.90/10"

TOC = {
    "Modules": [
        {
            "ModuleId": 1,
            "Title": "Start Here",
            "Topics": [
                {"TopicId": 20, "Title": "Syllabus Quiz", "TypeIdentifier": "Link"},
                {
                    "TopicId": 21,
                    "Title": "Course Syllabus",
                    "TypeIdentifier": "File",
                    "Url": "/content/enforced/10-CS180/syllabus.pdf",
                },
            ],
            "Modules": [
                {
                    "ModuleId": 2,
                    "Title": "Course Information",
                    "Topics": [{"TopicId": 22, "Title": "Schedule", "TypeIdentifier": "File"}],
                }
            ],
        },
        {"ModuleId": 3, "Title": "Week 1", "Topics": [{"TopicId": 23, "Title": "Lecture 1"}]},
    ]
}


def pdf_response(*pages: str) -> httpx.Response:
    return httpx.Response(
        200,
        content=make_pdf(list(pages)),
        headers={
            "content-type": "application/pdf",
            "content-disposition": 'attachment; filename="syllabus.pdf"',
        },
    )


async def test_get_syllabus_reads_best_file_topic(make_client):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"{LE}/content/toc":
            return httpx.Response(200, json=TOC)
        if path == f"{LE}/overview":
            return httpx.Response(404)
        if path == f"{LE}/content/topics/21/file":
            return pdf_response("Grading: exams 40%")
        raise AssertionError(path)

    make_client(handler)
    result = await server.get_syllabus(10)
    assert result["found"] is True
    assert result["source"] == "content"
    assert result["topic_id"] == 21
    assert result["module"] == "Start Here"
    assert result["file_name"] == "syllabus.pdf"
    assert result["text"] == "Grading: exams 40%"
    assert result["url"] == "https://school.brightspace.com/content/enforced/10-CS180/syllabus.pdf"
    assert [c["topic_id"] for c in result["other_candidates"]] == [20, 22]
    assert "next_offset" not in result


async def test_get_syllabus_skips_unreadable_and_uses_overview(make_client):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"{LE}/content/toc":
            return httpx.Response(200, json=TOC)
        if path == f"{LE}/overview":
            return httpx.Response(
                200, json={"Description": {"Text": "Welcome!", "Html": ""}, "HasAttachment": True}
            )
        if path == f"{LE}/content/topics/21/file":
            return httpx.Response(200, content=b"\x89PNG", headers={"content-type": "image/png"})
        if path == f"{LE}/overview/attachment":
            return httpx.Response(200, content=make_docx(), headers={"content-type": "x/y"})
        raise AssertionError(path)

    make_client(handler)
    result = await server.get_syllabus(10)
    assert result["source"] == "overview"
    assert result["overview"] == "Welcome!"
    assert result["text"].startswith("# CS 180 Syllabus")
    assert result["skipped"][0]["title"] == "Course Syllabus"
    assert "topic_id" not in result


async def test_get_syllabus_not_found(make_client):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"{LE}/content/toc":
            return httpx.Response(200, json={"Modules": TOC["Modules"][1:]})
        return httpx.Response(403 if request.url.path.endswith("/overview") else 200, json={})

    make_client(handler)
    result = await server.get_syllabus(10)
    assert result["found"] is False
    assert "get_course_content" in result["note"]


async def test_read_topic_pages_long_text(make_client):
    text = "\n".join(f"line {n:04d}" for n in range(300))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"{LE}/content/topics/5":
            return httpx.Response(200, json={"Id": 5, "Title": "Notes", "TopicType": 1})
        assert request.url.path == f"{LE}/content/topics/5/file"
        return httpx.Response(200, text=text, headers={"content-type": "text/plain"})

    make_client(handler)
    first = await server.read_topic(10, 5, max_chars=1000)
    assert first["text"] == text[:1000]
    assert first["total_chars"] == len(text)
    second = await server.read_topic(10, 5, offset=first["next_offset"], max_chars=5000)
    assert first["text"] + second["text"] == text
    assert "next_offset" not in second


async def test_read_topic_link(make_client):
    make_client(
        lambda r: httpx.Response(
            200, json={"Id": 6, "Title": "Video", "TopicType": 3, "Url": "https://youtu.be/x"}
        )
    )
    result = await server.read_topic(10, 6)
    assert result["url"] == "https://youtu.be/x"
    assert "link" in result["note"]
    assert "text" not in result


async def test_fetch_refuses_large_file(make_client):
    bs = make_client(lambda r: httpx.Response(200, content=b"x" * 2048))
    with pytest.raises(server.BrightspaceError, match="larger than"):
        await bs.fetch(f"{LE}/content/topics/5/file", max_bytes=1024)
