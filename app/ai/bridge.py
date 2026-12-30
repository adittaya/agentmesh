"""Transparent universal API forwarding bridge.

This engine is deliberately independent of model discovery, the catalog, the
capability registry and model profiles. Its only job is to carry an arbitrary
HTTP request to an administrator-configured provider base URL using that
provider's own credential convention, and return the provider's original
response (status, headers, body and streaming protocol) unchanged.

Design rules:

* **The provider API is the source of truth.** Paths, query strings, JSON
  fields (including unknown or future ones), multipart/binary bodies, headers,
  streaming formats and error responses are passed through verbatim.
* **Base URL is fundamental.** Every provider has its own configured base URL;
  the request path is appended relative to it. No provider-specific path or
  payload convention is assumed.
* **No capability or catalog gate.** A failed scan, an unknown model, an
  unknown endpoint or an unrecognised capability never blocks forwarding.
* **Strict credential isolation.** Only credentials belonging to the target
  provider are ever attached. Cross-provider fallback happens only when the
  administrator explicitly lists compatible fallback providers, and each
  fallback uses its own provider's base URL and credentials.
* **Safe retries.** Only auth/quota rejections (401/403/429) and idempotent
  methods on transient failures may rotate to another account. Once a response
  starts streaming, no retry is ever attempted.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import catalog, limits, quota
from app.ai.adapters import ProviderCallError, retry_after_seconds
from app.ai.discovery import auth_headers
from app.ai.models import AIProviderCredential
from app.ai.registry import ProviderSpec
from app.ai.routing import RoutingError, apply_quota_state, mark_success, select_credential
from app.security import decrypt_secret

logger = logging.getLogger(__name__)

BRIDGE_TIMEOUT = 90.0
MAX_BRIDGE_ATTEMPTS = 4
IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE", "TRACE"})
REJECTED_BEFORE_PROCESSING = frozenset({401, 403, 429})

# Headers that belong to the transport hop or to the platform's own control
# plane and must never be sent to an upstream provider.
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)
_STRIP_REQUEST_HEADERS = _HOP_BY_HOP | frozenset(
    {
        "host",
        "content-length",
        "cookie",
        "set-cookie",
        "x-csrf-token",
        "cf-connecting-ip",
        "cf-ray",
        "cf-ipcountry",
    }
)
_STRIP_AUTH_HEADERS = frozenset(
    {
        "authorization",
        "x-api-key",
        "x-goog-api-key",
        "x-auth-token",
        "api-key",
    }
)
_METADATA_HOSTS = frozenset({"169.254.169.254", "metadata.google.internal", "metadata.goog"})
# Query parameters used by some providers for inline authentication. They are
# replaced by the platform-managed credential header so no caller-supplied or
# stale key reaches the provider.
_AUTH_QUERY_PARAMS = frozenset({"key", "api_key", "api-key", "access_token"})


class BridgeError(Exception):
    """A bridge-level failure (not a provider response)."""

    def __init__(self, status: int, message: str, code: str = "bridge_error") -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


def validate_base_url(raw: str) -> str:
    """Validate an administrator-configured provider base URL."""

    url = (raw or "").strip()
    if not url:
        raise BridgeError(400, "The provider has no configured base URL.", "missing_base_url")
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise BridgeError(400, f"Invalid provider base URL: {exc}", "invalid_base_url") from exc
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise BridgeError(400, "Provider base URL must be an absolute http(s) URL.", "invalid_base_url")
    if parts.username or parts.password:
        raise BridgeError(400, "Provider base URL must not embed credentials.", "invalid_base_url")
    if parts.hostname.lower() in _METADATA_HOSTS:
        raise BridgeError(400, "Cloud metadata endpoints are not allowed as provider base URLs.", "blocked_base_url")
    return url.rstrip("/")


def _decode_raw(value: bytes) -> str:
    return value.decode("latin-1")


def build_target_url(base_url: str, raw_suffix: bytes, raw_query: bytes, spec: ProviderSpec) -> str:
    """Join the configured base URL with the caller's exact path and query.

    The suffix is taken from ``scope['raw_path']`` so percent-encoding, colon
    action segments (``:generateContent``) and slashes are kept byte-for-byte.
    The raw query string is appended without reparsing or reordering.
    """

    target = validate_base_url(base_url)
    suffix = _decode_raw(raw_suffix or b"")
    if not suffix:
        suffix = "/"
    elif not suffix.startswith("/"):
        suffix = "/" + suffix
    query = _decode_raw(raw_query or b"")
    # For Gemini-style key auth, strip an inline key query parameter so the
    # provider sees exactly one credential — the platform-managed header.
    if query and spec.auth_header.lower() == "x-goog-api-key":
        parts = [part for part in query.split("&") if part.split("=", 1)[0].lower() not in _AUTH_QUERY_PARAMS]
        query = "&".join(parts)
    return f"{target}{suffix}" + (f"?{query}" if query else "")


def forward_headers(
    spec: ProviderSpec, incoming: dict[str, str], api_key: str
) -> dict[str, str]:
    """Copy caller headers verbatim except transport/platform/auth headers."""

    stripped_auth = {name.lower() for name in _STRIP_AUTH_HEADERS}
    stripped_auth.add(spec.auth_header.lower())
    headers: dict[str, str] = {}
    for name, value in incoming.items():
        lower = name.lower()
        if (
            lower in _STRIP_REQUEST_HEADERS
            or lower in stripped_auth
            or lower.startswith("x-agentmesh-")
            or lower.startswith("x-forwarded-")
        ):
            continue
        # KEEP original casing for provider-specific and unknown headers.
        headers[name] = value
    # Provider-required defaults (e.g. anthropic-version) may be overridden by
    # the caller; the credential itself always wins.
    for name, value in spec.extra_headers.items():
        headers.setdefault(name, value)
    headers.update(auth_headers(spec, api_key))
    return headers


def response_headers(upstream: httpx.Response) -> dict[str, str]:
    """Preserve provider response headers, dropping only hop-by-hop fields."""

    return {
        name: value
        for name, value in upstream.headers.items()
        if name.lower() not in _HOP_BY_HOP and name.lower() != "content-length"
    }


def _stream_response(upstream: httpx.Response, client: httpx.AsyncClient, method: str) -> Response:
    headers = response_headers(upstream)
    # Raw bytes are forwarded unchanged, so an upstream Content-Length remains
    # accurate and is preserved whenever the provider supplied one.
    content_length = upstream.headers.get("content-length")
    if content_length is not None:
        headers["content-length"] = content_length
    if method == "HEAD" or upstream.status_code in {204, 304}:
        # No response body is permitted by HTTP for these responses.
        return Response(content=b"", status_code=upstream.status_code, headers=headers)

    async def _body() -> AsyncIterator[bytes]:
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(
        _body(),
        status_code=upstream.status_code,
        headers=headers,
        background=None,
    )


def _compatible_fallback(primary: ProviderSpec, candidate: ProviderSpec, path: str) -> bool:
    """Whether a configured fallback provider can serve the same API call."""

    if primary.key == candidate.key:
        return False
    if ":" in path and primary.adapter != candidate.adapter:
        return False  # e.g. Gemini's :generateContent action syntax
    if primary.adapter == candidate.adapter:
        return True
    # OpenAI-compatible endpoints share path/body conventions; other protocol
    # families are never mixed implicitly.
    return {primary.adapter, candidate.adapter} == {"openai_compatible"}


async def _fallback_keys(db: AsyncSession, provider_key: str) -> list[str]:
    config = await catalog.get_provider_config(db, provider_key)
    if config is None:
        return []
    settings = catalog.loads(config.config_json, {})
    raw = settings.get("fallback_providers")
    if isinstance(raw, str):
        items: list[Any] = raw.split(",")
    elif isinstance(raw, list):
        items = raw
    else:
        return []
    return [catalog.normalized_provider_key(str(item)) for item in items if str(item).strip()]


def _model_hint(path: str, body: bytes, spec: ProviderSpec) -> str:
    """Best-effort model id for per-(credential, model) quota accounting.

    This never blocks a request: when no model can be identified, the bridge
    simply has no (credential, model) quota row to reserve and forwards freely.
    """

    candidate = ""
    if spec.adapter == "gemini":
        segment = path.split(":", 1)[0].rstrip("/").rsplit("/", 1)[-1]
        if segment.startswith("models/"):
            segment = segment[len("models/") :]
        if segment:
            candidate = segment
    if not candidate and body:
        try:
            payload = json.loads(body)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            model = payload.get("model")
            if isinstance(model, str) and model.strip():
                candidate = model.strip()
    return candidate


async def _quota_model(db: AsyncSession, provider_key: str, hint: str) -> Any:
    if not hint:
        return None
    models = await catalog.list_models(db)
    for row in models:
        if row.provider_key == provider_key and row.provider_model_id in {hint, f"models/{hint}"}:
            return row
    return None


async def _attempt(
    db: AsyncSession,
    *,
    spec: ProviderSpec,
    base_url: str,
    credential: AIProviderCredential,
    method: str,
    path: str,
    raw_query: bytes,
    headers: dict[str, str],
    body: bytes | AsyncIterator[bytes],
    body_for_quota: bytes,
    park_hinted: bool = False,
) -> tuple[Response | None, Response | None, str, str]:
    """Send one request with one credential.

    Returns ``(response_to_send, provider_error_response, retry_reason, category)``.
    Provider HTTP error responses are built verbatim so that if every retry
    fails the bridge can return the last original provider error unchanged.
    """

    model = await _quota_model(db, spec.key, _model_hint(path, body_for_quota, spec))
    reserved_model = model
    if model is not None:
        wait_rounds = 0
        while True:
            reserved, reason = await limits.reserve_quota(db, credential.id, model.id)
            if reserved:
                break
            if reason in ("rpm", "tpm", "concurrency") and wait_rounds < 3:
                wait_rounds += 1
                wait_for = await limits.quota_retry_after_seconds(
                    db, credential.id, model.id, reason
                )
                wait_for = min(max(float(wait_for), 0.05), 65.0)
                before_wait = time.monotonic()
                await asyncio.sleep(wait_for)
                if (
                    time.monotonic() - before_wait < min(wait_for, 0.05)
                    and wait_for > 0.05
                ):
                    return None, None, f"quota:{reason}", ""
                continue
            return None, None, f"quota:{reason or 'disabled'}", ""

    api_key = decrypt_secret(credential.secret_encrypted)
    target = build_target_url(base_url, path.encode("latin-1"), raw_query, spec)
    forwarded = forward_headers(spec, headers, api_key)
    client = httpx.AsyncClient(timeout=BRIDGE_TIMEOUT, follow_redirects=False, trust_env=False)
    upstream: httpx.Response | None = None
    try:
        request = client.build_request(method, target, headers=forwarded, content=body)
        upstream = await client.send(request, stream=True)
        status = upstream.status_code
        if status < 400:
            await mark_success(db, credential)
            if reserved_model is not None:
                await limits.reconcile_quota(
                    db,
                    credential.id,
                    reserved_model.id,
                    reserved_tokens=0,
                    actual_tokens=None,
                    release_concurrency=True,
                    succeeded=True,
                    rate_limited=False,
                    provider_key=spec.key,
                )
            return _stream_response(upstream, client, method), None, "", ""
        # Only provider error bodies (never successful streams) are collected,
        # so health classification can read them and the exact bytes are still
        # returned verbatim to the caller.
        error_chunks = [chunk async for chunk in upstream.aiter_raw()]
        error_bytes = b"".join(error_chunks)
        error_text = error_bytes.decode("utf-8", errors="replace")
        error = ProviderCallError(
            error_text[:500] or f"Provider returned HTTP {status}.",
            status_code=status,
            code=f"http_{status}",
            retry_after=retry_after_seconds(upstream.headers.get("retry-after")),
        )
        decision = quota.classify_error(error)
        await apply_quota_state(
            db, credential, decision, error, instance_id=None,
            model_id=model.id if model else None,
        )
        if reserved_model is not None:
            await limits.reconcile_quota(
                db,
                credential.id,
                reserved_model.id,
                reserved_tokens=0,
                actual_tokens=None,
                release_concurrency=True,
                succeeded=False,
                rate_limited=decision.category in (
                    quota.RPM, quota.TPM, quota.DAILY, quota.MONTHLY
                ),
                provider_key=spec.key,
            )
        error_headers = response_headers(upstream)
        content_length = upstream.headers.get("content-length")
        if content_length is not None:
            error_headers["content-length"] = content_length
        error_response = Response(content=error_bytes, status_code=status, headers=error_headers)
        await upstream.aclose()
        await client.aclose()
        if status in REJECTED_BEFORE_PROCESSING and decision.rotate:
            return None, error_response, "auth_or_quota", decision.category
        if status == 429 and decision.scope == "account":
            return None, error_response, "account_limit", decision.category
        if status == 429 and decision.category in (quota.RPM, quota.TPM):
            return None, error_response, "same_key_retry", decision.category
        if status >= 500 and method.upper() in IDEMPOTENT_METHODS:
            return None, error_response, "transient", decision.category
        return error_response, None, "", decision.category
    except (httpx.HTTPError, OSError) as exc:
        await client.aclose()
        error = ProviderCallError(str(exc), code="transport_error", retryable=True)
        decision = quota.classify_error(error)
        await apply_quota_state(
            db, credential, decision, error, instance_id=None, model_id=model.id if model else None
        )
        if reserved_model is not None:
            await limits.reconcile_quota(
                db,
                credential.id,
                reserved_model.id,
                reserved_tokens=0,
                actual_tokens=None,
                release_concurrency=True,
                succeeded=False,
                rate_limited=False,
                provider_key=spec.key,
            )
        if method.upper() in IDEMPOTENT_METHODS:
            return None, None, "transport", decision.category
        logger.warning("Bridge transport error for %s %s: %s", method, spec.key, exc)
        return None, None, "transport_fatal", decision.category
    except Exception:
        await client.aclose()
        if upstream is not None:
            await upstream.aclose()
        raise


async def forward(
    db: AsyncSession,
    *,
    provider_key: str,
    path: bytes,
    raw_query: bytes,
    method: str,
    headers: dict[str, str],
    body: bytes | AsyncIterator[bytes],
    body_for_quota: bytes,
    rotation: str = "round_robin",
    pinned_credential_id: str = "",
) -> Response:
    """Forward an arbitrary HTTP request transparently to *provider_key*."""

    key = catalog.normalized_provider_key(provider_key)
    spec = await catalog.resolve_provider(db, key)
    if spec is None:
        raise BridgeError(404, f"Provider '{key}' is not configured.", "provider_not_found")
    base_url = (await catalog.effective_urls(db, key))[0] if key in catalog.PROVIDERS else spec.base_url
    validate_base_url(base_url)
    method = method.upper()
    suffix = _decode_raw(path)

    # Ordered provider chain: the requested provider first; compatible
    # fallbacks only if explicitly configured on that provider.
    chain: list[tuple[ProviderSpec, str]] = [(spec, base_url)]
    for fallback_key in await _fallback_keys(db, key):
        fallback_spec = await catalog.resolve_provider(db, fallback_key)
        if fallback_spec is None:
            continue
        fallback_base = (
            (await catalog.effective_urls(db, fallback_key))[0]
            if fallback_key in catalog.PROVIDERS
            else fallback_spec.base_url
        )
        try:
            validate_base_url(fallback_base)
        except BridgeError:
            continue
        if _compatible_fallback(spec, fallback_spec, suffix):
            chain.append((fallback_spec, fallback_base))

    last_error: str = ""
    last_provider_response: Response | None = None
    no_credentials = False
    quota_blocked = False
    # A streamed request body cannot be replayed across accounts; such requests
    # use exactly one attempt instead of risking a truncated upload.
    single_pass = not isinstance(body, (bytes, bytearray))
    # When a provider project is active, never switch credentials between
    # attempts: that would cross project boundaries and circumvent per-project
    # limits. One attempt only; the caller gets the provider's response
    # directly.
    max_attempts = 1 if single_pass or pinned_credential_id else MAX_BRIDGE_ATTEMPTS
    for current_spec, current_base in chain:
        tried: set[str] = set()
        # Best-effort model id for per-(credential, model) quota accounting.
        # Never blocks anything.
        hint_model = (
            await _quota_model(
                db, current_spec.key, _model_hint(suffix, body_for_quota, current_spec)
            )
            if not pinned_credential_id
            else None
        )
        if pinned_credential_id:
            pinned = await db.get(AIProviderCredential, pinned_credential_id)
            if (
                pinned is None
                or pinned.project_id != catalog.get_project_id(db)
                or pinned.provider_key != current_spec.key
            ):
                if current_spec.key == key:
                    raise BridgeError(
                        400,
                        "The pinned API key does not belong to this provider.",
                        "invalid_pinned_credential",
                    )
                continue
            credential = pinned
            if not credential.enabled or credential.status == "invalid":
                raise BridgeError(400, "The pinned API key is unavailable.", "pinned_credential_unavailable")
        key_rounds = 1 if pinned_credential_id else max_attempts
        for _ in range(key_rounds):
            if pinned_credential_id:
                credential = pinned
            else:
                try:
                    credential = await select_credential(
                        db,
                        current_spec.key,
                        rotation,
                        exclude=tried,
                        model_id=hint_model.id if hint_model is not None else None,
                    )
                except RoutingError:  # no eligible key for this provider
                    no_credentials = True
                    break
            # Transient failures retry on the SAME key. A key is only rotated
            # when its successful RPD budget is exhausted (or the key itself
            # is invalid/unusable). Local RPM/TPM/concurrency windows are
            # waited for inside _attempt and never cause key rotation.
            same_key_attempts = 1 if single_pass else 4
            for attempt in range(same_key_attempts):
                response, provider_error, reason, category = await _attempt(
                    db,
                    spec=current_spec,
                    base_url=current_base,
                    credential=credential,
                    method=method,
                    path=suffix,
                    raw_query=raw_query,
                    headers=headers,
                    body=body,
                    body_for_quota=body_for_quota,
                )
                if provider_error is not None:
                    last_provider_response = provider_error
                if response is not None:
                    return response
                if reason.startswith("quota:"):
                    quota_reason = reason.split(":", 1)[1]
                    quota_blocked = True
                    if quota_reason in ("rpd", "disabled"):
                        tried.add(credential.id)
                        break  # explicit RPD rotation / disabled key
                    # RPM/TPM/concurrency window still closed: do not rotate.
                    attempt = same_key_attempts
                    break
                if reason == "same_key_retry":
                    # Provider RPM/TPM throttle: wait on the same key only.
                    if attempt + 1 >= same_key_attempts:
                        break
                    retry_after = None
                    if provider_error is not None:
                        retry_after = retry_after_seconds(
                            provider_error.headers.get("retry-after")
                        )
                    delay = min(max(float(retry_after or 1.0), 0.05), 60.0)
                    before_wait = time.monotonic()
                    await asyncio.sleep(delay)
                    if (
                        time.monotonic() - before_wait < min(delay, 0.05)
                        and delay > 0.05
                    ):
                        break
                    continue
                if reason == "auth_or_quota":
                    # Explicit rotation trigger (RPD daily exhaustion or
                    # invalid key): try another key when permitted.
                    tried.add(credential.id)
                    if single_pass:
                        attempt = same_key_attempts
                    break
                if reason == "account_limit":
                    # Key rotation cannot clear a provider account limit. Move
                    # to the next explicitly configured provider fallback.
                    break
                if reason in ("transient", "transport"):
                    # Temporary traffic/transport failure: retry the same key.
                    if attempt + 1 >= same_key_attempts:
                        break
                    before_wait = time.monotonic()
                    await asyncio.sleep(0.05)
                    if time.monotonic() - before_wait < 0.01:
                        break
                    continue
                if reason == "transport_fatal":
                    last_error = "The upstream provider could not be reached."
                    break
                # Verbatim provider response (permanent/error) was returned.
                if provider_error is not None:
                    return provider_error
                break
            if reason == "account_limit":
                break
            if reason == "transport_fatal":
                break
            if single_pass or pinned_credential_id:
                break
            # Otherwise continue the key loop (only reached after an explicit
            # RPD/invalid rotation or a skipped key).
            if reason.startswith("quota:") and reason.split(":", 1)[1] not in ("rpd", "disabled"):
                break
            if reason == "same_key_retry" or reason in ("transient", "transport"):
                # Same-key retry budget exhausted: surface the provider
                # response instead of rotating keys.
                break

    # Never rewrite a provider's HTTP error response as a bridge error.
    if last_provider_response is not None:
        return last_provider_response
    if quota_blocked:
        raise BridgeError(429, "All accounts have reached their configured quota for this model.", "quota_exhausted")
    if last_error:
        raise BridgeError(502, last_error, "upstream_unavailable")
    if no_credentials:
        raise BridgeError(503, f"No active API key is configured for provider '{key}'.", "credential_unavailable")
    raise BridgeError(502, "The upstream provider did not return a response.", "upstream_unavailable")
