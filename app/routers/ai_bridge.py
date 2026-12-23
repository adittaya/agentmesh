"""Platform front door for transparent universal API forwarding.

Client applications authenticate with a platform API key and address a
configured provider directly through ``{platform base}/v1/bridge/{provider}``.
Everything after the provider key — path, query string, body and supported
headers — is forwarded to that provider's configured base URL without schema
translation or capability checks.

Examples::

    POST {platform}/v1/bridge/openai/chat/completions
    POST {platform}/v1/bridge/gemini/models/gemini-helium:generateContent
    GET  {platform}/v1/bridge/openrouter/models?category=reasoning
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import bridge, catalog
from app.database import get_db
from app.security import require_api_scope

logger = logging.getLogger(__name__)

# HTTP methods supported both by FastAPI routing and httpx forwarding.
BRIDGE_METHODS = [
    "GET",
    "POST",
    "PUT",
    "PATCH",
    "DELETE",
    "HEAD",
    "OPTIONS",
    "TRACE",
    "PROPFIND",
    "PROPPATCH",
    "MKCOL",
    "COPY",
    "MOVE",
    "LOCK",
    "UNLOCK",
]
# API keys have no priority list: rotation is simple round-robin (with the
# model's RPM/RPD hints preferring accounts with remaining budget) or
# health-based. Unknown values fall back to round-robin.
ROTATIONS = frozenset({"round_robin", "health_based"})

router = APIRouter(
    prefix="/v1/bridge",
    tags=["Transparent API Bridge"],
    dependencies=[Depends(require_api_scope("ai_gateway"))],
)
DbDep = Annotated[AsyncSession, Depends(get_db)]


def _raw_suffix(request: Request) -> bytes:
    """Return the exact raw path after ``/v1/bridge/{provider_key}``."""

    raw = request.scope.get("raw_path")
    if isinstance(raw, bytes) and raw.startswith(b"/v1/bridge/"):
        rest = raw[len(b"/v1/bridge/") :]
        _provider, slash, suffix = rest.partition(b"/")
        return (b"/" + suffix) if slash else b""
    path = request.url.path
    prefix = "/v1/bridge/"
    if path.startswith(prefix):
        rest = path[len(prefix) :]
        _provider, slash, suffix = rest.partition("/")
        return ("/" + suffix).encode("latin-1") if slash else b""
    return b""


# A transparent pass-through has no fixed request/response schema; omitting it
# from OpenAPI also avoids duplicate operation IDs across HTTP methods.
@router.api_route("/{provider_key}", methods=BRIDGE_METHODS, include_in_schema=False)
@router.api_route("/{provider_key}/{path:path}", methods=BRIDGE_METHODS, include_in_schema=False)
async def bridge_forward(
    request: Request,
    provider_key: str,
    db: DbDep,
    principal: dict[str, object] = Depends(require_api_scope("ai_gateway")),
) -> object:
    """Forward an arbitrary request verbatim to a configured provider."""

    profile_id = principal.get("profile_id")
    if profile_id:
        profile = await catalog.get_profile(db, str(profile_id))
        expected = (
            profile.provider_key
            if profile is not None and profile.enabled and profile.model_id
            else None
        )
        if (
            not expected
            or catalog.normalized_provider_key(expected)
            != catalog.normalized_provider_key(provider_key)
        ):
            return JSONResponse(
                status_code=403,
                content={
                    "error": {
                        "message": "This bearer token is scoped to a different provider.",
                        "type": "bridge_error",
                        "code": "provider_not_allowed",
                    }
                },
            )

    suffix = _raw_suffix(request)
    # Preserve original header names (including provider-specific casing).
    headers = {
        name.decode("latin-1"): value.decode("latin-1")
        for name, value in request.headers.raw
    }
    content_length = request.headers.get("content-length")
    transfer_encoding = request.headers.get("transfer-encoding", "").lower()
    if content_length is not None:
        body: bytes | object = await request.body()
        body_for_quota = body
    elif "chunked" in transfer_encoding:
        body = request.stream()
        body_for_quota = b""
    else:
        body = b""
        body_for_quota = b""
    rotation = request.headers.get("x-agentmesh-routing", "").strip().lower()
    if rotation not in ROTATIONS:
        rotation = "round_robin"
    try:
        return await bridge.forward(
            db,
            provider_key=provider_key,
            path=suffix,
            raw_query=request.scope.get("query_string", b""),
            method=request.method,
            headers=headers,
            body=body,
            body_for_quota=body_for_quota,
            rotation=rotation,
            pinned_credential_id=request.headers.get("x-agentmesh-credential", "").strip(),
        )
    except bridge.BridgeError as exc:
        return JSONResponse(
            status_code=exc.status,
            content={"error": {"message": exc.message, "type": "bridge_error", "code": exc.code}},
        )
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.exception("Transparent bridge error for %s", provider_key)
        return JSONResponse(
            status_code=502,
            content={
                "error": {
                    "message": f"Bridge error: {exc}",
                    "type": "bridge_error",
                    "code": "internal_error",
                }
            },
        )
