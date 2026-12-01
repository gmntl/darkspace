"""Async client for the D2L Brightspace Valence REST API."""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
from mcp.server.mcpserver.exceptions import ToolError

DEFAULT_URL = "https://purdue.brightspace.com"
DEFAULT_VERSIONS = {"lp": "1.49", "le": "1.82"}
SESSION_CHECK_PATH = "/d2l/api/lp/1.49/users/whoami"

AUTH_HINT = (
    "Brightspace did not accept the credentials. Run `darkspace login` to log in again, "
    "or copy a new BRIGHTSPACE_COOKIE."
)

RefreshFn = Callable[[], Awaitable[dict[str, str]]]


class BrightspaceError(ToolError):
    """An error with a message that is safe to show to the model."""


class AuthError(BrightspaceError):
    pass


class ForbiddenError(BrightspaceError):
    pass


@dataclass(frozen=True)
class Fetched:
    content: bytes
    content_type: str
    filename: str


@dataclass(frozen=True)
class Config:
    base_url: str
    token: str | None = None
    cookies: dict[str, str] = field(default_factory=dict)
    versions: dict[str, str] = field(default_factory=dict)
    download_dir: Path = Path.home() / "Downloads" / "darkspace"

    @classmethod
    def from_env(cls) -> Config:
        base_url = os.environ.get("BRIGHTSPACE_URL", "").strip().rstrip("/") or DEFAULT_URL
        if not base_url.startswith("https://"):
            base_url = "https://" + base_url.removeprefix("http://")

        token = os.environ.get("BRIGHTSPACE_TOKEN", "").strip() or None
        cookies = parse_cookie_header(os.environ.get("BRIGHTSPACE_COOKIE", ""))

        versions = {
            product: value
            for product in ("lp", "le")
            if (value := os.environ.get(f"BRIGHTSPACE_{product.upper()}_VERSION", "").strip())
        }
        download_dir = os.environ.get("BRIGHTSPACE_DOWNLOAD_DIR", "").strip()
        return cls(
            base_url=base_url,
            token=token,
            cookies=cookies,
            versions=versions,
            **({"download_dir": Path(download_dir).expanduser()} if download_dir else {}),
        )


def parse_cookie_header(header: str) -> dict[str, str]:
    cookies = {}
    for part in header.split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name:
            cookies[name.strip()] = value.strip()
    return cookies


def utc_iso(moment: datetime) -> str:
    """Format a datetime as a Valence UTCDateTime (milliseconds and Z are required)."""
    moment = moment.astimezone(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _filename_from_disposition(header: str | None) -> str | None:
    if not header:
        return None
    if match := re.search(r"filename\*\s*=\s*[^']*'[^']*'([^;]+)", header, re.I):
        return unquote(match.group(1).strip().strip('"'))
    if match := re.search(r'filename\s*=\s*"?([^";]+)"?', header, re.I):
        return match.group(1).strip()
    return None


def _safe_filename(name: str) -> str:
    name = Path(name.replace("\\", "/")).name.strip()
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name)
    return name or "download"


def _unique_path(path: Path) -> Path:
    candidate, n = path, 1
    while candidate.exists():
        candidate = path.with_name(f"{path.stem} ({n}){path.suffix}")
        n += 1
    return candidate


class Brightspace:
    def __init__(
        self,
        config: Config,
        transport: httpx.AsyncBaseTransport | None = None,
        max_concurrency: int = 8,
        refresh: RefreshFn | None = None,
    ) -> None:
        """refresh: optional coroutine that returns new session cookies after an auth failure."""
        self.config = config
        self._host = httpx.URL(config.base_url).host
        headers = {"Accept": "application/json", "User-Agent": "darkspace-mcp"}
        if config.token:
            headers["Authorization"] = f"Bearer {config.token}"
        self._http = httpx.AsyncClient(
            base_url=config.base_url,
            headers=headers,
            timeout=httpx.Timeout(30.0, read=120.0),
            follow_redirects=True,
            transport=transport,
        )
        self._versions = dict(config.versions)
        self._versions_lock = asyncio.Lock()
        self._limit = asyncio.Semaphore(max_concurrency)
        self._refresh = refresh
        self._refresh_lock = asyncio.Lock()
        self._generation = 0
        if not config.token:
            self.set_cookies(config.cookies)

    def set_cookies(self, cookies: dict[str, str]) -> None:
        self._http.cookies.clear()
        for name, value in cookies.items():
            self._http.cookies.set(name, value, domain=self._host)

    @property
    def cookies(self) -> dict[str, str]:
        return {cookie.name: cookie.value for cookie in self._http.cookies.jar}

    async def get_html(self, url: str) -> str:
        response = await self.request("GET", url, headers={"Accept": "text/html"})
        return response.text

    async def aclose(self) -> None:
        await self._http.aclose()

    async def version(self, product: str) -> str:
        if product not in self._versions:
            async with self._versions_lock:
                if product not in self._versions:
                    await self._discover_versions()
        return self._versions[product]

    async def _discover_versions(self) -> None:
        try:
            data = await self.get("/d2l/api/versions/")
        except BrightspaceError:
            data = []
        for item in data if isinstance(data, list) else []:
            code = str(item.get("ProductCode", "")).lower()
            latest = item.get("LatestVersion")
            if code in DEFAULT_VERSIONS and latest:
                self._versions.setdefault(code, str(latest))
        for code, default in DEFAULT_VERSIONS.items():
            self._versions.setdefault(code, default)

    async def lp(self, path: str) -> str:
        return f"/d2l/api/lp/{await self.version('lp')}/{path.lstrip('/')}"

    async def le(self, path: str) -> str:
        return f"/d2l/api/le/{await self.version('le')}/{path.lstrip('/')}"

    def _check_same_host(self, url: str) -> None:
        host = httpx.URL(url).host
        if host and host != self._host:
            raise BrightspaceError(f"Refusing to send credentials to another host: {host}")

    def _is_login_redirect(self, response: httpx.Response) -> bool:
        return bool(response.history) and (
            response.url.host != self._host or "login" in response.url.path.lower()
        )

    def _check_response(self, response: httpx.Response) -> None:
        status = response.status_code
        if status == 401 or self._is_login_redirect(response):
            raise AuthError(AUTH_HINT)
        if status == 403:
            raise ForbiddenError(
                "Brightspace refused access (403). The session can be expired, "
                "or your role cannot see this resource."
            )
        if status == 404:
            raise BrightspaceError(f"Not found: {response.request.url.path}")
        if response.is_error:
            body = response.text[:300] if response.is_stream_consumed else ""
            raise BrightspaceError(
                f"Brightspace returned {status} for {response.request.url.path}: {body}"
            )

    async def _session_alive(self) -> bool:
        async with self._limit:
            response = await self._http.get(SESSION_CHECK_PATH)
        return response.status_code == 200 and not self._is_login_redirect(response)

    async def _try_refresh(self, error: BrightspaceError, generation: int) -> bool:
        """Get new cookies after an auth failure. Return True if the caller can retry."""
        if self._refresh is None:
            return False
        async with self._refresh_lock:
            if self._generation != generation:
                return True
            if isinstance(error, ForbiddenError) and await self._session_alive():
                return False
            self.set_cookies(await self._refresh())
            self._generation += 1
            return True

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        self._check_same_host(url)
        generation = self._generation
        response = await self._send(method, url, **kwargs)
        try:
            self._check_response(response)
        except (AuthError, ForbiddenError) as exc:
            if not await self._try_refresh(exc, generation):
                raise
            response = await self._send(method, url, **kwargs)
            self._check_response(response)
        return response

    async def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        async with self._limit:
            for attempt in range(3):
                response = await self._http.request(method, url, **kwargs)
                if response.status_code != 429 or attempt == 2:
                    break
                try:
                    delay = float(response.headers.get("Retry-After", "2"))
                except ValueError:
                    delay = 2.0
                await asyncio.sleep(min(max(delay, 0.5), 30.0))
        return response

    async def get(self, url: str, params: dict[str, Any] | None = None) -> Any:
        response = await self.request("GET", url, params=params)
        try:
            return response.json()
        except ValueError as exc:
            raise BrightspaceError(
                f"Expected JSON from {response.request.url.path}, got "
                f"{response.headers.get('content-type', 'unknown content')}. {AUTH_HINT}"
            ) from exc

    async def paged(
        self, url: str, params: dict[str, Any] | None = None, limit: int | None = None
    ) -> list[Any]:
        """Collect all Items of a PagedResultSet (bookmark paging)."""
        params = dict(params or {})
        items: list[Any] = []
        while True:
            data = await self.get(url, params)
            items.extend(data.get("Items", []))
            info = data.get("PagingInfo") or {}
            if not info.get("HasMoreItems") or not info.get("Bookmark"):
                break
            if limit is not None and len(items) >= limit:
                break
            params["bookmark"] = info["Bookmark"]
        return items[:limit] if limit is not None else items

    async def object_list(
        self, url: str, params: dict[str, Any] | None = None, limit: int | None = None
    ) -> list[Any]:
        """Collect all Objects of an ObjectListPage (Next paging). Plain lists pass through."""
        items: list[Any] = []
        next_url: str | None = url
        next_params = params
        while next_url:
            data = await self.get(next_url, next_params)
            if isinstance(data, list):
                items.extend(data)
                break
            items.extend(data.get("Objects", []))
            next_url, next_params = data.get("Next"), None
            if limit is not None and len(items) >= limit:
                break
        return items[:limit] if limit is not None else items

    async def _with_refresh(self, call: Callable[[], Awaitable[Any]]) -> Any:
        generation = self._generation
        try:
            return await call()
        except (AuthError, ForbiddenError) as exc:
            if not await self._try_refresh(exc, generation):
                raise
            return await call()

    async def download(self, url: str, directory: Path, fallback_name: str) -> Path:
        self._check_same_host(url)
        directory.mkdir(parents=True, exist_ok=True)
        return await self._with_refresh(lambda: self._download_once(url, directory, fallback_name))

    async def fetch(self, url: str, max_bytes: int) -> Fetched:
        """Read a file into memory. Raise BrightspaceError if it is larger than max_bytes."""
        self._check_same_host(url)
        return await self._with_refresh(lambda: self._fetch_once(url, max_bytes))

    async def _fetch_once(self, url: str, max_bytes: int) -> Fetched:
        too_large = BrightspaceError(
            f"The file is larger than {max_bytes // (1024 * 1024)} MB. "
            "Use download_topic_file instead."
        )
        async with self._limit, self._http.stream("GET", url) as response:
            if response.is_error:
                await response.aread()
            self._check_response(response)
            length = response.headers.get("content-length", "")
            if length.isdigit() and int(length) > max_bytes:
                raise too_large
            content = bytearray()
            async for chunk in response.aiter_bytes():
                content += chunk
                if len(content) > max_bytes:
                    raise too_large
            return Fetched(
                content=bytes(content),
                content_type=response.headers.get("content-type", ""),
                filename=_filename_from_disposition(response.headers.get("content-disposition"))
                or "",
            )

    async def _download_once(self, url: str, directory: Path, fallback_name: str) -> Path:
        async with self._limit, self._http.stream("GET", url) as response:
            if response.is_error:
                await response.aread()
            self._check_response(response)
            name = _filename_from_disposition(response.headers.get("content-disposition"))
            path = _unique_path(directory / _safe_filename(name or fallback_name))
            tmp = path.with_name(path.name + ".part")
            try:
                with tmp.open("wb") as fh:
                    async for chunk in response.aiter_bytes():
                        fh.write(chunk)
                tmp.rename(path)
            finally:
                tmp.unlink(missing_ok=True)
        return path
