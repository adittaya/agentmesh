"""HTTP client for the local Node.js CodeSandbox bridge.

The bridge owns the official @codesandbox/sdk dependency and keeps the
CodeSandbox API token out of the browser. FastAPI talks to it over localhost.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
from fastapi import Request

from app.config import settings
from app.exceptions import (
    AppError,
    BridgeOperationError,
    BridgeUnavailable,
    SandboxSuspended,
)

logger = logging.getLogger(__name__)

SUSPENDED_CODES = {
    "sandbox_suspended",
    "sandbox_sleeping",
    "vm_not_running",
    "sandbox_hibernated",
}


class BridgeClient:
    def __init__(
        self,
        base_url: str | None = None,
        shared_secret: str | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        self.base_url = (base_url or settings.bridge_url).rstrip("/")
        self.shared_secret = shared_secret or settings.bridge_shared_secret
        self.timeout_seconds = timeout_seconds or settings.bridge_timeout_seconds
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            headers={"X-Bridge-Secret": self.shared_secret},
            timeout=httpx.Timeout(
                connect=5.0,
                read=self.timeout_seconds,
                write=30.0,
                pool=15.0,
            ),
        )

    async def close(self) -> None:
        await self._client.aclose()

    def _operation_timeout(self, command_timeout_seconds: int | None = None) -> httpx.Timeout:
        read_timeout = self.timeout_seconds
        if command_timeout_seconds:
            # Give the bridge enough room to enforce its own command timeout and
            # return the captured stdout/stderr.
            read_timeout = max(self.timeout_seconds, command_timeout_seconds + 45)
        return httpx.Timeout(
            connect=5.0,
            read=read_timeout,
            write=60.0,
            pool=15.0,
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        timeout: httpx.Timeout | None = None,
    ) -> dict[str, Any]:
        try:
            response = await self._client.request(
                method,
                path,
                json=json,
                timeout=timeout or self._client.timeout,
            )
        except httpx.TimeoutException as exc:
            logger.warning("Bridge timeout: %s %s", method, path)
            raise BridgeOperationError(
                "The CodeSandbox bridge timed out.",
                status_code=504,
                code="bridge_timeout",
            ) from exc
        except httpx.HTTPError as exc:
            logger.warning("Bridge unavailable: %s %s (%s)", method, path, type(exc).__name__)
            raise BridgeUnavailable(
                "The CodeSandbox bridge is unreachable. Is the Node bridge running?",
                details={"bridge_url": self.base_url},
            ) from exc

        if response.is_error:
            try:
                body = response.json()
                error = body.get("error", {})
            except ValueError:
                error = {}
            code = str(error.get("code") or "bridge_error")
            message = str(error.get("message") or f"Bridge returned HTTP {response.status_code}.")
            details = error.get("details") if isinstance(error.get("details"), dict) else {}
            details = {**details, "upstream_status": response.status_code}
            if code in SUSPENDED_CODES or response.status_code == 409:
                raise SandboxSuspended(message, details=details)
            if code in {"codesandbox_auth_failed", "unauthorized"}:
                raise BridgeOperationError(
                    "CodeSandbox rejected the API token. Check the sandbox profile credentials.",
                    code="codesandbox_auth_failed",
                    details=details,
                )
            if code in {"file_not_found", "sandbox_not_found"}:
                raise AppError(
                    message,
                    status_code=404,
                    code=code,
                    details=details,
                )
            if code in {"invalid_request", "invalid_json"}:
                raise AppError(
                    message,
                    status_code=422,
                    code=code,
                    details=details,
                )
            if code == "payload_too_large":
                raise AppError(
                    message,
                    status_code=413,
                    code="upload_too_large",
                    details=details,
                )
            raise BridgeOperationError(
                message,
                status_code=502,
                code=code,
                details=details,
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise BridgeOperationError(
                "The bridge returned an invalid JSON response.",
                code="invalid_bridge_response",
            ) from exc
        if not isinstance(data, dict):
            raise BridgeOperationError(
                "The bridge returned an unexpected response.",
                code="invalid_bridge_response",
            )
        return data

    async def health(self, timeout_seconds: float = 3.0) -> dict[str, Any]:
        """Lightweight bridge health check (no CodeSandbox API call).

        Health checks are deliberately short: the dashboard and readiness probe
        must not hang for the full command timeout when the bridge is wedged.
        """

        timeout = httpx.Timeout(
            connect=min(timeout_seconds, 2.0),
            read=timeout_seconds,
            write=timeout_seconds,
            pool=timeout_seconds,
        )
        return await self._request("GET", "/health", timeout=timeout)

    async def create_sandbox(
        self, api_key: str, vm_tier: str | None = None
    ) -> dict[str, Any]:
        """Create a CodeSandbox sandbox from an API key and return its id."""
        payload: dict[str, Any] = {"apiKey": api_key}
        if vm_tier:
            payload["vmTier"] = vm_tier
        return await self._request(
            "POST",
            "/v1/sandboxes",
            json=payload,
            timeout=httpx.Timeout(connect=5.0, read=120.0, write=30.0, pool=15.0),
        )

    async def run(
        self,
        api_key: str,
        sandbox_id: str,
        *,
        command: str,
        mode: str,
        cwd: str | None,
        env: dict[str, str],
        timeout_seconds: int,
    ) -> dict[str, Any]:
        payload = {
            "apiKey": api_key,
            "sandboxId": sandbox_id,
            "command": command,
            "mode": mode,
            "cwd": cwd,
            "env": env,
            "timeoutMs": timeout_seconds * 1000,
        }
        return await self._with_auto_wake(
            api_key,
            sandbox_id,
            "execute",
            payload,
            command_timeout_seconds=timeout_seconds,
        )

    async def write_file(
        self,
        api_key: str,
        sandbox_id: str,
        *,
        path: str,
        content: str,
        encoding: str,
        create_dirs: bool,
        overwrite: bool,
    ) -> dict[str, Any]:
        payload = {
            "apiKey": api_key,
            "sandboxId": sandbox_id,
            "path": path,
            "content": content,
            "encoding": encoding,
            "createDirs": create_dirs,
            "overwrite": overwrite,
        }
        return await self._with_auto_wake(api_key, sandbox_id, "fs/write", payload)

    async def read_file(
        self,
        api_key: str,
        sandbox_id: str,
        *,
        path: str,
        encoding: str,
        max_bytes: int,
    ) -> dict[str, Any]:
        payload = {
            "apiKey": api_key,
            "sandboxId": sandbox_id,
            "path": path,
            "encoding": encoding,
            "maxBytes": max_bytes,
        }
        return await self._with_auto_wake(api_key, sandbox_id, "fs/read", payload)

    async def specs(self, api_key: str, sandbox_id: str) -> dict[str, Any]:
        payload = {"apiKey": api_key, "sandboxId": sandbox_id}
        return await self._with_auto_wake(api_key, sandbox_id, "specs", payload)

    async def status(self, api_key: str, sandbox_id: str) -> dict[str, Any]:
        payload = {"apiKey": api_key, "sandboxId": sandbox_id}
        return await self._request(
            "POST",
            "/v1/status",
            json=payload,
            timeout=self._operation_timeout(45),
        )

    async def resume(self, api_key: str, sandbox_id: str) -> dict[str, Any]:
        payload = {"apiKey": api_key, "sandboxId": sandbox_id}
        return await self._request(
            "POST",
            "/v1/resume",
            json=payload,
            timeout=self._operation_timeout(180),
        )

    async def hibernate(self, api_key: str, sandbox_id: str) -> dict[str, Any]:
        payload = {"apiKey": api_key, "sandboxId": sandbox_id}
        return await self._request(
            "POST",
            "/v1/hibernate",
            json=payload,
            timeout=self._operation_timeout(60),
        )

    async def _with_auto_wake(
        self,
        api_key: str,
        sandbox_id: str,
        operation: str,
        payload: dict[str, Any],
        *,
        command_timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Run an operation and transparently wake a hibernated sandbox once.

        The bridge attempts a resume internally too. This second layer catches
        a sandbox that hibernates between connection attempts and makes the
        control plane's retry behaviour explicit and observable.
        """

        timeout = self._operation_timeout(command_timeout_seconds)
        try:
            return await self._request(
                "POST", f"/v1/{operation}", json=payload, timeout=timeout
            )
        except SandboxSuspended:
            logger.info("Sandbox %s is suspended; resuming and retrying once.", sandbox_id)
            await self.resume(api_key, sandbox_id)
            try:
                result = await self._request(
                    "POST", f"/v1/{operation}", json=payload, timeout=timeout
                )
            except SandboxSuspended as retry_exc:
                raise SandboxSuspended(
                    "The sandbox was resumed but did not become ready in time.",
                    details={"sandbox_id": sandbox_id},
                ) from retry_exc
            result["woke"] = True
            return result
        except AppError:
            raise


def get_bridge_client(request: Request) -> BridgeClient:
    """FastAPI dependency returning the lifespan-managed bridge client."""

    return request.app.state.bridge
