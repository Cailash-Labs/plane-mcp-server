"""A 429 from Plane during a tool call: one short retry, then an error an agent can act on.

These run the genuine SDK against a local HTTP server, so the retry happens where the
SDK's requests go out, and a tool's answer is read through an MCP client.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from plane import PlaneClient

from plane_mcp import ratelimit
from plane_mcp.client import get_plane_client_context
from plane_mcp.tools import workspace


class Script:
    """A sequence of (status, retry_after) answers; the last one repeats."""

    def __init__(self, *answers: tuple[int, str | None]):
        self.answers = list(answers)
        self.requests: list[tuple[str, str]] = []

    def next(self, method: str, path: str) -> tuple[int, str | None]:
        self.requests.append((method, path))
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


@pytest.fixture
def plane(monkeypatch):
    script_box: dict[str, Script] = {}

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            length = int(self.headers.get("content-length") or 0)
            if length:
                self.rfile.read(length)
            status, retry_after = script_box["s"].next(self.command, self.path)
            body = json.dumps({"detail": "throttled"} if status == 429 else {}).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            if retry_after is not None:
                self.send_header("Retry-After", retry_after)
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _answer

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setenv("PLANE_BASE_URL", base_url)
    monkeypatch.delenv("PLANE_INTERNAL_BASE_URL", raising=False)
    monkeypatch.setenv("PLANE_API_KEY", "k")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "ws")

    slept: list[float] = []
    monkeypatch.setattr(ratelimit, "_sleep", slept.append)

    def use(*answers):
        script_box["s"] = Script(*answers)
        return script_box["s"]

    yield type("P", (), {"use": staticmethod(use), "slept": slept, "base_url": base_url})
    server.shutdown()


def every_session(client: PlaneClient) -> list[requests.Session]:
    return ratelimit._sessions(client)


def test_every_sdk_session_is_covered(monkeypatch):
    created: list[requests.Session] = []
    original = requests.Session.__init__

    def counting(self, *a, **kw):
        original(self, *a, **kw)
        created.append(self)

    monkeypatch.setattr(requests.Session, "__init__", counting)
    client = PlaneClient(base_url="http://127.0.0.1:1", api_key="k")
    assert {id(s) for s in every_session(client)} == {id(s) for s in created}


def test_context_client_retries_once_after_429_then_succeeds(plane):
    script = plane.use((429, "2"), (200, None))
    client, _ = get_plane_client_context()
    client.users.get_me()
    assert len(script.requests) == 2
    assert plane.slept == [2.0]


def test_retry_after_is_capped(plane):
    script = plane.use((429, "45"), (200, None))
    client, _ = get_plane_client_context()
    client.users.get_me()
    assert len(script.requests) == 2
    assert plane.slept == [ratelimit.RETRY_CAP_SECONDS]


def test_missing_retry_after_uses_a_short_default(plane):
    plane.use((429, None), (200, None))
    client, _ = get_plane_client_context()
    client.users.get_me()
    assert plane.slept == [ratelimit.DEFAULT_RETRY_AFTER_SECONDS]


def test_post_is_retried_too(plane):
    # A throttled request was refused before the view ran, so repeating it cannot duplicate.
    script = plane.use((429, "1"), (200, None))
    client, _ = get_plane_client_context()
    response = client.users.session.post(f"{plane.base_url}/api/v1/x/", json={})
    assert response.status_code == 200
    assert [m for m, _ in script.requests] == ["POST", "POST"]


def test_server_errors_are_not_retried(plane):
    script = plane.use((503, "1"), (200, None))
    client, _ = get_plane_client_context()
    with pytest.raises(Exception):  # noqa: B017 - the SDK's own HttpError, unchanged
        client.users.get_me()
    assert len(script.requests) == 1
    assert plane.slept == []


def test_persistent_429_raises_a_readable_rate_limit_error(plane):
    script = plane.use((429, "30"))
    client, _ = get_plane_client_context()
    with pytest.raises(ratelimit.PlaneRateLimited) as exc:
        client.users.get_me()
    assert len(script.requests) == 2
    assert str(exc.value) == "Plane rate limit reached; wait 30 seconds and retry."


@pytest.fixture
def server():
    mcp = FastMCP("t")
    workspace.register(mcp)
    return mcp


@pytest.mark.anyio
async def test_tool_call_reports_rate_limit_as_tool_error(plane, server):
    plane.use((429, "12"))
    async with Client(server) as mcp_client:
        with pytest.raises(ToolError) as exc:
            await mcp_client.call_tool("workspace", {"action": "get_features"})
    message = str(exc.value)
    assert "Plane rate limit reached; wait 12 seconds and retry." in message
    assert "401" not in message and "auth" not in message.lower()


@pytest.mark.anyio
async def test_tool_call_succeeds_after_one_throttled_attempt(plane, server):
    script = plane.use((429, "1"), (200, None))
    async with Client(server) as mcp_client:
        result = await mcp_client.call_tool("workspace", {"action": "get_features"})
    assert result.is_error is False
    assert len(script.requests) == 2


@pytest.mark.anyio
async def test_other_plane_errors_are_unchanged(plane, server):
    plane.use((404, None))
    async with Client(server) as mcp_client:
        with pytest.raises(ToolError) as exc:
            await mcp_client.call_tool("workspace", {"action": "get_features"})
    assert "404" in str(exc.value)
    assert "rate limit" not in str(exc.value)
