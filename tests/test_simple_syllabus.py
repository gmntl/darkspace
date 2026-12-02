"""The Simple Syllabus navbar link against fake Brightspace and Simple Syllabus pages."""

import re
from urllib.parse import urlparse

import httpx
import pytest

from darkspace import server
from darkspace.lti import find_links

pytestmark = pytest.mark.anyio

BASE = "https://school.brightspace.com"
QUICKLINK = (
    "/d2l/common/dialogs/quickLink/quickLink.d2l?ou=10&type=lti&rcode=ABC-1"
    "&srcou=6824&launchFramed=1&framedName=Syllabus"
)

HOME = f"""<!doctype html><nav>
<a href="{BASE}/d2l/le/content/10/Home" class="d2l-navigation-s-link">Content</a>
<a href="{BASE}{QUICKLINK.replace("&", "&amp;")}" class="d2l-navigation-s-link">Syllabus
</a>
<d2l-menu-item-link text="Syllabus" href="{QUICKLINK.replace("&", "&amp;")}"></d2l-menu-item-link>
<a href="/d2l/lms/syllabus-policy.html">Syllabus policy</a>
</nav>"""

SYLLABUS = "EAPS 111 Syllabus. Grading: exams 60 percent, labs 40 percent. " * 6

TOOL_PAGE = """<!doctype html><body>Loading...</body><script>
fetch("/api/doc", {credentials: "include"}).then(r => r.ok ? r.text() : "Forbidden")
  .then(t => setTimeout(() => { document.body.innerText = t; }, 500));
</script>"""

SHADOW_TOOL_PAGE = f"""<!doctype html><body><doc-view></doc-view></body><script>
setTimeout(() => {{
  const root = document.querySelector("doc-view").attachShadow({{mode: "open"}});
  root.innerHTML = "<p>" + {SYLLABUS!r} + "</p>";
}}, 800);
</script>"""


def test_find_links_prefers_lti_and_unescapes():
    links = find_links(HOME, BASE, re.compile("syllab", re.I))
    assert [link.url for link in links] == [
        BASE + QUICKLINK,
        BASE + "/d2l/lms/syllabus-policy.html",
    ]
    assert links[0].is_lti and not links[1].is_lti


TOP_ONLY_TOOL_PAGE = f"""<!doctype html><body></body><script>
if (window.top === window) document.body.innerText = {SYLLABUS!r};
</script>"""


@pytest.mark.parametrize(
    "tool_page",
    [TOOL_PAGE, SHADOW_TOOL_PAGE, TOP_ONLY_TOOL_PAGE],
    ids=["plain", "shadow", "top-level only"],
)
async def test_get_syllabus_reads_simple_syllabus_from_navbar(make_client, monkeypatch, tool_page):
    playwright = pytest.importorskip("playwright.async_api")
    seen_cookies: list[str] = []
    tool_agents: list[str] = []

    async def handle(route):
        request = route.request
        url = urlparse(request.url)
        html = {"content_type": "text/html"}
        if url.netloc == "school.brightspace.com":
            seen_cookies.append((await request.all_headers()).get("cookie", ""))
            if url.path.endswith("/quickLink.d2l"):
                body = '<iframe src="/d2l/lti/orgUnit/10/link/1/componentLaunch"></iframe>'
                return await route.fulfill(body=body, **html)
            if url.path.endswith("/componentLaunch"):
                body = (
                    '<iframe title="Simple Syllabus" src="/d2l/le/lti/10/toolLaunch/1/2"></iframe>'
                )
                return await route.fulfill(body=body, **html)
            if "/toolLaunch/" in url.path:
                body = (
                    '<form method="post" action="https://school.simplesyllabus.com/lti">'
                    '<input name="id_token" value="x"></form>'
                    "<script>document.forms[0].submit()</script>"
                )
                return await route.fulfill(body=body, **html)
            if url.path == "/d2l/lti/authenticate":
                if "d2lSessionVal=good" not in seen_cookies[-1]:
                    return await route.fulfill(body="<p>Log in</p>", **html)
                body = (
                    '<form method="post" action="https://school.simplesyllabus.com/launch">'
                    '<input name="id_token" value="signed"></form>'
                    "<script>document.forms[0].submit()</script>"
                )
                return await route.fulfill(body=body, **html)
        if url.netloc == "school.simplesyllabus.com" and url.path == "/lti":
            redirect = f"<script>location.replace('{BASE}/d2l/lti/authenticate?state=1')</script>"
            return await route.fulfill(body=redirect, **html)
        if url.netloc == "school.simplesyllabus.com":
            tool_agents.append((await request.all_headers()).get("user-agent", ""))
        if url.netloc == "school.simplesyllabus.com" and url.path == "/launch":
            headers = {"Set-Cookie": "ss=1; Path=/; Secure; SameSite=None"}
            return await route.fulfill(body=tool_page, headers=headers, **html)
        if url.netloc == "school.simplesyllabus.com" and url.path == "/api/doc":
            ok = "ss=1" in (await request.all_headers()).get("cookie", "")
            return await route.fulfill(
                status=200 if ok else 403, body=SYLLABUS if ok else "", content_type="text/plain"
            )
        await route.abort()

    original = playwright.Browser.new_context

    async def new_context_with_routes(self, *args, **kwargs):
        context = await original(self, *args, **kwargs)
        await context.route("**/*", handle)
        return context

    monkeypatch.setattr(playwright.Browser, "new_context", new_context_with_routes)
    monkeypatch.setattr("darkspace.lti.STABLE_POLLS", 2)
    monkeypatch.setattr("darkspace.lti.FRAME_SECONDS", 4.0)

    def api(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/content/toc"):
            return httpx.Response(200, json={"Modules": []})
        if path.endswith("/overview"):
            return httpx.Response(404)
        if path == "/d2l/home/10":
            return httpx.Response(200, text=HOME, headers={"content-type": "text/html"})
        raise AssertionError(path)

    make_client(api, token=None, cookies={"d2lSessionVal": "good"})
    try:
        result = await server.get_syllabus(10)
    except server.BrightspaceError as exc:
        if "Cannot start the browser" in str(exc):
            pytest.skip(str(exc))
        raise

    assert result["found"] is True, result
    assert result["source"] == "navbar"
    assert result["text"] == SYLLABUS.strip()
    assert result["tool_url"] == "https://school.simplesyllabus.com/launch"
    assert result["url"] == BASE + QUICKLINK
    assert result["navbar_links"] == [
        {"text": "Syllabus policy", "url": BASE + "/d2l/lms/syllabus-policy.html"}
    ]
    assert seen_cookies and all("d2lSessionVal=good" in c for c in seen_cookies)
    assert tool_agents and not any("Headless" in agent for agent in tool_agents)
