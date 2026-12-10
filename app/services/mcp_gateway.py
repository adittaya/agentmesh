"""Gateway helpers for calling upstream MCP-style HTTP services and configured APIs.

All upstream credentials are loaded from encrypted integration config and never
returned to MCP clients.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from app.config import settings
from app.exceptions import AppError
from app.models import Integration
from app.security import decrypt_secret


class IntegrationNotReady(AppError):
    status_code = 409
    code = "integration_not_ready"


class UpstreamServiceError(AppError):
    status_code = 502
    code = "upstream_service_error"


# Server-side requests must never reach internal services or cloud metadata.
_BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(value)
    for value in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "::/128",
        "fc00::/7",
        "fe80::/10",
    )
)
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _loopback_allowed(scheme: str, host: str) -> bool:
    # Loopback targets are a local-development convenience only.
    return (
        scheme == "http"
        and host in _LOOPBACK_HOSTS
        and settings.environment.lower() != "production"
    )


def _reject_unsafe_address(address: ipaddress._BaseAddress, scheme: str, host: str) -> None:
    if any(address in network for network in _BLOCKED_NETWORKS) and not _loopback_allowed(
        scheme, host
    ):
        raise IntegrationNotReady(
            "Upstream URLs pointing at private or link-local addresses are not allowed.",
            status_code=400,
            code="unsafe_upstream_url",
        )


async def assert_safe_upstream_url(url: str) -> str:
    """Validate an outbound URL before attaching server-side credentials."""

    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
        raise IntegrationNotReady(
            "Upstream URL must be a plain http(s) URL without credentials.",
            status_code=400,
            code="invalid_upstream_url",
        )

    try:
        address: ipaddress._BaseAddress | None = ipaddress.ip_address(host)
    except ValueError:
        address = None

    if address is not None:
        _reject_unsafe_address(address, scheme, host)
    else:
        if scheme == "http" and not _loopback_allowed(scheme, host):
            raise IntegrationNotReady(
                "Upstream URLs must use HTTPS unless targeting a local loopback service.",
                status_code=400,
                code="unsafe_upstream_url",
            )
        # Resolve DNS before connecting so a hostname pointing at an internal
        # or metadata address cannot smuggle server-side credentials there.
        try:
            infos = await asyncio.to_thread(
                socket.getaddrinfo, host, None, socket.SOCK_STREAM
            )
        except OSError:
            infos = []
        for info in infos:
            try:
                resolved = ipaddress.ip_address(info[4][0])
            except ValueError:
                continue
            _reject_unsafe_address(resolved, scheme, host)
    return url


def load_config(integration: Integration) -> dict[str, Any]:
    if not integration.config_encrypted:
        return {}
    try:
        data = json.loads(decrypt_secret(integration.config_encrypted))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def require_enabled(integration: Integration | None, name: str) -> Integration:
    if integration is None:
        raise IntegrationNotReady(f"{name} integration is not registered.")
    if not integration.enabled:
        raise IntegrationNotReady(f"{name} integration is disabled. Enable it in MCP Connections.")
    return integration


def _normalize_allowed_tools(value: Any) -> set[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",")]
    elif isinstance(value, list):
        items = [str(part).strip() for part in value]
    else:
        return None
    allowed = {item for item in items if item}
    return allowed or None


def _decode_mcp_response(response: httpx.Response) -> dict[str, Any]:
    """Decode a JSON or Server-Sent Events MCP response into one JSON object."""

    headers = getattr(response, "headers", None) or {}
    content_type = str(headers.get("content-type", "")).lower()
    if "text/event-stream" in content_type:
        payload: dict[str, Any] = {}
        for line in response.text.splitlines():
            if not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if not raw or raw == "[DONE]":
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if isinstance(event, dict) and ("result" in event or "error" in event):
                payload = event
        return payload or {"raw": response.text[:4_000_000]}
    try:
        data = response.json()
    except ValueError:
        # Some upstreams (Colab execute_code) stream concatenated JSON
        # objects (progress notifications + final result) as plain text.
        # Decode the stream and keep the last result/error object instead
        # of truncating the payload.
        decoder = json.JSONDecoder()
        text = response.text
        payload = {}
        index = 0
        while index < len(text):
            while index < len(text) and text[index] not in "{[":
                index += 1
            if index >= len(text):
                break
            try:
                obj, end = decoder.raw_decode(text, index)
            except ValueError:
                index += 1
                continue
            if isinstance(obj, dict) and ("result" in obj or "error" in obj):
                payload = obj
            index = end
        return payload or {"raw": text[:4_000_000]}
    return data if isinstance(data, dict) else {"raw": str(data)[:4_000_000]}


def _is_tool_allowed(integration: Integration, tool_name: str) -> bool:
    config = load_config(integration)
    perms = config.get("permissions") if isinstance(config.get("permissions"), dict) else {}
    allow_tools = _normalize_allowed_tools(config.get("allowed_tools") or perms.get("allowed_tools"))
    deny_tools = _normalize_allowed_tools(config.get("denied_tools") or perms.get("denied_tools")) or set()
    if tool_name in deny_tools:
        return False
    if allow_tools is not None and tool_name not in allow_tools:
        return False
    return True


async def call_mcp_http(
    integration: Integration,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    default_endpoint: str,
    timeout: float = 60.0,
    auth_header: str = "Authorization",
    token_prefix: str = "Bearer ",
    token_keys: tuple[str, ...] = ("access_token", "bearer_token", "token", "api_key"),
    endpoint_override: str | None = None,
    accept_header: str = "application/json",
    default_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    config = load_config(integration)
    if not _is_tool_allowed(integration, tool_name):
        raise IntegrationNotReady(
            f"Tool '{tool_name}' is not permitted for integration '{integration.key}'.",
            status_code=403,
            code="tool_not_permitted",
        )
    endpoint = await assert_safe_upstream_url(
        str(
            endpoint_override
            or config.get("endpoint")
            or integration.endpoint
            or default_endpoint
        ).strip()
    )
    token = ""
    for key in token_keys:
        value = config.get(key)
        if isinstance(value, str) and value.strip():
            token = value.strip()
            break

    headers = {"Content-Type": "application/json", "Accept": accept_header}
    if default_headers:
        headers.update(default_headers)
    if token:
        headers[auth_header] = f"{token_prefix}{token}".rstrip() if token_prefix else token
    extra_headers = config.get("headers")
    if isinstance(extra_headers, dict):
        for k, v in extra_headers.items():
            if isinstance(k, str) and isinstance(v, str) and k.lower() not in {"host"}:
                headers[k] = v

    payload = {
        "jsonrpc": "2.0",
        "id": f"agentmesh-{integration.key}",
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments or {}},
    }

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        try:
            resp = await client.post(endpoint, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise UpstreamServiceError(
                f"Timed out while contacting {integration.name}.",
                status_code=504,
                code="upstream_timeout",
            ) from exc
        except httpx.HTTPError as exc:
            raise UpstreamServiceError(
                f"Could not reach {integration.name}.",
                details={"error": type(exc).__name__},
            ) from exc

    data = _decode_mcp_response(resp)

    if resp.status_code >= 400:
        message = f"{integration.name} request failed."
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict) and err.get("message"):
                message = str(err["message"])
            elif data.get("message"):
                message = str(data["message"])
        raise UpstreamServiceError(
            message,
            status_code=502 if resp.status_code >= 500 else 400,
            code="upstream_request_failed",
            details={"upstream_status": resp.status_code, "upstream": data},
        )

    if isinstance(data, dict) and "result" in data:
        return {"ok": True, "integration": integration.key, "tool": tool_name, "result": data["result"], "endpoint": endpoint}
    return {"ok": True, "integration": integration.key, "tool": tool_name, "result": data, "endpoint": endpoint}


async def call_configured_api(
    integration: Integration,
    *,
    endpoint_name: str | None = None,
    method: str | None = None,
    path: str | None = None,
    query: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    body: Any = None,
    timeout: float = 30.0,
    allow_server_path: bool = False,
) -> dict[str, Any]:
    config = load_config(integration)
    endpoints = config.get("endpoints")
    endpoint_cfg: dict[str, Any] = {}
    resolved_name = endpoint_name
    if endpoint_name and isinstance(endpoints, dict) and isinstance(endpoints.get(endpoint_name), dict):
        endpoint_cfg = endpoints[endpoint_name]
    elif endpoint_name and isinstance(endpoints, list):
        for item in endpoints:
            if isinstance(item, dict) and item.get("name") == endpoint_name:
                endpoint_cfg = item
                break
    elif endpoint_name:
        raise IntegrationNotReady(
            f"Configured endpoint '{endpoint_name}' was not found for Universal API integration.",
            status_code=404,
            code="endpoint_not_found",
        )

    # Named endpoints are pinned to their configured host, method and path.
    # Custom requests are only possible with an explicit server-side opt-in.
    allow_custom = bool(config.get("allow_custom_requests"))
    named_endpoint = bool(endpoint_name and endpoint_cfg)
    if not named_endpoint and not (allow_custom or allow_server_path):
        raise IntegrationNotReady(
            "Custom Universal API requests are disabled. Configure named endpoints or set allow_custom_requests=true in integration config.",
            status_code=403,
            code="custom_request_not_allowed",
        )

    base_url = str(endpoint_cfg.get("base_url") or config.get("base_url") or "").strip()
    if not base_url:
        raise IntegrationNotReady(
            "Universal API integration is not configured. Set base_url and endpoints in MCP Connections configuration.",
            details={"example": {"base_url": "https://api.example.com", "endpoints": {"list_items": {"method": "GET", "path": "/items"}}, "allow_custom_requests": False}},
        )
    await assert_safe_upstream_url(base_url)

    if named_endpoint:
        # Ignore caller-supplied path/method/headers so a named endpoint cannot
        # be redirected to an internal URL with server-side credentials attached.
        req_path = str(endpoint_cfg.get("path") or config.get("path") or "").strip()
        req_method = str(endpoint_cfg.get("method") or config.get("method") or "GET").upper()
        headers = None
    else:
        req_path = str(path or config.get("path") or "").strip()
        req_method = str(method or config.get("method") or "GET").upper()
    if req_path.startswith(("http://", "https://", "//")):
        raise IntegrationNotReady(
            "Absolute request paths are not allowed.",
            status_code=400,
            code="invalid_upstream_path",
        )

    try:
        req_timeout = min(max(float(endpoint_cfg.get("timeout") or config.get("timeout") or timeout), 1.0), 120.0)
    except (TypeError, ValueError):
        req_timeout = timeout
    url = await assert_safe_upstream_url(
        urljoin(base_url.rstrip("/") + "/", req_path.lstrip("/"))
    )

    req_headers: dict[str, str] = {}
    cfg_headers = config.get("headers")
    if isinstance(cfg_headers, dict):
        req_headers.update({str(k): str(v) for k, v in cfg_headers.items() if isinstance(k, str)})
    ep_headers = endpoint_cfg.get("headers")
    if isinstance(ep_headers, dict):
        req_headers.update({str(k): str(v) for k, v in ep_headers.items() if isinstance(k, str)})
    if headers:
        req_headers.update({str(k): str(v) for k, v in headers.items()})

    # Inject configured auth schemes server-side.
    token = ""
    for key in ("access_token", "bearer_token", "token"):
        value = config.get(key)
        if isinstance(value, str) and value.strip():
            token = value.strip()
            break
    api_key_value = config.get("api_key")
    api_key = api_key_value.strip() if isinstance(api_key_value, str) else ""
    api_key_header = str(config.get("api_key_header") or "X-API-Key")
    if token and "authorization" not in {k.lower() for k in req_headers}:
        req_headers["Authorization"] = f"Bearer {token}"
    if api_key and api_key_header not in req_headers:
        req_headers[api_key_header] = str(api_key)

    async with httpx.AsyncClient(timeout=req_timeout, follow_redirects=False) as client:
        try:
            resp = await client.request(req_method, url, params=query or None, headers=req_headers, json=body)
        except httpx.TimeoutException as exc:
            raise UpstreamServiceError("Configured API request timed out.", status_code=504, code="api_timeout") from exc
        except httpx.HTTPError as exc:
            raise UpstreamServiceError("Configured API request failed to reach upstream.", details={"error": type(exc).__name__}) from exc

    content_type = resp.headers.get("content-type", "")
    parsed: Any
    truncated = False
    if "application/json" in content_type:
        try:
            parsed = resp.json()
        except ValueError:
            text = resp.text
            parsed = text[:10000]
            truncated = len(text) > 10000
    else:
        text = resp.text
        parsed = text[:10000]
        truncated = len(text) > 10000

    if isinstance(parsed, (dict, list)):
        try:
            serialized = json.dumps(parsed, default=str)
            if len(serialized) > 200000:
                parsed = {"truncated": True, "preview": serialized[:10000]}
        except (TypeError, ValueError):
            parsed = {"truncated": True, "preview": str(parsed)[:10000]}

    from app.services.integrations import redact_url

    ok = resp.status_code < 400
    result = {
        "ok": ok,
        "integration": integration.key,
        "endpoint_name": resolved_name,
        "status_code": resp.status_code,
        "url": redact_url(str(resp.url)),
        "method": req_method,
        "result": parsed,
        "truncated": truncated,
    }
    if not ok:
        raise UpstreamServiceError(
            f"Configured API returned HTTP {resp.status_code}.",
            status_code=502 if resp.status_code >= 500 else 400,
            code="api_request_failed",
            details=result,
        )
    return result
