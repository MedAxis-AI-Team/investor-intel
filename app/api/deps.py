from __future__ import annotations

import hmac
from collections.abc import Callable
from typing import TypeVar

from fastapi import Depends, Header, Request, Response, status
from fastapi import HTTPException

from app.config import Settings, get_settings
from app.infra.rate_limit import InMemoryFixedWindowRateLimiter, RateLimitConfig
from app.models.common import ApiResponse

T = TypeVar("T")


def ok(request: Request, data: T) -> ApiResponse[T]:
    """Wrap a successful service result in the standard ApiResponse envelope."""
    return ApiResponse(success=True, request_id=getattr(request.state, "request_id", None), data=data)


def _client_ip(request: Request) -> str:
    if request.client is None:
        return "unknown"
    return request.client.host


def _get_limiter(request: Request) -> InMemoryFixedWindowRateLimiter:
    limiter = getattr(request.app.state, "rate_limiter", None)
    if limiter is None:
        limiter = InMemoryFixedWindowRateLimiter()
        request.app.state.rate_limiter = limiter
    return limiter


def rate_limit(route_id: str) -> Callable[[Request, Response, Settings], None]:
    def _dependency(request: Request, response: Response, settings: Settings = Depends(get_settings)) -> None:
        limiter = _get_limiter(request)
        ip = _client_ip(request)
        key = f"{route_id}:{ip}"
        cfg = RateLimitConfig(
            window_seconds=int(settings.rate_limit_window_seconds),
            max_requests=int(settings.rate_limit_max_requests),
        )
        result = limiter.check(key=key, config=cfg)

        response.headers["X-RateLimit-Remaining"] = str(result.remaining)
        response.headers["X-RateLimit-Reset"] = str(result.reset_in_seconds)

        if not result.allowed:
            response.headers["Retry-After"] = str(result.reset_in_seconds)
            raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="rate_limited")

    return _dependency


def require_api_key(
    x_api_key: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> None:
    """Reject requests without the shared secret. Disabled only when API_KEY is unset (dev/test)."""
    if not settings.api_key:
        return
    # Compare bytes: compare_digest raises TypeError on non-ASCII str, which would turn a bad header into a 500.
    # Strip the configured key: a pasted trailing newline/space would otherwise cause permanent 401s.
    expected = settings.api_key.strip().encode("utf-8")
    if not x_api_key or not hmac.compare_digest(x_api_key.strip().encode("utf-8"), expected):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="unauthorized")
