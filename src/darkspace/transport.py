"""Streamable HTTP transport that requires a bearer token."""

from __future__ import annotations

import hmac
import os
from pathlib import Path
from typing import Any

from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse

from darkspace.client import BrightspaceError

MIN_TOKEN_LENGTH = 32


def load_token() -> str:
    token = os.environ.get("DARKSPACE_HTTP_TOKEN", "").strip()
    if path := os.environ.get("DARKSPACE_HTTP_TOKEN_FILE"):
        token = Path(path).read_text().strip()
    if len(token) < MIN_TOKEN_LENGTH:
        raise BrightspaceError(
            f"Set DARKSPACE_HTTP_TOKEN or DARKSPACE_HTTP_TOKEN_FILE to a secret of "
            f"{MIN_TOKEN_LENGTH} or more characters, for example from `openssl rand -hex 32`."
        )
    return token


class BearerAuth:
    """ASGI middleware that rejects HTTP requests without the correct bearer token."""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(given, self.expected):
                response = JSONResponse(
                    {"error": "unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def create_app(token: str, path: str = "/mcp") -> Any:
    from darkspace.server import mcp

    app = mcp.streamable_http_app(
        streamable_http_path=path,
        # The bearer token blocks DNS rebinding, and a reverse proxy sends its own Host header.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return BearerAuth(app, token)


def serve(host: str, port: int, path: str) -> None:
    import uvicorn

    uvicorn.run(create_app(load_token(), path), host=host, port=port, log_level="info")
