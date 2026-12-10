#!/usr/bin/env python3
"""Production MCP end-to-end test against the live AgentMesh edge.

This exercises the exact flow Gemini/Colab use, through the public MCP
endpoint, with no backend byte proxying:

    initialize
    tools/list                         (artifact tools present)
    tools/call artifact_upload_init    -> presigned Tigris PUT URL + token
    HTTP PUT <presigned url>           (bytes go client <-> Tigris)
    tools/call artifact_upload_complete
    tools/call artifact_get_download_url
    HTTP GET <download url>            (bytes go Tigris <-> client)
    verify SHA-256 + byte length

Run:

    python3 scripts/production_mcp_e2e.py
    AGENTMESH_BASE_URL=https://... E2E_BYTES=8388608 python3 scripts/production_mcp_e2e.py

Exit code 0 means every step passed. No secrets are required or printed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import uuid
from typing import Any

import httpx

DEFAULT_BASE = os.environ.get("AGENTMESH_BASE_URL", "https://agentmesh-aoq.pages.dev")
DEFAULT_MCP_PATH = os.environ.get("AGENTMESH_MCP_PATH", "/Collab/MCP")
DEFAULT_BYTES = int(os.environ.get("E2E_BYTES", str(2 * 1024 * 1024)))
TIMEOUT = httpx.Timeout(connect=30.0, read=180.0, write=180.0, pool=30.0)


class E2EFailure(RuntimeError):
    pass


def make_payload(size: int) -> bytes:
    """Deterministic, incompressible-enough payload for a transfer test."""
    seed = hashlib.sha256(b"agentmesh-production-mcp-e2e").digest()
    block = bytearray()
    counter = 0
    while len(block) < min(size, 65536):
        block.extend(hashlib.sha256(seed + counter.to_bytes(8, "big")).digest())
        counter += 1
    block = bytes(block[: min(size, 65536)])
    if size <= len(block):
        return block[:size]
    repeats = (size // len(block)) + 1
    return (block * repeats)[:size]


class McpClient:
    def __init__(self, base: str, path: str) -> None:
        self.base = base.rstrip("/")
        self.path = path
        self.client = httpx.Client(timeout=TIMEOUT, follow_redirects=True)
        self._id = 0

    def close(self) -> None:
        self.client.close()

    def _post(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._id += 1
        request_id = self._id
        body = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}
        response = self.client.post(
            self.base + self.path,
            json=body,
            headers={"content-type": "application/json", "accept": "application/json"},
        )
        if response.status_code >= 400:
            raise E2EFailure(f"{method}: HTTP {response.status_code}: {response.text[:300]}")
        payload = response.json()
        if "error" in payload:
            raise E2EFailure(f"{method}: JSON-RPC error {payload['error']}")
        return payload.get("result", {})

    def initialize(self) -> dict[str, Any]:
        return self._post(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "agentmesh-production-e2e", "version": "1.0"},
            },
        )

    def list_tools(self) -> list[dict[str, Any]]:
        return self._post("tools/list", {}).get("tools", [])

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = self._post("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise E2EFailure(f"tool {name} returned isError: {result}")
        content = result.get("content") or []
        if not content or content[0].get("type") != "text":
            raise E2EFailure(f"tool {name} returned no text content: {result}")
        try:
            return json.loads(content[0]["text"])
        except json.JSONDecodeError as exc:
            raise E2EFailure(f"tool {name} returned non-JSON text: {exc}") from exc


def step(label: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {label}")


def run(base: str, mcp_path: str, size: int) -> None:
    client = McpClient(base, mcp_path)
    try:
        step(f"initialize {base}{mcp_path}")
        init = client.initialize()
        server = init.get("serverInfo", {})
        print(f"  server={server.get('name')} version={server.get('version')}")

        step("tools/list")
        tools = client.list_tools()
        names = {tool.get("name") for tool in tools}
        required = {"artifact_upload_init", "artifact_upload_complete", "artifact_get_download_url"}
        missing = required - names
        if missing:
            raise E2EFailure(f"missing artifact tools: {sorted(missing)}")
        print(f"  {len(tools)} tools, artifact tools present")

        payload = make_payload(size)
        digest = hashlib.sha256(payload).hexdigest()
        filename = f"mcp-e2e-{uuid.uuid4().hex[:10]}.bin"
        step(f"artifact_upload_init ({filename}, {len(payload)} bytes)")
        init_result = client.call_tool(
            "artifact_upload_init",
            {
                "filename": filename,
                "content_type": "application/octet-stream",
                "size_bytes": len(payload),
                "expires_in": "1d",
            },
        )
        token = init_result.get("token") or init_result.get("artifact_id")
        upload = init_result.get("upload") or {}
        upload_url = upload.get("url")
        if not token or not upload_url:
            raise E2EFailure(f"init returned no token/upload url: {init_result}")
        print(f"  token={token} upload_host={httpx.URL(upload_url).host}")

        step("direct HTTP PUT to presigned URL")
        put = client.client.put(
            upload_url,
            content=payload,
            headers={"content-type": "application/octet-stream"},
        )
        if put.status_code not in (200, 201, 204):
            raise E2EFailure(f"PUT failed: HTTP {put.status_code}: {put.text[:300]}")
        print(f"  PUT HTTP {put.status_code}")

        step("artifact_upload_complete")
        complete = client.call_tool(
            "artifact_upload_complete",
            {"token": token, "size_bytes": len(payload), "sha256": digest},
        )
        if not complete.get("ok"):
            raise E2EFailure(f"complete did not report ok: {complete}")
        print(f"  size={complete.get('size_bytes')} sha256={complete.get('sha256')}")

        step("artifact_get_download_url")
        info = client.call_tool("artifact_get_download_url", {"token": token})
        download_url = info.get("download_url")
        if not download_url:
            raise E2EFailure(f"no download_url: {info}")
        print(f"  download_host={httpx.URL(download_url).host}")

        step("direct HTTP GET of the artifact")
        get = client.client.get(download_url)
        if get.status_code != 200:
            raise E2EFailure(f"GET failed: HTTP {get.status_code}: {get.text[:300]}")
        body = get.content
        actual = hashlib.sha256(body).hexdigest()
        print(f"  GET HTTP {get.status_code} bytes={len(body)} sha256={actual}")
        if len(body) != len(payload):
            raise E2EFailure(f"size mismatch: expected {len(payload)}, got {len(body)}")
        if actual != digest:
            raise E2EFailure(f"sha256 mismatch: expected {digest}, got {actual}")

        print("MCP_ARTIFACT_E2E_OK=True")
    finally:
        client.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Production MCP artifact E2E test.")
    parser.add_argument("--base", default=DEFAULT_BASE, help="Public base URL.")
    parser.add_argument("--mcp-path", default=DEFAULT_MCP_PATH, help="MCP endpoint path.")
    parser.add_argument("--bytes", type=int, default=DEFAULT_BYTES, help="Payload size in bytes.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.bytes < 1:
        print("error: --bytes must be positive", file=sys.stderr)
        return 2
    try:
        run(args.base, args.mcp_path, args.bytes)
    except (E2EFailure, httpx.HTTPError) as exc:
        print(f"MCP_ARTIFACT_E2E_OK=False\nFAILED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
