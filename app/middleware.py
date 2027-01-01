"""HTTP middleware for proxy headers and basic in-process rate limiting."""

from __future__ import annotations

import time
from collections import defaultdict, deque
from typing import Callable

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

from app.config import settings


class TrustedProxyHeadersMiddleware(BaseHTTPMiddleware):
    """Respect X-Forwarded-* headers only from trusted proxy hosts.

    Starlette/FastAPI's ProxyHeadersMiddleware trusts all peers; this wrapper is
    conservative and keeps behaviour configurable for Render/Cloudflare setups.
    """

    async def dispatch(self, request: Request, call_next: Callable[[Request], Response]) -> Response:
        if settings.trust_proxy_headers:
            client_host = request.client.host if request.client else ""
            trusted = {
                item.strip()
                for item in (settings.trusted_proxy_hosts or "").split(",")
                if item.strip()
            }
            if client_host in trusted or "*" in trusted:
                forwarded_proto = request.headers.get("x-forwarded-proto")
                forwarded_host = request.headers.get("x-forwarded-host")
                if forwarded_proto:
                    request.scope["scheme"] = forwarded_proto.split(",")[0].strip()
                if forwarded_host:
                    host = forwarded_host.split(",")[0].strip()
                    if host:
                        server = request.scope.get("server") or ("", 0)
                        port = server[1] if len(server) > 1 else (443 if request.scope.get("scheme") == "https" else 80)
                        request.scope["headers"] = [
                            (k, v)
                            for (k, v) in request.scope.get("headers", [])
                            if k.lower() != b"host"
                        ] + [(b"host", host.encode("latin-1", errors="ignore"))]
                        if ":" in host and not host.endswith("]"):
                            try:
                                name, p = host.rsplit(":", 1)
                                request.scope["server"] = (name, int(p))
                            except Exception:
                                request.scope["server"] = (host, port)
                        else:
                            request.scope["server"] = (host, port)
        return await call_next(request)


class PathNormalizationMiddleware(BaseHTTPMiddleware):
    """Normalize incoming request paths so AI clients hit the right routes.

    - Strips trailing slashes (except the root ``/``).
    - Collapses accidental duplicate ``/v1/v1/`` segments to a single ``/v1/``.
    - Preserves profile-qualified ``/p/{project_id}/{profile_slug}/v1/...``
      structure and all other routes untouched.
    """

    _V1_DUPLICATE = __import__("re").compile(r"/v1/v1/")

    async def dispatch(self, request: Request, call_next: Callable[[Request], Response]) -> Response:
        path = request.url.path
        normalized = path

        # Collapse duplicate /v1/v1/ → /v1/ anywhere in the path.
        while "/v1/v1/" in normalized:
            normalized = self._V1_DUPLICATE.sub("/v1/", normalized)

        # Strip trailing slash (keep root "/").
        if len(normalized) > 1 and normalized.endswith("/"):
            normalized = normalized.rstrip("/")

        if normalized != path:
            request.scope["path"] = normalized
            # Rebuild raw_path so downstream routing matches the normalized path.
            raw = request.scope.get("raw_path")
            if isinstance(raw, bytes):
                query = b""
                if b"?" in raw:
                    raw, query = raw.split(b"?", 1)
                request.scope["raw_path"] = normalized.encode("latin-1") + (b"?" + query if query else b"")

        return await call_next(request)


class SimpleRateLimitMiddleware(BaseHTTPMiddleware):
    """Best-effort in-process rate limiting for API/integration endpoints.

    This is a lightweight production control to reduce abuse and accidental
    overload. It is **not** a distributed/global quota system: the counter
    lives in memory (a ``defaultdict(deque)``) and is independent per worker
    process. Behind multiple Render workers (or gunicorn/uvicorn processes),
    each process enforces its own limit, so the effective limit is
    ``limit × workers`` and a burst spread across processes is not counted
    once globally. Clients are keyed by client host plus API token (or
    ``anon`` when unauthenticated), so shared-IP NAT is handled per-token
    where a token is present.

    If a single global rate limit is required — for example Render running
    more than one worker — replace the in-memory ``self._events`` store with a
    Redis-backed store keyed by ``{bucket}:{client}:{token}`` with per-window
    expiry, or run a single worker process so the in-process limit is the
    global limit.
    """

    def __init__(self, app: ASGIApp, limit: int = 180, window_seconds: int = 60) -> None:
        super().__init__(app)
        self.limit = limit
        self.window_seconds = window_seconds
        self._events: dict[str, deque[float]] = defaultdict(deque)

    def _key(self, request: Request) -> str:
        auth = request.headers.get("authorization") or request.headers.get("x-api-key") or ""
        token_part = auth[-24:] if auth else "anon"
        client = request.client.host if request.client else "unknown"
        path = request.url.path
        bucket = "integrations" if "/api/v1/integrations/" in path else "api"
        return f"{bucket}:{client}:{token_part}"

    async def dispatch(self, request: Request, call_next: Callable[[Request], Response]) -> Response:
        path = request.url.path
        if not path.startswith("/api/v1/"):
            return await call_next(request)

        now = time.monotonic()
        key = self._key(request)
        events = self._events[key]
        cutoff = now - self.window_seconds
        while events and events[0] < cutoff:
            events.popleft()
        if len(events) >= self.limit:
            return JSONResponse(
                status_code=429,
                content={
                    "error": {
                        "code": "rate_limited",
                        "message": "Too many requests. Please retry shortly.",
                        "details": {"limit": self.limit, "window_seconds": self.window_seconds},
                    }
                },
                headers={"Retry-After": str(self.window_seconds)},
            )
        events.append(now)
        # Opportunistic cleanup to bound memory.
        if len(self._events) > 5000:
            stale_keys = [k for k, q in list(self._events.items())[:1000] if not q or q[-1] < cutoff]
            for k in stale_keys:
                self._events.pop(k, None)
        return await call_next(request)
