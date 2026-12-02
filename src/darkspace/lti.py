"""Read pages of LTI tools, such as Simple Syllabus, that Brightspace shows in a frame."""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

import httpx

from darkspace.client import AUTH_HINT, AuthError, BrightspaceError
from darkspace.state import state_dir

TOOL_HOSTS = ("simplesyllabus.com",)
MIN_TEXT = 200
STABLE_POLLS = 3
STABLE_POLLS_UNKNOWN_HOST = 8
FRAME_SECONDS = 20.0
MAX_PROBLEMS = 12
IGNORED_HOSTS = ("sentry.io",)
CONSOLE_NOISE = ("Permissions-Policy", "Failed to load resource")

_browser_lock = asyncio.Lock()


@dataclass(frozen=True)
class NavLink:
    text: str
    url: str

    @property
    def is_lti(self) -> bool:
        return "type=lti" in self.url or "/lti/" in self.url


class _LinkFinder(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self._open: tuple[str, list[str]] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {k: v or "" for k, v in attrs}
        href = values.get("href", "")
        if tag == "d2l-menu-item-link" and href:
            self.links.append((values.get("text", ""), href))
        elif tag == "a" and href:
            self._open = (href, [values.get("aria-label", "")])

    def handle_data(self, data: str) -> None:
        if self._open:
            self._open[1].append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._open:
            href, parts = self._open
            self.links.append((" ".join(" ".join(parts).split()), href))
            self._open = None


def find_links(html: str, base_url: str, pattern: re.Pattern[str]) -> list[NavLink]:
    """Return the links whose text matches pattern, LTI launches first."""
    finder = _LinkFinder()
    finder.feed(html)
    found: dict[str, NavLink] = {}
    for text, href in finder.links:
        if pattern.search(text) and not href.startswith(("#", "javascript:")):
            url = str(httpx.URL(base_url).join(href))
            found.setdefault(url, NavLink(text, url))
    return sorted(found.values(), key=lambda link: not link.is_lti)


def is_lti_url(url: str | None, base_url: str) -> bool:
    if not url:
        return False
    parsed = httpx.URL(base_url).join(url)
    return parsed.host == httpx.URL(base_url).host and NavLink("", str(parsed)).is_lti


def _is_tool_frame(url: str, host: str) -> bool:
    parsed = httpx.URL(url)
    return parsed.scheme == "https" and bool(parsed.host) and parsed.host != host


def _is_login_page(url: str, host: str) -> bool:
    parsed = httpx.URL(url)
    if parsed.host == host:
        return "/d2l/login" in parsed.path.lower()
    return parsed.host.endswith(("microsoftonline.com", "login.microsoft.com", "sso.purdue.edu"))


def _frame_location(url: str) -> str:
    parsed = httpx.URL(url)
    return f"{parsed.host}{parsed.path}" if parsed.host else url[:40]


FRAME_TEXT_JS = (
    r"""() => {
  const body = document.body;
  const info = {state: document.readyState, title: document.title};
  if (!body) return {text: "", ...info};
  const inner = body.innerText || "";
  info.inner = inner.trim().length;
  info.elements = body.querySelectorAll("*").length;
  if (info.inner >= MIN_TEXT) return {text: inner, ...info};
  const skip = /^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE|SVG|IFRAME)$/i;
  const block = /^(P|DIV|LI|TR|H[1-6]|SECTION|ARTICLE|HEADER|FOOTER|TABLE|UL|OL|BR|DT|DD)$/i;
  const parts = [];
  const walk = (node) => {
    if (node.nodeType === Node.TEXT_NODE) return void parts.push(node.data);
    if (node.nodeType === Node.ELEMENT_NODE) {
      if (skip.test(node.tagName)) return;
      if (block.test(node.tagName)) parts.push("\n");
      if (/^(TD|TH)$/i.test(node.tagName)) parts.push(" | ");
      if (node.shadowRoot) walk(node.shadowRoot);
    } else if (node.nodeType !== Node.DOCUMENT_FRAGMENT_NODE) {
      return;
    }
    for (const child of node.childNodes) walk(child);
  };
  walk(body);
  return {text: parts.join(""), ...info};
}"""
).replace("MIN_TEXT", str(MIN_TEXT))


async def _frame_text(frame: Any) -> tuple[str, dict[str, Any]]:
    """Return the text of a frame, and details about the frame for error messages."""
    try:
        result = await frame.evaluate(FRAME_TEXT_JS)
    except Exception as exc:
        return "", {"error": str(exc).splitlines()[0][:200]}
    text = result.pop("text", "") or ""
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line), result


def _pick_frame(page: Any, host: str) -> tuple[Any | None, bool]:
    """Return the frame of the tool and whether its host is a known tool host."""
    frames = [f for f in page.frames if _is_tool_frame(f.url, host)]
    known = [f for f in frames if httpx.URL(f.url).host.endswith(TOOL_HOSTS)]
    if known:
        return known[-1], True
    return (frames[-1] if frames else None), False


@dataclass(frozen=True)
class ToolPage:
    text: str
    url: str


@dataclass
class _Wait:
    text: str = ""
    frame_url: str = ""
    tool_url: str = ""
    details: dict[str, Any] = field(default_factory=dict)


async def _wait_for_text(page: Any, host: str, seconds: float) -> _Wait:
    """Poll the tool frame of a page until its text stops changing."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    result, stable = _Wait(), 0
    while loop.time() < deadline:
        if _is_login_page(page.url, host):
            raise AuthError(AUTH_HINT)
        frame, known = _pick_frame(page, host)
        text, result.details = await _frame_text(frame) if frame else ("", {})
        stable = stable + 1 if text and text == result.text else 0
        result.text, result.frame_url = text, frame.url if frame else ""
        if known:
            result.tool_url = frame.url
        needed = STABLE_POLLS if known else STABLE_POLLS_UNKNOWN_HOST
        if len(text) >= MIN_TEXT and stable >= needed:
            break
        await asyncio.sleep(1)
    return result


class _Network:
    """Record LTI tool launches, and failed requests and console errors for error messages."""

    def __init__(self, context: Any, host: str) -> None:
        self.host = host
        self.phase = "frame"
        self.problems: list[str] = []
        self.launches: list[str] = []
        self._bodies: list[asyncio.Task[None]] = []
        context.on("request", self._on_request)
        context.on("response", self._on_response)
        context.on("requestfailed", self._on_failed)
        context.on("console", self._on_console)

    def _add(self, problem: str) -> None:
        if len(self.problems) < MAX_PROBLEMS:
            self.problems.append(f"{self.phase}: {problem}"[:240])

    def _ignored(self, url: str) -> bool:
        parsed = httpx.URL(url)
        return parsed.host == self.host or parsed.host.endswith(IGNORED_HOSTS)

    def _on_request(self, request: Any) -> None:
        url = httpx.URL(request.url)
        if url.host == self.host and "/toolLaunch/" in url.path and not self.launches:
            self.launches.append(request.url)

    def _on_response(self, response: Any) -> None:
        if response.status >= 400 and not self._ignored(response.url):
            self._bodies.append(asyncio.ensure_future(self._add_response(response)))

    async def _add_response(self, response: Any) -> None:
        try:
            body = " ".join((await response.text()).split())[:120]
        except Exception:
            body = ""
        self._add(f"{response.status} {_frame_location(response.url)} {body}".strip())

    def _on_failed(self, request: Any) -> None:
        if not self._ignored(request.url):
            self._add(f"failed {_frame_location(request.url)}: {request.failure}")

    def _on_console(self, message: Any) -> None:
        text = message.text
        if message.type == "error" and not any(noise in text for noise in CONSOLE_NOISE):
            self._add(f"console: {text}")

    async def summary(self) -> str:
        await asyncio.gather(*self._bodies, return_exceptions=True)
        return "; ".join(self.problems) or "none"


async def _browser_user_agent(browser: Any) -> str:
    """Return the browser's user agent as a normal, not headless, Chrome."""
    page = await browser.new_page()
    try:
        agent = await page.evaluate("navigator.userAgent")
    finally:
        await page.close()
    return agent.replace("HeadlessChrome/", "Chrome/")


async def read_tool_page(
    base_url: str, cookies: dict[str, str], url: str, timeout: float = 60.0
) -> ToolPage:
    """Open a Brightspace page in headless Chromium and return the text of the LTI tool.

    If the tool does not show text in its frame, darkspace launches the tool again in a
    top-level page, so that the tool's cookies are first-party.
    """
    try:
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise BrightspaceError("Playwright is not installed. Run `uv sync`.") from exc
    if not cookies:
        raise BrightspaceError("Reading LTI tools needs a login session, not BRIGHTSPACE_TOKEN.")

    host = httpx.URL(base_url).host
    executable = os.environ.get("BRIGHTSPACE_BROWSER") or None
    loop = asyncio.get_running_loop()
    started = loop.time()
    async with _browser_lock, async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(
                headless=True,
                channel=None if executable else "chromium",
                executable_path=executable,
                args=["--disable-blink-features=AutomationControlled"],
            )
        except PlaywrightError as exc:
            raise BrightspaceError(
                f"Cannot start the browser: {exc}\nRun `uv run playwright install chromium`."
            ) from exc
        try:
            context = await browser.new_context(user_agent=await _browser_user_agent(browser))
            network = _Network(context, host)
            await context.add_cookies(
                [
                    {
                        "name": k,
                        "value": v,
                        "domain": host,
                        "path": "/",
                        "secure": True,
                        "sameSite": "None",
                    }
                    for k, v in cookies.items()
                ]
            )
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
            framed = await _wait_for_text(page, host, min(FRAME_SECONDS, timeout))
            result, shown, launched = framed, page, None
            top_url = network.launches[0] if network.launches else framed.tool_url
            if len(framed.text) < MIN_TEXT and top_url:
                network.phase = "top"
                top = await context.new_page()
                remaining = max(timeout - (loop.time() - started), 10.0)
                await top.goto(top_url, wait_until="domcontentloaded", timeout=remaining * 1000)
                launched = await _wait_for_text(top, host, remaining)
                if len(launched.text) >= len(framed.text):
                    result, shown = launched, top
            if not result.text:
                path = state_dir() / "lti-failure.png"
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                await shown.screenshot(path=str(path), full_page=True)
                frames = ", ".join(_frame_location(f.url) for f in page.frames)
                raise BrightspaceError(
                    f"The tool page did not show text in {timeout:.0f} seconds. "
                    f"Frames: {frames}. Tool frame: {framed.details}. "
                    f"Top-level launch: {launched.details if launched else 'not tried'}. "
                    f"Problems: {await network.summary()}. A screenshot is in {path}."
                )
            return ToolPage(result.text, result.frame_url)
        except PlaywrightError as exc:
            raise BrightspaceError(f"The browser failed: {exc}") from exc
        finally:
            await browser.close()
