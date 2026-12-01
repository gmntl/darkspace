import pytest
from starlette.testclient import TestClient

from darkspace.client import BrightspaceError
from darkspace.transport import create_app, load_token

TOKEN = "x" * 40
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
HEADERS = {"Accept": "application/json, text/event-stream"}


def test_rejects_missing_and_wrong_token():
    with TestClient(create_app(TOKEN)) as client:
        assert client.post("/mcp", json=INIT, headers=HEADERS).status_code == 401
        wrong = {**HEADERS, "Authorization": "Bearer " + "y" * 40}
        assert client.post("/mcp", json=INIT, headers=wrong).status_code == 401


def test_accepts_correct_token():
    with TestClient(create_app(TOKEN), base_url="https://mcp.example.net") as client:
        ok = {**HEADERS, "Authorization": f"Bearer {TOKEN}"}
        response = client.post("/mcp", json=INIT, headers=ok)
        assert response.status_code == 200, response.text


def test_token_from_file_and_minimum_length(tmp_path, monkeypatch):
    monkeypatch.delenv("DARKSPACE_HTTP_TOKEN", raising=False)
    path = tmp_path / "token"
    path.write_text(TOKEN + "\n")
    monkeypatch.setenv("DARKSPACE_HTTP_TOKEN_FILE", str(path))
    assert load_token() == TOKEN
    path.write_text("short")
    with pytest.raises(BrightspaceError, match="32 or more"):
        load_token()
