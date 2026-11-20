"""Artifact acquisition: MCP download service first, allow-listed registries second.

The sandbox never needs internet access. Artifacts are fetched by the control
plane and turned into a verified offline bundle by :mod:`app.features.packages.bundle`.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from app.features.packages.bundle import Artifact
from app.features.packages.detect import TargetInfo
from app.features.packages.errors import PackageDownloadError
from app.models import Integration
from app.services.mcp_gateway import assert_safe_upstream_url, call_mcp_http

# Only these repository roots may be used for direct (non-service) downloads.
DEFAULT_ALLOWED_REPOSITORIES: tuple[str, ...] = (
    "https://deb.debian.org/debian/",
    "https://security.debian.org/debian-security/",
    "https://archive.ubuntu.com/ubuntu/",
    "https://security.ubuntu.com/ubuntu/",
    "https://download.fedoraproject.org/",
    "https://dl.fedoraproject.org/",
    "https://dl-cdn.alpinelinux.org/",
    "https://pypi.org/",
    "https://files.pythonhosted.org/",
    "https://registry.npmjs.org/",
    "https://static.crates.io/",
    "https://crates.io/",
)

_DEFAULT_MAX_BUNDLE_BYTES = 256 * 1024 * 1024
_DOWNLOAD_TIMEOUT = httpx.Timeout(connect=10.0, read=180.0, write=30.0, pool=15.0)


def service_endpoint(config: dict[str, Any]) -> str:
    return str(config.get("service_endpoint") or config.get("endpoint") or "").strip()


def assert_repo_allowed(url: str, config: dict[str, Any]) -> None:
    """Reject artifact URLs outside the configured repository allow-list."""

    configured = config.get("allowed_repositories")
    allowed = configured if isinstance(configured, list) and configured else list(DEFAULT_ALLOWED_REPOSITORIES)
    normalized = [str(item).strip().rstrip("/") for item in allowed if isinstance(item, str) and item.strip()]
    if any(url == prefix or url.startswith(prefix + "/") for prefix in normalized):
        return
    raise PackageDownloadError(
        "Artifact URL is not in the configured repository allow-list.",
        details={"url": url, "allowed_repositories": normalized},
    )


async def call_download_service(
    integration: Integration,
    config: dict[str, Any],
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """Invoke the internet-connected MCP download service via the existing gateway."""

    endpoint = service_endpoint(config)
    if not endpoint:
        raise PackageDownloadError(
            "No MCP download service is configured. Set 'service_endpoint' in the "
            "package_downloader integration (or use offline=false for public registries).",
            status_code=409,
            code="download_service_not_configured",
        )
    timeout = min(max(float(config.get("service_timeout_seconds") or 120.0), 5.0), 600.0)
    return await call_mcp_http(
        integration,
        tool_name,
        arguments,
        default_endpoint=endpoint,
        timeout=timeout,
        endpoint_override=endpoint,
    )


def extract_payload(result: dict[str, Any]) -> dict[str, Any]:
    """Unwrap a JSON-RPC result and common MCP text-content envelopes."""

    payload = result.get("result") if isinstance(result, dict) else None
    if isinstance(payload, dict):
        if "artifacts" in payload or "packages" in payload:
            return payload
        content = payload.get("content")
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict) or part.get("type") != "text":
                    continue
                try:
                    decoded = json.loads(str(part.get("text") or ""))
                except (TypeError, ValueError):
                    continue
                if isinstance(decoded, dict):
                    return decoded
        return payload
    return result if isinstance(result, dict) else {}


async def _get_json(url: str, config: dict[str, Any]) -> dict[str, Any]:
    await assert_safe_upstream_url(url)
    assert_repo_allowed(url, config)
    async with httpx.AsyncClient(timeout=_DOWNLOAD_TIMEOUT, follow_redirects=False) as client:
        response = await client.get(url)
    if response.status_code >= 400:
        raise PackageDownloadError(
            f"Registry metadata request failed with HTTP {response.status_code}.",
            details={"status_code": response.status_code},
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise PackageDownloadError("Registry metadata was not valid JSON.") from exc
    return data if isinstance(data, dict) else {}


async def _fetch_url(url: str, config: dict[str, Any], max_bytes: int) -> bytes:
    await assert_safe_upstream_url(url)
    assert_repo_allowed(url, config)
    chunks: list[bytes] = []
    total = 0
    try:
        async with httpx.AsyncClient(timeout=_DOWNLOAD_TIMEOUT, follow_redirects=False) as client:
            async with client.stream("GET", url) as response:
                if response.status_code >= 400:
                    raise PackageDownloadError(
                        f"Artifact download failed with HTTP {response.status_code}.",
                        details={"status_code": response.status_code},
                    )
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise PackageDownloadError(
                            "Artifact exceeds the configured maximum bundle size.",
                            details={"max_bytes": max_bytes},
                        )
                    chunks.append(chunk)
    except httpx.HTTPError as exc:
        raise PackageDownloadError(
            "Could not download a package artifact.",
            details={"error": type(exc).__name__},
        ) from exc
    return b"".join(chunks)


async def _pypi_artifact(name: str, version: str | None, config: dict[str, Any]) -> tuple[str, str]:
    encoded = quote(name, safe="")
    suffix = f"/{quote(version, safe='')}" if version else ""
    metadata = await _get_json(f"https://pypi.org/pypi/{encoded}{suffix}/json", config)
    urls = metadata.get("urls")
    if not isinstance(urls, list) or not urls:
        raise PackageDownloadError(f"PyPI returned no downloadable files for '{name}'.")
    wheels = [item for item in urls if isinstance(item, dict) and item.get("packagetype") == "bdist_wheel"]
    chosen = (wheels or [item for item in urls if isinstance(item, dict)])[0]
    return str(chosen["url"]), str(chosen.get("filename") or f"{name}.whl")


async def _npm_artifact(name: str, version: str | None, config: dict[str, Any]) -> tuple[str, str]:
    metadata = await _get_json(f"https://registry.npmjs.org/{quote(name, safe='@/')}", config)
    resolved = version
    if not resolved:
        tags = metadata.get("dist-tags")
        resolved = str(tags.get("latest", "")) if isinstance(tags, dict) else ""
    versions = metadata.get("versions")
    entry = versions.get(resolved) if isinstance(versions, dict) else None
    if not isinstance(entry, dict):
        raise PackageDownloadError(f"npm registry returned no artifact for '{name}@{version or 'latest'}'.")
    dist = entry.get("dist") if isinstance(entry.get("dist"), dict) else {}
    tarball = str(dist.get("tarball") or "")
    if not tarball:
        raise PackageDownloadError(f"npm artifact for '{name}' has no tarball URL.")
    return tarball, Path(urlsplit(tarball).path).name or f"{name}.tgz"


async def _cargo_artifact(name: str, version: str | None, config: dict[str, Any]) -> tuple[str, str]:
    if not version:
        metadata = await _get_json(f"https://crates.io/api/v1/crates/{quote(name, safe='')}", config)
        crate = metadata.get("crate") if isinstance(metadata.get("crate"), dict) else {}
        version = str(crate.get("max_version") or "")
    if not version:
        raise PackageDownloadError(f"crates.io returned no version for '{name}'.")
    filename = f"{name}-{version}.crate"
    return f"https://static.crates.io/crates/{quote(name, safe='')}/{quote(filename, safe='')}", filename


async def _direct_registry_artifacts(
    packages: list[dict[str, Any]], target: TargetInfo, config: dict[str, Any]
) -> list[dict[str, Any]]:
    """Build artifact descriptors for public language-package registries."""

    if target.manager in {"apt", "rpm", "apk"}:
        raise PackageDownloadError(
            "Native OS packages require an internet-connected MCP download service so "
            "distribution, version and dependency metadata can be resolved correctly.",
            code="download_service_required",
        )
    descriptors: list[dict[str, Any]] = []
    for item in packages:
        name = str(item.get("name") or "")
        version = item.get("version")
        if target.manager in {"pip", "uv"}:
            url, filename = await _pypi_artifact(name, version, config)
        elif target.manager in {"npm", "pnpm"}:
            url, filename = await _npm_artifact(name, version, config)
        else:
            url, filename = await _cargo_artifact(name, version, config)
        descriptors.append(
            {"url": url, "filename": filename, "package": name, "version": version}
        )
    return descriptors


async def fetch_artifacts(
    integration: Integration,
    config: dict[str, Any],
    target: TargetInfo,
    packages: list[dict[str, Any]],
    *,
    offline: bool = True,
    service_tool: str | None = None,
) -> list[Artifact]:
    """Download and validate every artifact needed for an offline bundle."""

    max_bytes = int(config.get("max_bundle_bytes") or _DEFAULT_MAX_BUNDLE_BYTES)
    endpoint = service_endpoint(config)
    if endpoint:
        result = await call_download_service(
            integration,
            config,
            service_tool or str(config.get("download_tool") or "download_package"),
            {
                "packages": packages,
                "target": target.as_dict(),
                "include_dependencies": True,
                "offline": offline,
            },
        )
        payload = extract_payload(result)
        descriptors = payload.get("artifacts")
        if not isinstance(descriptors, list) or not descriptors:
            raise PackageDownloadError(
                "The MCP download service returned no artifacts.",
                details={"response": str(payload)[:1000]},
            )
    else:
        if offline:
            raise PackageDownloadError(
                "The sandbox is offline and no MCP download service is configured. "
                "Configure 'service_endpoint' and a token in MCP Connections.",
                status_code=409,
                code="download_service_not_configured",
            )
        descriptors = await _direct_registry_artifacts(packages, target, config)

    artifacts: list[Artifact] = []
    seen: set[str] = set()
    total = 0
    for descriptor in descriptors:
        if not isinstance(descriptor, dict):
            continue
        filename = str(
            descriptor.get("filename") or descriptor.get("name") or ""
        ).strip()
        if not filename:
            raise PackageDownloadError("A download artifact is missing 'filename'.")
        if filename in seen:
            continue
        seen.add(filename)
        expected = str(descriptor.get("sha256") or descriptor.get("checksum") or "").strip()

        encoded = descriptor.get("content_base64") or descriptor.get("contentB64")
        if isinstance(encoded, str) and encoded:
            try:
                content = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise PackageDownloadError(
                    f"Artifact '{filename}' has invalid base64 content."
                ) from exc
        elif isinstance(descriptor.get("url"), str):
            content = await _fetch_url(str(descriptor["url"]), config, max_bytes)
        else:
            raise PackageDownloadError(
                f"Artifact '{filename}' has no downloadable content or URL."
            )

        total += len(content)
        if total > max_bytes:
            raise PackageDownloadError(
                "Bundle exceeds the configured maximum size.",
                details={"max_bytes": max_bytes},
            )
        if expected and hashlib.sha256(content).hexdigest() != expected:
            raise PackageDownloadError(
                f"Checksum verification failed for artifact '{filename}'.",
                details={"filename": filename},
            )
        artifacts.append(
            Artifact(
                filename=filename,
                content=content,
                package=str(descriptor.get("package") or filename),
                version=descriptor.get("version"),
                sha256=expected or hashlib.sha256(content).hexdigest(),
                size_bytes=len(content),
            )
        )
    if not artifacts:
        raise PackageDownloadError("No usable artifacts were returned by the download service.")
    return artifacts
