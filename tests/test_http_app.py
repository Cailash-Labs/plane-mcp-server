"""Tests for the HTTP app wiring in `plane_mcp.__main__` (Cailash fork).

Without Plane OAuth app credentials the server serves only the API-key endpoint,
so a self-hosted Plane Community can host it with per-user keys and no OAuth app.
"""

import pytest
from starlette.testclient import TestClient

from plane_mcp.__main__ import build_http_app

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}

OAUTH_ENV = {
    "PLANE_OAUTH_PROVIDER_CLIENT_ID": "test-client-id",
    "PLANE_OAUTH_PROVIDER_CLIENT_SECRET": "test-client-secret",
    "PLANE_OAUTH_PROVIDER_BASE_URL": "http://localhost:8211",
}


def _post(client: TestClient, path: str):
    return client.post(path, json=INITIALIZE, headers=MCP_HEADERS)


@pytest.fixture()
def no_oauth(monkeypatch):
    for name in OAUTH_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_HOST", raising=False)


@pytest.fixture()
def with_oauth(monkeypatch):
    for name, value in OAUTH_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_HOST", raising=False)


def test_without_oauth_credentials_builds_api_key_only_app(no_oauth):
    with TestClient(build_http_app()) as client:
        # The API-key endpoint is served and asks for a key.
        assert _post(client, "/http/api-key/mcp").status_code == 401
        # The OAuth and SSE endpoints are not served at all.
        assert _post(client, "/http/mcp").status_code == 404
        assert client.get("/sse").status_code == 404
        assert client.get("/.well-known/oauth-authorization-server/http").status_code == 404


def test_without_oauth_credentials_honors_path_prefix(no_oauth):
    with TestClient(build_http_app("/plane")) as client:
        assert _post(client, "/plane/http/api-key/mcp").status_code == 401
        assert _post(client, "/http/api-key/mcp").status_code == 404


def test_with_oauth_credentials_keeps_every_endpoint(with_oauth):
    with TestClient(build_http_app()) as client:
        assert _post(client, "/http/api-key/mcp").status_code == 401
        # The OAuth endpoint exists and challenges for a token.
        assert _post(client, "/http/mcp").status_code == 401
        assert client.get("/.well-known/oauth-authorization-server/http").status_code == 200


# Split toolset (one verb-named tool per operation) on its own path, beside the
# unchanged dispatch endpoint.


def test_without_oauth_credentials_serves_the_split_endpoint(no_oauth):
    with TestClient(build_http_app()) as client:
        assert _post(client, "/http/api-key/split/mcp").status_code == 401
        # The dispatch endpoint is still served at its own path.
        assert _post(client, "/http/api-key/mcp").status_code == 401


def test_split_endpoint_honors_path_prefix(no_oauth):
    with TestClient(build_http_app("/plane")) as client:
        assert _post(client, "/plane/http/api-key/split/mcp").status_code == 401
        assert _post(client, "/http/api-key/split/mcp").status_code == 404


def test_with_oauth_credentials_serves_the_split_endpoint(with_oauth):
    with TestClient(build_http_app()) as client:
        assert _post(client, "/http/api-key/split/mcp").status_code == 401
        assert _post(client, "/http/api-key/mcp").status_code == 401
        assert _post(client, "/http/mcp").status_code == 401


def test_the_split_endpoint_lists_split_tools_and_the_dispatch_endpoint_does_not():
    import asyncio

    from plane_mcp.server import get_header_mcp

    def names(mcp):
        return {tool.name for tool in asyncio.new_event_loop().run_until_complete(mcp.list_tools())}

    dispatch = names(get_header_mcp())
    split = names(get_header_mcp(toolset="split"))
    assert "workitem" in dispatch and "list_workitems" not in dispatch
    assert "list_workitems" in split and "workitem" not in split
