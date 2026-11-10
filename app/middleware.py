"""Small ASGI middleware helpers.

Starlette no longer ships a proxy-header middleware in every version, and the
application needs the forwarded host as well as the forwarded scheme so that
generated download links are correct behind Nginx/Cloudflare.  This middleware
only trusts headers when the direct peer is an explicitly trusted proxy.
"""

from __future__ import annotations

import re
from typing import Any

_HEADER_SAFE = re.compile(r"^[A-Za-z0-9.\-:\[\]]+$")


class TrustedProxyHeadersMiddleware:
    """Apply X-Forwarded-Proto / -Host / -For from trusted peers only."""

    def __init__(self, app: Any, trusted_hosts: list[str] | None = None) -> None:
        self.app = app
        self.trusted_hosts = set(trusted_hosts or ["127.0.0.1", "::1"])

    @staticmethod
    def _first(value: bytes) -> str:
        return value.decode("latin-1").split(",", 1)[0].strip()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        peer = client[0] if client else None
        if peer not in self.trusted_hosts:
            await self.app(scope, receive, send)
            return

        forwarded_proto = None
        forwarded_host = None
        forwarded_for = None
        for name, value in scope.get("headers", []):
            lowered = name.lower()
            if lowered == b"x-forwarded-proto":
                forwarded_proto = self._first(value)
            elif lowered == b"x-forwarded-host":
                forwarded_host = self._first(value)
            elif lowered == b"x-forwarded-for":
                forwarded_for = self._first(value)

        if forwarded_proto in {"http", "https", "ws", "wss"}:
            scope["scheme"] = forwarded_proto

        if forwarded_host and _HEADER_SAFE.match(forwarded_host):
            headers = [
                (name, value)
                for name, value in scope.get("headers", [])
                if name.lower() != b"host"
            ]
            headers.append((b"host", forwarded_host.encode("latin-1")))
            scope["headers"] = headers

        if forwarded_for and _HEADER_SAFE.match(forwarded_for):
            scope["client"] = (forwarded_for, client[1] if client else 0)

        await self.app(scope, receive, send)
