from collections.abc import Callable

import httpx
import pytest

from darkspace import server
from darkspace.client import Brightspace, Config

BASE = "https://school.brightspace.com"
VERSIONS = [
    {"ProductCode": "lp", "LatestVersion": "1.50", "SupportedVersions": ["1.49", "1.50"]},
    {"ProductCode": "le", "LatestVersion": "1.90", "SupportedVersions": ["1.82", "1.90"]},
]

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def make_client(tmp_path):
    created: list[Brightspace] = []
    server._text_cache.clear()

    def make(handler: Handler, refresh=None, **config) -> Brightspace:
        def routed(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/d2l/api/versions/":
                return httpx.Response(200, json=VERSIONS)
            return handler(request)

        config.setdefault("token", "t0ken")
        bs = Brightspace(
            Config(base_url=BASE, download_dir=tmp_path, **config),
            transport=httpx.MockTransport(routed),
            refresh=refresh,
        )
        created.append(bs)
        server._client = bs
        return bs

    yield make
    server._client = None
    server._text_cache.clear()
