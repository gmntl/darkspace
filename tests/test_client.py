import asyncio
from datetime import UTC, datetime

import httpx
import pytest

from darkspace.client import BrightspaceError, ForbiddenError, parse_cookie_header, utc_iso

pytestmark = pytest.mark.anyio


def test_utc_iso_has_milliseconds_and_z():
    assert utc_iso(datetime(2026, 1, 2, 3, 4, 5, 678900, tzinfo=UTC)) == "2026-01-02T03:04:05.678Z"


def test_parse_cookie_header():
    assert parse_cookie_header("d2lSessionVal=a; d2lSecureSessionVal=b=c;") == {
        "d2lSessionVal": "a",
        "d2lSecureSessionVal": "b=c",
    }


async def test_version_discovery_and_bearer(make_client):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"Identifier": "1"})

    bs = make_client(handler)
    await bs.get(await bs.lp("users/whoami"))
    assert seen[0].url.path == "/d2l/api/lp/1.50/users/whoami"
    assert seen[0].headers["Authorization"] == "Bearer t0ken"
    assert await bs.le("x") == "/d2l/api/le/1.90/x"


async def test_cookie_auth(make_client):
    def handler(request: httpx.Request) -> httpx.Response:
        assert "Authorization" not in request.headers
        assert "d2lSessionVal=abc" in request.headers["Cookie"]
        return httpx.Response(200, json={})

    bs = make_client(
        handler, token=None, cookies={"d2lSessionVal": "abc", "d2lSecureSessionVal": "x"}
    )
    await bs.get("/d2l/api/lp/1.50/users/whoami")


async def test_paged_follows_bookmark(make_client):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("bookmark") == "2":
            return httpx.Response(
                200, json={"PagingInfo": {"Bookmark": "3", "HasMoreItems": False}, "Items": [3]}
            )
        return httpx.Response(
            200, json={"PagingInfo": {"Bookmark": "2", "HasMoreItems": True}, "Items": [1, 2]}
        )

    bs = make_client(handler)
    assert await bs.paged("/d2l/api/lp/1.50/enrollments/myenrollments/") == [1, 2, 3]


async def test_object_list_follows_next(make_client):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/page2"):
            return httpx.Response(200, json={"Next": None, "Objects": ["b"]})
        return httpx.Response(
            200, json={"Next": f"{request.url.scheme}://{request.url.host}/page2", "Objects": ["a"]}
        )

    bs = make_client(handler)
    assert await bs.object_list("/d2l/api/le/1.90/1/quizzes/") == ["a", "b"]


async def test_next_to_other_host_is_refused(make_client):
    bs = make_client(
        lambda r: httpx.Response(200, json={"Next": "https://evil.example/x", "Objects": []})
    )
    with pytest.raises(BrightspaceError, match="another host"):
        await bs.object_list("/d2l/api/le/1.90/1/quizzes/")


async def test_login_redirect_is_auth_error(make_client):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/d2l/login"):
            return httpx.Response(200, text="<html>login</html>")
        return httpx.Response(302, headers={"Location": "/d2l/login?target=x"})

    bs = make_client(handler)
    with pytest.raises(BrightspaceError, match="did not accept"):
        await bs.get("/d2l/api/lp/1.50/users/whoami")


async def test_download_uses_content_disposition(make_client, tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"%PDF",
            headers={"Content-Disposition": 'attachment; filename="../Week 1.pdf"'},
        )

    bs = make_client(handler)
    path = await bs.download("/d2l/api/le/1.90/1/content/topics/2/file", tmp_path, "topic-2")
    assert path == tmp_path / "Week 1.pdf"
    assert path.read_bytes() == b"%PDF"
    again = await bs.download("/d2l/api/le/1.90/1/content/topics/2/file", tmp_path, "topic-2")
    assert again.name == "Week 1 (1).pdf"


async def test_auth_failure_refreshes_once_and_retries(make_client):
    calls = 0

    async def refresh():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return {"d2lSessionVal": "new"}

    def handler(request: httpx.Request) -> httpx.Response:
        if "d2lSessionVal=new" in request.headers.get("Cookie", ""):
            return httpx.Response(200, json={"ok": True})
        return (
            httpx.Response(302, headers={"Location": "/d2l/login"})
            if request.url.path != "/d2l/login"
            else httpx.Response(200, text="login")
        )

    bs = make_client(handler, refresh=refresh, token=None, cookies={"d2lSessionVal": "old"})
    results = await asyncio.gather(*(bs.get(f"/d2l/api/le/1.90/{i}/news/") for i in range(5)))
    assert results == [{"ok": True}] * 5
    assert calls == 1


async def test_forbidden_with_live_session_does_not_refresh(make_client):
    async def refresh():
        raise AssertionError("refresh must not run")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/d2l/api/lp/1.49/users/whoami":
            return httpx.Response(200, json={})
        return httpx.Response(403)

    bs = make_client(handler, refresh=refresh, token=None, cookies={"d2lSessionVal": "ok"})
    with pytest.raises(ForbiddenError):
        await bs.get("/d2l/api/le/1.90/1/quizzes/")


async def test_forbidden_with_dead_session_refreshes(make_client):
    async def refresh():
        return {"d2lSessionVal": "new"}

    def handler(request: httpx.Request) -> httpx.Response:
        if "d2lSessionVal=new" in request.headers.get("Cookie", ""):
            return httpx.Response(200, json=[])
        return httpx.Response(403)

    bs = make_client(handler, refresh=refresh, token=None, cookies={"d2lSessionVal": "old"})
    assert await bs.get("/d2l/api/le/1.90/1/news/") == []
