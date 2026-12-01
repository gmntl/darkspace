import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from darkspace import server
from darkspace.server import html_to_text, rich_text

pytestmark = pytest.mark.anyio


def test_rich_text_falls_back_to_html():
    assert rich_text({"Text": "", "Html": "<p>Hello</p><ul><li>a</li></ul>"}) == "Hello\n- a"
    assert rich_text({"Text": "plain", "Html": "<b>x</b>"}) == "plain"
    assert rich_text(None) is None


def test_html_to_text_collapses_space():
    assert html_to_text("<div>a\n   b</div><br>c") == "a b\nc"


async def test_list_courses(make_client):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/d2l/api/lp/1.50/enrollments/myenrollments/"
        assert request.url.params["orgUnitTypeId"] == "3"
        assert request.url.params["isActive"] == "true"
        return httpx.Response(
            200,
            json={
                "PagingInfo": {"Bookmark": "10", "HasMoreItems": False},
                "Items": [
                    {
                        "OrgUnit": {
                            "Id": 10,
                            "Name": "CS 101",
                            "Code": "CS101",
                            "HomeUrl": "/d2l/home/10",
                        },
                        "Access": {
                            "IsActive": True,
                            "CanAccess": True,
                            "ClasslistRoleName": "Student",
                        },
                    }
                ],
            },
        )

    make_client(handler)
    courses = await server.list_courses()
    assert courses == [
        {
            "course_id": 10,
            "name": "CS 101",
            "code": "CS101",
            "role": "Student",
            "is_active": True,
            "can_access": True,
            "url": "https://school.brightspace.com/d2l/home/10",
        }
    ]


async def test_list_assignments_with_submissions(make_client):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/d2l/api/le/1.90/10/dropbox/folders/":
            return httpx.Response(
                200,
                json=[
                    {
                        "Id": 1,
                        "Name": "HW1",
                        "DueDate": "2026-12-05T04:59:00.000Z",
                        "CustomInstructions": {"Text": "Do it", "Html": ""},
                        "Assessment": {"ScoreDenominator": 10},
                    },
                    {"Id": 2, "Name": "HW0", "DueDate": "2026-11-05T04:59:00.000Z"},
                ],
            )
        if path.endswith("/folders/1/submissions/mysubmissions/"):
            return httpx.Response(200, json=[])
        if path.endswith("/folders/2/submissions/mysubmissions/"):
            return httpx.Response(
                200,
                json=[
                    {
                        "Status": 3,
                        "Feedback": {"Score": 9, "IsGraded": True},
                        "Submissions": [
                            {
                                "SubmissionDate": "2026-11-04T00:00:00.000Z",
                                "Files": [{"FileName": "hw0.pdf"}],
                            }
                        ],
                    }
                ],
            )
        return httpx.Response(404)

    make_client(handler)
    result = await server.list_assignments(10)
    assert [r["name"] for r in result] == ["HW0", "HW1"]
    assert result[0]["submission"] == {
        "status": "published",
        "submission_count": 1,
        "last_submitted": "2026-11-04T00:00:00.000Z",
        "files": ["hw0.pdf"],
        "score": 9,
        "is_graded": True,
    }
    assert result[1]["submission"] == {"status": "unsubmitted"}
    assert result[1]["out_of"] == 10
    assert result[1]["instructions"] == "Do it"


async def test_get_upcoming_uses_active_courses(make_client):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/myenrollments/"):
            return httpx.Response(
                200,
                json={
                    "PagingInfo": {"HasMoreItems": False},
                    "Items": [{"OrgUnit": {"Id": 10}}, {"OrgUnit": {"Id": 11}}],
                },
            )
        assert request.url.path == "/d2l/api/le/1.90/calendar/events/myEvents/"
        assert request.url.params["orgUnitIdsCSV"] == "10,11"
        assert request.url.params["startDateTime"].endswith("Z")
        return httpx.Response(
            200,
            json={
                "Next": None,
                "Objects": [
                    {
                        "Title": "Quiz 2",
                        "OrgUnitId": 11,
                        "StartDateTime": "2026-12-03T00:00:00.000Z",
                        "AssociatedEntity": {
                            "AssociatedEntityType": "D2L.LE.Quizzing.Quiz",
                            "AssociatedEntityId": 5,
                        },
                    },
                    {
                        "Title": "HW1 - Due",
                        "OrgUnitId": 10,
                        "StartDateTime": "2026-12-02T00:00:00.000Z",
                        "AssociatedEntity": {
                            "AssociatedEntityType": "D2L.LE.Dropbox.Dropbox",
                            "AssociatedEntityId": 1,
                        },
                    },
                ],
            },
        )

    make_client(handler)
    events = await server.get_upcoming()
    assert [(e["title"], e["kind"]) for e in events] == [
        ("HW1 - Due", "assignment"),
        ("Quiz 2", "quiz"),
    ]


async def test_api_get_inserts_versions(make_client):
    make_client(lambda r: httpx.Response(200, json={"path": r.url.path}))
    assert await server.api_get("/d2l/api/le/{le}/10/grades/") == {
        "path": "/d2l/api/le/1.90/10/grades/"
    }


async def test_tool_error_reaches_client(make_client):
    make_client(lambda r: httpx.Response(401))
    with pytest.raises(ToolError, match="did not accept"):
        await server.mcp.call_tool("whoami", {})
