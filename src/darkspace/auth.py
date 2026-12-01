"""Brightspace login through the school's single sign-on in a dedicated browser profile."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx

from darkspace.client import SESSION_CHECK_PATH, BrightspaceError
from darkspace.passkey import (
    Passkey,
    attach_virtual_authenticator,
    load_passkey,
    read_sign_count,
    save_counter,
)
from darkspace.state import state_dir, write_private

SAML_INITIATE_PATH = "/d2l/lp/auth/saml/initiate-login"
REFRESH_TIMEOUT = 90.0
MICROSOFT_HOSTS = ("login.microsoftonline.com", "login.microsoft.com", "login.live.com")

DEFAULT_LOGIN_URLS = {
    "purdue.brightspace.com": "https://purdue.brightspace.com/d2l/lp/auth/saml/initiate-login"
    "?entityId=https://idp.purdue.edu/idp/shibboleth&target=%2fd2l%2fhome",
}

PASSKEY_OPTION = re.compile(
    r"^(use (your )?)?(face, fingerprint, pin,? or security key|a passkey|passkey)( instead)?$"
    r"|^sign in with (a )?passkey$",
    re.I,
)
ERROR_TEXT = re.compile(r"AADSTS\d+")


class LoginRequired(BrightspaceError):
    pass


def profile_dir() -> Path:
    return state_dir() / "browser-profile"


def session_file() -> Path:
    return state_dir() / "session.json"


def browser_cookies_file() -> Path:
    return state_dir() / "browser-cookies.json"


def failure_screenshot() -> Path:
    return state_dir() / "login-failure.png"


def _load_browser_cookies() -> list[dict]:
    try:
        cookies = json.loads(browser_cookies_file().read_text())
    except (OSError, ValueError):
        return []
    now = time.time()
    return [c for c in cookies if c.get("expires", -1) <= 0 or c["expires"] > now]


@dataclass
class Session:
    base_url: str
    cookies: dict[str, str]
    login_url: str | None = None
    browser: str | None = None

    @classmethod
    def load(cls, base_url: str) -> Session | None:
        try:
            data = json.loads(session_file().read_text())
        except (OSError, ValueError):
            return None
        if data.get("base_url") != base_url:
            return None
        return cls(base_url, data.get("cookies") or {}, data.get("login_url"), data.get("browser"))

    def save(self) -> None:
        write_private(session_file(), asdict(self))


class _MicrosoftSignIn:
    """Click through the Microsoft sign-in pages. The virtual authenticator answers WebAuthn."""

    def __init__(self, page: Any, passkey: Passkey) -> None:
        self.page = page
        self.passkey = passkey
        self.last_action: dict[str, float] = {}

    async def _visible(self, locator: Any) -> bool:
        try:
            return await locator.first.is_visible()
        except Exception:
            return False

    async def _click(self, name: str, locator: Any) -> bool:
        if time.monotonic() - self.last_action.get(name, 0.0) < 5.0:
            return False
        if not await self._visible(locator):
            return False
        self.last_action[name] = time.monotonic()
        with contextlib.suppress(Exception):
            await locator.first.click(timeout=5000)
        return True

    async def step(self) -> None:
        page = self.page
        if httpx.URL(page.url).host not in MICROSOFT_HOSTS:
            return
        error = page.get_by_text(ERROR_TEXT)
        if await self._visible(error):
            text = " ".join((await error.first.inner_text()).split())[:300]
            raise LoginRequired(f"Microsoft refused the sign-in: {text}")
        if await self._visible(page.get_by_text("Stay signed in?")):
            await self._click("kmsi", page.locator("#idSIButton9"))
            return
        if await self._click("passkey", page.get_by_text(PASSKEY_OPTION)):
            return
        if await self._click("options", page.get_by_text("Sign-in options", exact=True)):
            return
        if await self._click(
            "other", page.get_by_text(re.compile(r"^other ways to sign in$", re.I))
        ):
            return
        user = self.passkey.user_name
        if user and await self._visible(page.get_by_text("Pick an account")):
            await self._click("account", page.get_by_text(user, exact=True))
            return
        username = page.locator("input[name=loginfmt]")
        if user and await self._visible(username) and not await username.first.input_value():
            await username.first.fill(user)
            await self._click("next", page.locator("#idSIButton9"))


async def browser_login(
    base_url: str,
    *,
    headless: bool,
    timeout: float,
    login_url: str | None = None,
    executable: str | None = None,
    passkey: Passkey | None = None,
) -> Session:
    """Open the dedicated browser profile and wait until Brightspace accepts the session.

    With a passkey, darkspace completes the Microsoft sign-in itself. Without one, the user
    signs in in the window.
    The cookies of all sites are saved after a successful login and restored at the next
    launch, so SSO cookies that last only for one browser session are kept too.
    """
    try:
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise BrightspaceError("Playwright is not installed. Run `uv sync`.") from exc

    host = httpx.URL(base_url).host
    login_url = login_url or DEFAULT_LOGIN_URLS.get(host)
    profile = profile_dir()
    profile.mkdir(parents=True, exist_ok=True, mode=0o700)
    seen_login_url = login_url
    executable = executable or os.environ.get("BRIGHTSPACE_BROWSER") or None

    async with async_playwright() as pw:
        try:
            context = await pw.chromium.launch_persistent_context(
                str(profile),
                headless=headless,
                channel=None if executable else "chromium",
                executable_path=executable,
                no_viewport=not headless,
            )
        except PlaywrightError as exc:
            raise BrightspaceError(
                f"Cannot start the browser: {exc}\n"
                "Run `uv run playwright install chromium`, or close other darkspace browsers."
            ) from exc

        def on_request(request: Any) -> None:
            nonlocal seen_login_url
            url = httpx.URL(request.url)
            if url.host == host and url.path == SAML_INITIATE_PATH:
                seen_login_url = request.url

        authenticator = None
        page = None
        try:
            if saved := _load_browser_cookies():
                with contextlib.suppress(PlaywrightError):
                    await context.add_cookies(saved)
            page = context.pages[0] if context.pages else await context.new_page()
            page.on("request", on_request)
            sign_in = None
            if passkey:
                authenticator = await attach_virtual_authenticator(context, page, passkey)
                sign_in = _MicrosoftSignIn(page, passkey)
            await page.goto(login_url or f"{base_url}/d2l/home")
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            while True:
                if page.is_closed():
                    raise LoginRequired("The login window was closed before the login completed.")
                if httpx.URL(page.url).host == host:
                    if await _session_ok(page, base_url):
                        break
                elif sign_in:
                    await sign_in.step()
                if loop.time() > deadline:
                    raise LoginRequired(_timeout_message(headless, passkey, page.url))
                await asyncio.sleep(1.0)
            cookies = {c["name"]: c["value"] for c in await context.cookies(base_url)}
            write_private(browser_cookies_file(), await context.cookies())
        except LoginRequired:
            if page and not page.is_closed():
                with contextlib.suppress(PlaywrightError):
                    await page.screenshot(path=str(failure_screenshot()))
            raise
        finally:
            if authenticator and passkey:
                with contextlib.suppress(PlaywrightError):
                    passkey.sign_count = await read_sign_count(authenticator, passkey)
                    save_counter(passkey)
            await context.close()

    return Session(base_url, cookies, seen_login_url, executable)


async def _session_ok(page: Any, base_url: str) -> bool:
    try:
        status = await page.evaluate(
            "async (url) => (await fetch(url, {redirect: 'manual'})).status",
            base_url + SESSION_CHECK_PATH,
        )
    except Exception:
        return False
    return status == 200


def _timeout_message(headless: bool, passkey: Passkey | None, url: str) -> str:
    where = httpx.URL(url).host or url
    if passkey:
        return (
            f"The passkey sign-in did not complete. The browser stopped on {where}. "
            f"See {failure_screenshot()}."
        )
    if headless:
        return "The single sign-on session expired. Run `darkspace login` to log in again."
    return "The Brightspace login did not complete in time."


async def refresh_session(base_url: str) -> dict[str, str]:
    """Log in again without a window, with the passkey or the saved SSO session."""
    previous = Session.load(base_url)
    session = await browser_login(
        base_url,
        headless=True,
        timeout=REFRESH_TIMEOUT,
        login_url=previous.login_url if previous else None,
        executable=previous.browser if previous else None,
        passkey=load_passkey(),
    )
    session.save()
    return session.cookies


def logout() -> None:
    session_file().unlink(missing_ok=True)
    browser_cookies_file().unlink(missing_ok=True)
    shutil.rmtree(profile_dir(), ignore_errors=True)
