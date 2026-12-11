"""Plane's per-key rate limit, as a tool call meets it.

Plane self-hosted throttles each API key (60 requests a minute by default) and answers
429. The SDK turned that into a bare ``HTTP 429`` error. Here every SDK session of a
client gets one short retry honouring Retry-After, and a 429 that persists becomes a
tool error an agent can act on: how long to wait, and that this is not a sign-in issue.

The retry sits on the HTTP session, below the SDK, so it repeats one request rather than
a whole tool call: a tool that has already created something is never run twice. A
throttled request is refused before Plane runs it, so repeating even a POST is safe.
"""

from __future__ import annotations

import time
from typing import Any

import requests
from fastmcp.exceptions import ToolError
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Longest wait for the one retry: a tool call should stay quick, and a longer
# Retry-After is passed on to the agent instead.
RETRY_CAP_SECONDS = 3.0
DEFAULT_RETRY_AFTER_SECONDS = 1.0

_sleep = time.sleep  # replaced in tests


class PlaneRateLimited(ToolError):
    """Plane refused a request for the key's rate limit, after one retry."""

    def __init__(self, retry_after: int) -> None:
        super().__init__(f"Plane rate limit reached; wait {retry_after} seconds and retry.")
        self.retry_after = retry_after


def _retry_after(headers: Any) -> float | None:
    value = headers.get("Retry-After") if headers is not None else None
    try:
        return max(0.0, float(value)) if value is not None else None
    except ValueError:
        return None


class _OneShortRetry(Retry):
    """Retry a 429 once, any method, after min(Retry-After, cap) seconds; nothing else."""

    def sleep(self, response: Any = None) -> None:
        wait = _retry_after(getattr(response, "headers", None))
        _sleep(min(RETRY_CAP_SECONDS, DEFAULT_RETRY_AFTER_SECONDS if wait is None else wait))


def _retry() -> Retry:
    return _OneShortRetry(
        total=1,
        connect=0,
        read=False,
        other=0,
        status=1,
        status_forcelist=(429,),
        allowed_methods=None,
        respect_retry_after_header=False,
        raise_on_status=False,
    )


def _raise_if_throttled(response: requests.Response, *args: Any, **kwargs: Any) -> None:
    if response.status_code == 429:
        wait = _retry_after(response.headers)
        response.close()
        raise PlaneRateLimited(max(1, int((DEFAULT_RETRY_AFTER_SECONDS if wait is None else wait) + 0.999)))


def _sessions(root: Any) -> list[requests.Session]:
    """Every requests.Session reachable from a Plane SDK client's own objects."""
    found: list[requests.Session] = []
    seen: set[int] = set()
    stack = [root]
    while stack:
        obj = stack.pop()
        if id(obj) in seen:
            continue
        seen.add(id(obj))
        if isinstance(obj, requests.Session):
            found.append(obj)
        elif type(obj).__module__.startswith("plane.") and hasattr(obj, "__dict__"):
            stack.extend(vars(obj).values())
    return found


def harden(client: Any) -> Any:
    """Give each SDK session of `client` the 429 retry and the readable rate-limit error."""
    for session in _sessions(client):
        adapter = HTTPAdapter(max_retries=_retry())
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        session.hooks["response"].append(_raise_if_throttled)
    return client
