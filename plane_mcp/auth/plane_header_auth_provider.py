import hashlib
import os
import time
from collections import OrderedDict
from collections.abc import Callable
from email.utils import parsedate_to_datetime

import httpx
from fastmcp.server.auth import TokenVerifier
from fastmcp.server.auth.auth import AccessToken
from fastmcp.utilities.logging import get_logger
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend
from starlette.authentication import AuthenticationError
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse, Response

logger = get_logger(__name__)

DEFAULT_PLANE_BASE_URL = "https://api.plane.so"

# A key Plane confirmed is trusted this long without asking again. Plane self-hosted
# throttles each key (60/minute by default), so validating on every request spent
# that budget twice per tool call.
VALID_KEY_TTL_SECONDS = 300
# Past the TTL a key is revalidated; if Plane is throttled or down at that moment, a
# key confirmed within this window still passes. Only a 401/403 revokes it.
KNOWN_KEY_GRACE_SECONDS = 3600
MAX_CACHED_KEYS = 1024
# Retry-After sent to a client when Plane gave none (or an unusable one).
DEFAULT_RETRY_AFTER_SECONDS = 5
MAX_RETRY_AFTER_SECONDS = 120


class PlaneUnavailable(AuthenticationError):
    """Plane could not say whether a key is valid: throttled, erroring or unreachable.

    Never an authentication failure: answering 401 here makes clients discard a sign-in
    that is fine. The HTTP layer turns it into a 429 or 503 carrying Retry-After.
    """

    def __init__(self, status_code: int, retry_after: int) -> None:
        super().__init__(f"Plane unavailable for API key validation (HTTP {status_code}); retry in {retry_after}s")
        self.status_code = status_code
        self.retry_after = retry_after


def _retry_after_seconds(value: str | None) -> int:
    """A Retry-After header (seconds or HTTP date) as whole seconds, bounded and positive."""
    if value:
        try:
            seconds = float(value)
        except ValueError:
            try:
                seconds = parsedate_to_datetime(value).timestamp() - time.time()
            except (TypeError, ValueError):
                seconds = DEFAULT_RETRY_AFTER_SECONDS
        return max(1, min(MAX_RETRY_AFTER_SECONDS, int(seconds + 0.999)))
    return DEFAULT_RETRY_AFTER_SECONDS


def _on_auth_error(conn: HTTPConnection, exc: AuthenticationError) -> Response:
    if isinstance(exc, PlaneUnavailable):
        status = 429 if exc.status_code == 429 else 503
        return JSONResponse(
            {"error": "temporarily_unavailable", "error_description": str(exc)},
            status_code=status,
            headers={"Retry-After": str(exc.retry_after)},
        )
    return AuthenticationMiddleware.default_on_error(conn, exc)


class PlaneHeaderAuthProvider(TokenVerifier):
    def __init__(
        self,
        required_scopes: list[str] | None = None,
        timeout_seconds: int = 10,
        *,
        ttl_seconds: float = VALID_KEY_TTL_SECONDS,
        grace_seconds: float = KNOWN_KEY_GRACE_SECONDS,
        max_cached_keys: int = MAX_CACHED_KEYS,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        super().__init__(required_scopes=required_scopes)
        self.timeout_seconds = timeout_seconds
        self.ttl_seconds = ttl_seconds
        self.grace_seconds = grace_seconds
        self.max_cached_keys = max_cached_keys
        self._transport = transport
        self._clock = clock
        # sha256(key) -> when Plane last confirmed it. Never the key itself.
        self._valid_keys: OrderedDict[str, float] = OrderedDict()

    def get_middleware(self) -> list:
        # As the base class, but a PlaneUnavailable becomes 429/503 rather than an auth error.
        middleware = super().get_middleware()
        return [
            Middleware(AuthenticationMiddleware, backend=BearerAuthBackend(self), on_error=_on_auth_error)
            if m.cls is AuthenticationMiddleware
            else m
            for m in middleware
        ]

    def _remember(self, digest: str) -> None:
        self._valid_keys[digest] = self._clock()
        self._valid_keys.move_to_end(digest)
        while len(self._valid_keys) > self.max_cached_keys:
            self._valid_keys.popitem(last=False)

    def _confirmed_within(self, digest: str, seconds: float) -> bool:
        confirmed = self._valid_keys.get(digest)
        return confirmed is not None and self._clock() - confirmed < seconds

    async def _validate_api_key(self, token: str) -> bool:
        """Whether Plane accepts the key; raises PlaneUnavailable when Plane cannot say."""
        digest = hashlib.sha256(token.encode()).hexdigest()
        if self._confirmed_within(digest, self.ttl_seconds):
            self._valid_keys.move_to_end(digest)
            return True

        base_url = (os.getenv("PLANE_INTERNAL_BASE_URL") or os.getenv("PLANE_BASE_URL", DEFAULT_PLANE_BASE_URL)).rstrip(
            "/"
        )
        user_url = f"{base_url}/api/v1/users/me/"

        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds, transport=self._transport) as client:
                response = await client.get(
                    user_url,
                    headers={
                        "x-api-key": token,
                        "Content-Type": "application/json",
                    },
                )
        except httpx.RequestError as e:
            return self._unavailable(digest, 503, None, f"request failed: {e}")

        if response.status_code == 200:
            self._remember(digest)
            return True
        if response.status_code == 429 or response.status_code >= 500:
            return self._unavailable(
                digest, response.status_code, response.headers.get("retry-after"), str(response.status_code)
            )
        self._valid_keys.pop(digest, None)
        logger.warning("API key validation failed: %s", response.status_code)
        return False

    def _unavailable(self, digest: str, status_code: int, retry_after: str | None, detail: str) -> bool:
        if self._confirmed_within(digest, self.grace_seconds):
            logger.warning("API key revalidation unavailable (%s); accepting previously validated key", detail)
            return True
        logger.warning("API key validation unavailable (%s); answering %s, not 401", detail, status_code)
        raise PlaneUnavailable(status_code, _retry_after_seconds(retry_after))

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            from fastmcp.server.dependencies import get_http_headers

            headers = get_http_headers()

            if token:
                workspace_slug = headers.get("x-workspace-slug")
                if not workspace_slug:
                    logger.warning("x-api-key header found but x-workspace-slug is missing")
                    return None

                if not await self._validate_api_key(token):
                    logger.warning("API key validation against Plane API failed")
                    return None

                logger.info("API key validated successfully via Plane API")
                expires_at = int(time.time() + 3600)
                return AccessToken(
                    token=token,
                    client_id="api_key_header_user",
                    scopes=["read", "write"],
                    expires_at=expires_at,
                    claims={
                        "auth_method": "api_key_header",
                        "workspace_slug": workspace_slug,
                    },
                )
        except RuntimeError:
            # No active HTTP request available (e.g., stdio transport)
            logger.debug("No active HTTP request available for header check")
