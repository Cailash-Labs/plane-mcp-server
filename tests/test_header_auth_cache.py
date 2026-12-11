"""API-key validation for the header endpoint: cached, and never a 401 for Plane's own trouble.

Plane self-hosted throttles each key (60/minute by default). Validating the key on every
request spent that budget twice per tool call, and a throttled validation answered 401 —
which MCP clients read as a dead sign-in. These tests pin the replacement behaviour
through the public interface: the HTTP status a client sees and how often Plane is asked.
"""

from __future__ import annotations

import httpx
import pytest
from fastmcp import FastMCP
from starlette.testclient import TestClient

from plane_mcp.auth import PlaneHeaderAuthProvider

INIT = {
    "jsonrpc": "2.0",
    "method": "initialize",
    "id": 1,
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
}
ACCEPT = "application/json, text/event-stream"


class FakePlane:
    """Answers /api/v1/users/me/ with a scripted sequence of statuses, counting calls."""

    def __init__(self, *statuses: int | Exception, retry_after: str | None = None):
        self.statuses = list(statuses)
        self.retry_after = retry_after
        self.calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if isinstance(status, Exception):
            raise status
        headers = {"Retry-After": self.retry_after} if status == 429 and self.retry_after else {}
        return httpx.Response(status, json={"id": "u1"} if status == 200 else {"detail": "x"}, headers=headers)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


_open: list[TestClient] = []


@pytest.fixture(autouse=True)
def _close_clients():
    yield
    while _open:
        _open.pop().__exit__(None, None, None)


def make_client(plane: FakePlane, clock: Clock | None = None, **kwargs) -> tuple[TestClient, PlaneHeaderAuthProvider]:
    """A running header-auth app (lifespan started, as in production) and its provider."""
    provider = PlaneHeaderAuthProvider(
        required_scopes=["read", "write"],
        transport=httpx.MockTransport(plane),
        clock=clock or Clock(),
        **kwargs,
    )
    mcp = FastMCP("t", auth=provider)
    client = TestClient(mcp.http_app(stateless_http=True), raise_server_exceptions=False)
    client.__enter__()
    _open.append(client)
    return client, provider


def post(client: TestClient, key: str | None = "plane_api_key_1", slug: str | None = "ws"):
    headers = {"accept": ACCEPT}
    if key:
        headers["authorization"] = f"Bearer {key}"
    if slug:
        headers["x-workspace-slug"] = slug
    return client.post("/mcp", json=INIT, headers=headers)


def test_valid_key_initializes():
    client, _ = make_client(FakePlane(200))
    assert post(client).status_code == 200


def test_missing_key_is_401():
    plane = FakePlane(200)
    client, _ = make_client(plane)
    assert post(client, key=None).status_code == 401
    assert plane.calls == 0


def test_missing_workspace_slug_is_401():
    client, _ = make_client(FakePlane(200))
    assert post(client, slug=None).status_code == 401


def test_invalid_key_is_401():
    client, _ = make_client(FakePlane(401))
    assert post(client).status_code == 401


def test_forbidden_key_is_401():
    client, _ = make_client(FakePlane(403))
    assert post(client).status_code == 401


def test_successful_validation_is_cached():
    plane = FakePlane(200)
    client, _ = make_client(plane)
    for _ in range(5):
        assert post(client).status_code == 200
    assert plane.calls == 1


def test_cache_is_per_key():
    plane = FakePlane(200)
    client, _ = make_client(plane)
    post(client, key="key_a")
    post(client, key="key_b")
    post(client, key="key_a")
    assert plane.calls == 2


def test_cache_expires_after_ttl():
    plane = FakePlane(200)
    clock = Clock()
    client, _ = make_client(plane, clock)
    post(client)
    clock.now += 299
    post(client)
    assert plane.calls == 1
    clock.now += 2
    post(client)
    assert plane.calls == 2


def test_revalidation_401_invalidates_cached_key():
    plane = FakePlane(200, 401)
    clock = Clock()
    client, _ = make_client(plane, clock)
    assert post(client).status_code == 200
    clock.now += 301
    assert post(client).status_code == 401
    # Revoked: the stale entry is gone, so a later throttle cannot let it back in.
    plane.statuses = [429]
    assert post(client).status_code == 429


def test_cache_stores_no_raw_key():
    client, provider = make_client(FakePlane(200))
    post(client, key="plane_api_super_secret")
    assert "plane_api_super_secret" not in repr(provider._valid_keys)


def test_cache_is_bounded():
    plane = FakePlane(200)
    client, provider = make_client(plane, max_cached_keys=3)
    for i in range(5):
        post(client, key=f"k{i}")
    assert len(provider._valid_keys) == 3
    post(client, key="k0")  # evicted, so validated again
    assert plane.calls == 6


def test_throttled_validation_of_unknown_key_is_429_not_401():
    client, _ = make_client(FakePlane(429, retry_after="17"))
    response = post(client)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "17"


def test_throttled_validation_without_retry_after_still_says_when():
    client, _ = make_client(FakePlane(429))
    response = post(client)
    assert response.status_code == 429
    assert int(response.headers["retry-after"]) > 0


@pytest.mark.parametrize("failure", [500, 502, 503, httpx.ConnectTimeout("t"), httpx.ConnectError("c")])
def test_plane_down_for_unknown_key_is_503_not_401(failure):
    client, _ = make_client(FakePlane(failure))
    response = post(client)
    assert response.status_code == 503
    assert int(response.headers["retry-after"]) > 0


@pytest.mark.parametrize("failure", [429, 503, httpx.ReadTimeout("t")])
def test_known_key_passes_when_revalidation_is_throttled_or_down(failure):
    plane = FakePlane(200, failure)
    clock = Clock()
    client, _ = make_client(plane, clock)
    assert post(client).status_code == 200
    clock.now += 301  # past the TTL: revalidation is attempted and fails transiently
    assert post(client).status_code == 200
    assert plane.calls == 2


def test_rapid_burst_never_yields_401_once_validated():
    plane = FakePlane(200, 429)
    client, _ = make_client(plane)
    statuses = {post(client).status_code for _ in range(70)}
    assert statuses == {200}
    assert plane.calls == 1
