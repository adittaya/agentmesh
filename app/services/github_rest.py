"""Server-side GitHub REST calls that complement the official MCP server.

The GitHub MCP server does not offer binary release assets, Actions artifacts or
GitHub Packages tools. These helpers use the active website PAT and stream files
into AgentMesh's normal file storage so agents receive a tokenized download URL.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.exceptions import AppError
from app.models import AgentFile, Integration
from app.project_context import get_project_id
from app.services.accounts import resolve_active_token
from app.services.files import (
    build_download_url,
    make_stored_name,
    make_token,
    resolve_file_expiry,
    safe_content_type,
    safe_original_name,
    store_upload_stream,
)
from app.services.mcp_gateway import assert_safe_upstream_url, load_config

GITHUB_API = "https://api.github.com"
_API_VERSION = "2022-11-28"


class GitHubRestError(AppError):
    status_code = 400
    code = "github_rest_error"


class _ResponseReader:
    """Adapt httpx streaming bytes to the async read interface used by files.py."""

    def __init__(self, response: httpx.Response) -> None:
        self._chunks = response.aiter_bytes(64 * 1024)
        self._buffer = b""

    async def read(self, size: int = -1) -> bytes:
        if size < 0:
            pieces = [self._buffer]
            self._buffer = b""
            async for chunk in self._chunks:
                pieces.append(chunk)
            return b"".join(pieces)
        while len(self._buffer) < size:
            try:
                chunk = await self._chunks.__anext__()
            except StopAsyncIteration:
                break
            self._buffer += chunk
        result, self._buffer = self._buffer[:size], self._buffer[size:]
        return result


def _required(args: dict[str, Any], *names: str) -> tuple[str, ...]:
    values: list[str] = []
    for name in names:
        value = args.get(name)
        if value is None or str(value).strip() == "":
            raise GitHubRestError(f"'{name}' is required.")
        values.append(str(value).strip())
    return tuple(values)


def _quoted(value: str) -> str:
    return quote(value, safe="")


async def _token_and_base(db: AsyncSession, integration: Integration) -> tuple[str, str]:
    token, _connection = await resolve_active_token(db, "github")
    config = load_config(integration)
    if token:
        config = {**config, "access_token": token}
    base = str(config.get("rest_endpoint") or config.get("api_base_url") or GITHUB_API).strip()
    await assert_safe_upstream_url(base)
    token = token or next(
        (
            str(config[key]).strip()
            for key in ("access_token", "token", "bearer_token", "api_key")
            if isinstance(config.get(key), str) and config[key].strip()
        ),
        "",
    )
    if not token:
        raise GitHubRestError(
            "GitHub REST tools need an active website connection or a configured server-side token."
        )
    return token, base.rstrip("/")


async def _request(
    db: AsyncSession,
    integration: Integration,
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    accept: str = "application/vnd.github+json",
    base: str | None = None,
) -> dict[str, Any] | list[Any]:
    token, api_base = await _token_and_base(db, integration)
    url = f"{base or api_base}/{path.lstrip('/')}"
    headers = {
        "Accept": accept,
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": _API_VERSION,
        "User-Agent": "AgentMesh",
    }
    try:
        async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
            response = await client.request(
                method, url, headers=headers, params=params, json=payload
            )
    except httpx.HTTPError as exc:
        raise GitHubRestError(f"GitHub request failed: {type(exc).__name__}") from exc
    if response.status_code >= 400:
        detail = ""
        try:
            body = response.json()
            detail = str(body.get("message") or "") if isinstance(body, dict) else ""
        except Exception:
            detail = response.text[:200]
        raise GitHubRestError(
            f"GitHub returned {response.status_code}{f': {detail}' if detail else ''}."
        )
    if not response.content:
        return {}
    try:
        return response.json()
    except Exception:
        return {"raw": response.text[:500]}


async def _download(
    db: AsyncSession,
    integration: Integration,
    path: str,
    *,
    filename: str,
    content_type: str = "application/octet-stream",
    params: dict[str, Any] | None = None,
    accept: str = "application/octet-stream",
    expires_in: str | None = None,
) -> dict[str, Any]:
    token, api_base = await _token_and_base(db, integration)
    url = f"{api_base}/{path.lstrip('/')}"
    headers = {
        "Accept": accept,
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": _API_VERSION,
        "User-Agent": "AgentMesh",
    }
    original_name = safe_original_name(filename)
    file_token = make_token()
    stored_name = make_stored_name(original_name, file_token)
    safe_type = safe_content_type(content_type)
    try:
        expires_at = resolve_file_expiry(expires_in)
    except ValueError as exc:
        raise GitHubRestError(str(exc)) from exc
    try:
        async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
            async with client.stream("GET", url, headers=headers, params=params) as response:
                if response.status_code >= 400:
                    raise GitHubRestError(f"GitHub download returned {response.status_code}.")
                response_type = response.headers.get("content-type", safe_type)
                size, sha256 = await store_upload_stream(
                    _ResponseReader(response),
                    stored_name,
                    safe_content_type(response_type),
                    settings.max_upload_bytes,
                )
    except ValueError as exc:
        raise GitHubRestError(str(exc)) from exc
    except httpx.HTTPError as exc:
        raise GitHubRestError(f"GitHub download failed: {type(exc).__name__}") from exc

    record = AgentFile(
        project_id=get_project_id(db),
        token=file_token,
        original_name=original_name,
        stored_name=stored_name,
        content_type=safe_content_type(response_type),
        size_bytes=size,
        sha256=sha256,
        expires_at=expires_at,
    )
    db.add(record)
    try:
        await db.commit()
    except Exception:
        from app.services.files import delete_stored_file

        await delete_stored_file(stored_name)
        raise
    return {
        "filename": original_name,
        "download_url": build_download_url(
            settings.public_base_url or "http://localhost:8000", file_token
        ),
        "size_bytes": size,
        "sha256": sha256,
        "content_type": record.content_type,
        "expires_at": expires_at.isoformat(),
        "source": url,
    }


def _repo(args: dict[str, Any]) -> tuple[str, str]:
    return _required(args, "owner", "repo")  # type: ignore[return-value]


def _package_path(args: dict[str, Any], suffix: str = "") -> str:
    scope = str(args.get("scope") or "user").strip().lower()
    if scope == "self":
        base = "user/packages"
    elif scope == "user":
        owner, = _required(args, "username")
        base = f"users/{_quoted(owner)}/packages"
    elif scope == "org":
        owner, = _required(args, "org")
        base = f"orgs/{_quoted(owner)}/packages"
    elif scope == "repo":
        owner, repo = _repo(args)
        base = f"repos/{_quoted(owner)}/{_quoted(repo)}/packages"
    else:
        raise GitHubRestError("'scope' must be self, user, org or repo.")
    if suffix:
        base = f"{base}/{suffix}"
    return base


async def call_github_rest_tool(
    name: str, args: dict[str, Any], db: AsyncSession, integration: Integration
) -> Any:
    """Execute one AgentMesh REST-backed GitHub tool."""

    params = args.get("params") if isinstance(args.get("params"), dict) else None
    if name == "github_release_list":
        owner, repo = _repo(args)
        return await _request(db, integration, "GET", f"repos/{_quoted(owner)}/{_quoted(repo)}/releases", params=params)
    if name == "github_release_latest":
        owner, repo = _repo(args)
        return await _request(db, integration, "GET", f"repos/{_quoted(owner)}/{_quoted(repo)}/releases/latest")
    if name == "github_release_get":
        owner, repo, tag = _required(args, "owner", "repo", "tag")
        return await _request(db, integration, "GET", f"repos/{_quoted(owner)}/{_quoted(repo)}/releases/tags/{_quoted(tag)}")
    if name == "github_release_create":
        owner, repo = _repo(args)
        payload = {k: v for k, v in args.items() if k not in {"owner", "repo", "params"}}
        _required(args, "tag_name")
        return await _request(db, integration, "POST", f"repos/{_quoted(owner)}/{_quoted(repo)}/releases", payload=payload)
    if name in {"github_release_update", "github_release_delete"}:
        owner, repo, release_id = _required(args, "owner", "repo", "release_id")
        path = f"repos/{_quoted(owner)}/{_quoted(repo)}/releases/{_quoted(release_id)}"
        if name == "github_release_delete":
            return await _request(db, integration, "DELETE", path)
        payload = {k: v for k, v in args.items() if k not in {"owner", "repo", "release_id", "params"}}
        return await _request(db, integration, "PATCH", path, payload=payload)
    if name == "github_release_asset_download":
        asset_id, = _required(args, "asset_id")
        owner, repo = _repo(args)
        meta = await _request(
            db,
            integration,
            "GET",
            f"repos/{_quoted(owner)}/{_quoted(repo)}/releases/assets/{_quoted(asset_id)}",
        )
        filename = str(meta.get("name") or f"release-asset-{asset_id}") if isinstance(meta, dict) else f"release-asset-{asset_id}"
        content_type = str(meta.get("content_type") or "application/octet-stream") if isinstance(meta, dict) else "application/octet-stream"
        return await _download(
            db,
            integration,
            f"repos/{_quoted(owner)}/{_quoted(repo)}/releases/assets/{_quoted(asset_id)}",
            filename=filename,
            content_type=content_type,
            expires_in=args.get("expires_in"),
        )
    if name == "github_actions_artifact_list":
        owner, repo = _repo(args)
        path = f"repos/{_quoted(owner)}/{_quoted(repo)}/actions/artifacts"
        if args.get("run_id"):
            path = f"repos/{_quoted(owner)}/{_quoted(repo)}/actions/runs/{_quoted(str(args['run_id']))}/artifacts"
        return await _request(db, integration, "GET", path, params=params)
    if name == "github_actions_artifact_download":
        owner, repo, artifact_id = _required(args, "owner", "repo", "artifact_id")
        path = f"repos/{_quoted(owner)}/{_quoted(repo)}/actions/artifacts/{_quoted(artifact_id)}/zip"
        return await _download(
            db,
            integration,
            path,
            filename=str(args.get("filename") or f"artifact-{artifact_id}.zip"),
            expires_in=args.get("expires_in"),
        )
    if name == "github_repo_archive_download":
        owner, repo = _repo(args)
        archive_format = str(args.get("format") or "zipball").strip().lower()
        if archive_format not in {"zipball", "tarball"}:
            raise GitHubRestError("'format' must be zipball or tarball.")
        path = f"repos/{_quoted(owner)}/{_quoted(repo)}/{archive_format}"
        if args.get("ref"):
            path = f"{path}/{_quoted(str(args['ref']))}"
        suffix = ".zip" if archive_format == "zipball" else ".tar.gz"
        return await _download(
            db,
            integration,
            path,
            filename=f"{repo}{suffix}",
            expires_in=args.get("expires_in"),
        )
    if name == "github_package_list":
        return await _request(db, integration, "GET", _package_path(args), params=params or {"package_type": "npm"})
    if name == "github_package_version_list":
        package_type, package_name = _required(args, "package_type", "package_name")
        path = f"{_package_path(args, suffix=f'{_quoted(package_type)}/{_quoted(package_name)}/versions')}"
        return await _request(db, integration, "GET", path, params=params)
    if name == "github_package_delete":
        package_type, package_name = _required(args, "package_type", "package_name")
        suffix = f"{_quoted(package_type)}/{_quoted(package_name)}"
        if args.get("version_id"):
            suffix = f"{suffix}/versions/{_quoted(str(args['version_id']))}"
        return await _request(db, integration, "DELETE", _package_path(args, suffix=suffix))
    if name == "github_package_restore":
        package_type, package_name, version_id = _required(args, "package_type", "package_name", "version_id")
        suffix = (
            f"{_quoted(package_type)}/{_quoted(package_name)}/versions/"
            f"{_quoted(version_id)}/restore"
        )
        return await _request(db, integration, "POST", _package_path(args, suffix=suffix))
    raise GitHubRestError(f"Unknown GitHub REST tool: {name}")


__all__ = ["call_github_rest_tool", "GITHUB_API", "GitHubRestError"]
