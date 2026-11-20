"""Gateway helpers for calling upstream MCP-style HTTP services and configured APIs.

All upstream credentials are loaded from encrypted integration config and never
returned to MCP clients.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urljoin

import httpx

from app.exceptions import AppError
from app.models import Integration
from app.security import decrypt_secret


class IntegrationNotReady(AppError):
    status_code = 409
    code = "integration_not_ready"


class UpstreamServiceError(AppError):
    status_code = 502
    code = "upstream_service_error"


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
) -> dict[str, Any]:
    config = load_config(integration)
    if not _is_tool_allowed(integration, tool_name):
        raise IntegrationNotReady(
            f"Tool '{tool_name}' is not permitted for integration '{integration.key}'.",
            status_code=403,
            code="tool_not_permitted",
        )
    endpoint = str(config.get("endpoint") or integration.endpoint or default_endpoint).strip()
    token = ""
    for key in token_keys:
        value = config.get(key)
        if isinstance(value, str) and value.strip():
            token = value.strip()
            break

    headers = {"Content-Type": "application/json", "Accept": "application/json"}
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

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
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

    try:
        data = resp.json()
    except ValueError:
        data = {"raw": resp.text[:4000]}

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

    # Prevent arbitrary server-side requests unless explicitly allowed.
    allow_custom = bool(config.get("allow_custom_requests"))
    is_custom = not endpoint_cfg and (method or path or (query is not None) or (headers is not None) or (body is not None))
    if is_custom and not allow_custom and not (endpoint_name and endpoint_cfg):
        raise IntegrationNotReady(
            "Custom Universal API requests are disabled. Configure named endpoints or set allow_custom_requests=true in integration config.",
            status_code=403,
            code="custom_request_not_allowed",
        )

    base_url = str(endpoint_cfg.get("base_url") or config.get("base_url") or "").strip()
    req_path = str(path or endpoint_cfg.get("path") or config.get("path") or "").strip()
    req_method = str(method or endpoint_cfg.get("method") or config.get("method") or "GET").upper()
    req_timeout = float(endpoint_cfg.get("timeout") or config.get("timeout") or timeout)

    if not base_url and not req_path.startswith("http"):
        raise IntegrationNotReady(
            "Universal API integration is not configured. Set base_url and endpoints in MCP Connections configuration.",
            details={"example": {"base_url": "https://api.example.com", "endpoints": {"list_items": {"method": "GET", "path": "/items"}}, "allow_custom_requests": False}},
        )

    url = req_path if req_path.startswith("http") else urljoin(base_url.rstrip("/") + "/", req_path.lstrip("/"))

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
    token = config.get("access_token") or config.get("bearer_token") or config.get("token")
    api_key = config.get("api_key")
    api_key_header = str(config.get("api_key_header") or "X-API-Key")
    if token and "authorization" not in {k.lower() for k in req_headers}:
        req_headers["Authorization"] = f"Bearer {token}"
    if api_key and api_key_header not in req_headers:
        req_headers[api_key_header] = str(api_key)

    async with httpx.AsyncClient(timeout=req_timeout, follow_redirects=True) as client:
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

    ok = resp.status_code < 400
    result = {
        "ok": ok,
        "integration": integration.key,
        "endpoint_name": resolved_name,
        "status_code": resp.status_code,
        "url": str(resp.url),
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
