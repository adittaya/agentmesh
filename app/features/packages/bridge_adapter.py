"""Bridge adapter for package tooling.

This is the only place the package feature touches sandbox execution or file
transfer. It reuses the existing :func:`execute_tracked` helper so every package
operation is visible in task history and inherits auto-wake, error mapping and
credential decryption from the bridge client.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.features.packages.errors import PackageBundleError
from app.models import SandboxProfile
from app.services.bridge import BridgeClient
from app.services.execution import execute_tracked

# 4 MiB raw -> ~5.6 MB of base64 text, safely below the bridge's 25M-character
# payload limit and 32 MB JSON body limit.
CHUNK_BYTES = 4 * 1024 * 1024


class SandboxAdapter:
    """Adapter exposing command execution and chunked file transfer."""

    def __init__(
        self,
        db: AsyncSession,
        bridge: BridgeClient,
        profile: SandboxProfile,
    ) -> None:
        self.db = db
        self.bridge = bridge
        self.profile = profile

    async def run(
        self,
        command: str,
        *,
        summary: str,
        timeout_seconds: int = 300,
        kind: str = "run",
    ) -> dict[str, Any]:
        """Run a shell command and return the full bridge result."""

        async def operation(api_key: str) -> dict[str, Any]:
            return await self.bridge.run(
                api_key,
                self.profile.id,
                command=command,
                mode="shell",
                cwd=None,
                env={},
                timeout_seconds=timeout_seconds,
            )

        result, _task = await execute_tracked(
            self.db,
            self.bridge,
            self.profile,
            kind=kind,
            summary=summary[:2000],
            operation=operation,
        )
        return result

    async def text(
        self,
        command: str,
        *,
        summary: str,
        timeout_seconds: int = 300,
    ) -> str:
        """Run a command and return captured stdout."""

        result = await self.run(
            command, summary=summary, timeout_seconds=timeout_seconds
        )
        return str(result.get("stdout") or "")

    async def write_text(self, path: str, content: str) -> dict[str, Any]:
        """Write a text file through the bridge fs/write adapter."""

        async def operation(api_key: str) -> dict[str, Any]:
            return await self.bridge.write_file(
                api_key,
                self.profile.id,
                path=path,
                content=content,
                encoding="text",
                create_dirs=True,
                overwrite=True,
            )

        result, _task = await execute_tracked(
            self.db,
            self.bridge,
            self.profile,
            kind="fs_write",
            summary=f"Package bundle part -> {path}",
            operation=operation,
        )
        return result

    async def transfer_bundle(
        self, bundle_path: str | Path, workdir: str, *, on_chunk: Callable[[int], None] | None = None
    ) -> list[str]:
        """Transfer a bundle to the sandbox as ordered base64 text chunks.

        The sandbox is never asked to reach the internet: the control plane
        reads the verified local bundle and pushes it through the existing
        bridge ``fs/write`` primitive. Reassembly and verification happen at
        install time via :func:`app.features.packages.commands.assemble_bundle_command`.
        """

        source = Path(bundle_path)
        if not source.is_file():
            raise PackageBundleError("The prepared bundle is missing; run download again.")

        parts: list[str] = []
        with source.open("rb") as handle:
            index = 0
            while True:
                chunk = await asyncio.to_thread(handle.read, CHUNK_BYTES)
                if not chunk:
                    break
                index += 1
                name = f"part-{index:04d}.b64"
                path = f"{workdir.rstrip('/')}/parts/{name}"
                await self.write_text(path, base64.b64encode(chunk).decode("ascii"))
                parts.append(name)
                if on_chunk is not None:
                    on_chunk(index)
        if not parts:
            raise PackageBundleError("The prepared bundle is empty.")
        return parts
