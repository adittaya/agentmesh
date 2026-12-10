"""Tests for advanced Colab tools: parallel runs, script execution, URL
uploads and dropzone-forced downloads."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.models import Integration
from app.security import encrypt_secret
from app.services.colab import (
    ADVANCED_TOOLS,
    SUPPORTED_TOOLS,
    _save_downloaded_file,
    call_colab_tool,
)
from app.services.integrations import BUILTIN_INTEGRATIONS
from app.services.tool_schemas import input_schema


def _integration() -> Integration:
    return Integration(
        key="colab_gpu",
        name="Google Colab GPU MCP",
        type="compute",
        endpoint="https://colaboratory.googleapis.com/mcp",
        enabled=1,
        config_encrypted=encrypt_secret(json.dumps({"access_token": "fake-token"})),
        permissions_json=json.dumps({"tools": []}),
    )


class _FakeURLResponse:
    status_code = 200

    async def aiter_bytes(self, chunk_size: int) -> Any:
        yield b"hello"


class _FakeURLClient:
    def __init__(self, *_: Any, **__: Any) -> None:
        return None

    async def __aenter__(self) -> "_FakeURLClient":
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None

    async def get(self, url: str, **_: Any) -> _FakeURLResponse:
        return _FakeURLResponse()


async def test_run_parallel_dispatches_each_task(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_call(_integration: Any, name: str, args: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        calls.append((name, dict(args or {})))
        return {"ok": True}

    monkeypatch.setattr("app.services.colab.call_colab_mcp", fake_call)
    result = await call_colab_tool(
        _integration(),
        "colab_run_parallel",
        {"tasks": [{"name": "a", "code": "print(1)"}, {"name": "b", "code": "print(2)"}]},
    )
    assert result["ok"] is True
    assert result["count"] == 2
    assert [item["name"] for item in result["results"]] == ["a", "b"]
    assert all(item["status"] == "success" for item in result["results"])
    assert [call[1]["code"] for call in calls] == ["print(1)", "print(2)"]
    assert all(call[0] == "execute_code" for call in calls)


async def test_run_parallel_rejects_missing_tasks() -> None:
    with pytest.raises(Exception, match="tasks must be a non-empty list"):
        await call_colab_tool(_integration(), "colab_run_parallel", {})


async def test_run_parallel_task_without_source_is_rejected() -> None:
    with pytest.raises(Exception, match="Task x needs 'code' or 'file_token'"):
        await call_colab_tool(
            _integration(),
            "colab_run_parallel",
            {"tasks": [{"name": "x"}]},
        )


async def test_run_parallel_reports_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    async def fake_call(_integration: Any, _name: str, args: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        await asyncio.sleep(1)
        return {"ok": True}

    monkeypatch.setattr("app.services.colab.call_colab_mcp", fake_call)
    result = await call_colab_tool(
        _integration(),
        "colab_run_parallel",
        {"tasks": [{"name": "slow", "code": "import time; time.sleep(5)", "timeout": 0.01}]},
    )
    assert result["results"][0]["status"] == "timeout"
    assert "Timed out" in result["results"][0]["error"]


async def test_execute_script_with_inline_code(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_call(_integration: Any, name: str, args: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        calls.append((name, dict(args or {})))
        return {"ok": True}

    monkeypatch.setattr("app.services.colab.call_colab_mcp", fake_call)
    result = await call_colab_tool(
        _integration(),
        "colab_execute_script",
        {"code": "print(1)"},
    )
    assert result["ok"] is True
    assert result["source"] == "code"
    assert result["bytes"] == len("print(1)")
    assert calls[0][0] == "execute_code"
    assert calls[0][1]["code"] == "print(1)"


async def test_execute_script_with_path_uploads_script(monkeypatch: pytest.MonkeyPatch) -> None:
    upload_calls: list[tuple[str, str, dict[str, Any]]] = []

    async def fake_request(
        _integration: Any,
        _arguments: dict[str, Any],
        method: str,
        path_suffix: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> SimpleNamespace:
        upload_calls.append((method, path_suffix, json_body or {}))
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr("app.services.colab._runtime_request", fake_request)

    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_call(_integration: Any, name: str, args: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        calls.append((name, dict(args or {})))
        return {"ok": True}

    monkeypatch.setattr("app.services.colab.call_colab_mcp", fake_call)
    result = await call_colab_tool(
        _integration(),
        "colab_execute_script",
        {"code": "print(1)", "path": "content/s.py"},
    )
    assert result["ok"] is True
    assert result["path"] == "/content/s.py"
    assert result["source"] == "code"
    assert upload_calls[0][0] == "PUT"
    assert upload_calls[0][1] == "/api/contents/content/s.py"
    assert upload_calls[0][2] == {"type": "file", "format": "text", "content": "print(1)"}
    assert calls[0][1]["code"] == "print(1)"


async def test_upload_file_from_url_small_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.colab.httpx.AsyncClient", _FakeURLClient)

    upload_calls: list[tuple[str, str, dict[str, Any]]] = []

    async def fake_request(
        _integration: Any,
        _arguments: dict[str, Any],
        method: str,
        path_suffix: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> SimpleNamespace:
        upload_calls.append((method, path_suffix, json_body or {}))
        return SimpleNamespace(status_code=201)

    monkeypatch.setattr("app.services.colab._runtime_request", fake_request)
    result = await call_colab_tool(
        _integration(),
        "colab_upload_file_from_url",
        {"url": "https://example.com/a.txt", "path": "content/a.txt"},
    )
    assert result["ok"] is True
    assert result["bytes_uploaded"] == 5
    assert result["inline"] is True
    assert upload_calls[0][1] == "/api/contents/content/a.txt"
    assert upload_calls[0][2]["format"] == "base64"
    assert base64.b64decode(upload_calls[0][2]["content"]) == b"hello"


async def test_upload_file_from_url_rejects_non_http_url() -> None:
    with pytest.raises(Exception, match="safe http"):
        await call_colab_tool(
            _integration(),
            "colab_upload_file_from_url",
            {"url": "ftp://example.com/a.txt", "path": "content/a.txt"},
        )


async def test_download_file_to_dropzone_requires_db(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def fake_download(
        _integration: Any,
        arguments: dict[str, Any],
        *,
        db: Any = None,
        request_base_url: str | None = None,
    ) -> dict[str, Any]:
        captured.update(arguments)
        return {"ok": True}

    monkeypatch.setattr("app.services.colab._download_file", fake_download)
    with pytest.raises(Exception, match="Database context is required"):
        await call_colab_tool(
            _integration(),
            "colab_download_file_to_dropzone",
            {"path": "data.txt"},
        )


async def test_download_file_to_dropzone_forces_save_to_dropzone(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def fake_download(
        _integration: Any,
        arguments: dict[str, Any],
        *,
        db: Any = None,
        request_base_url: str | None = None,
    ) -> dict[str, Any]:
        captured.update(arguments)
        return {"ok": True}

    monkeypatch.setattr("app.services.colab._download_file", fake_download)
    result = await call_colab_tool(
        _integration(),
        "colab_download_file_to_dropzone",
        {"path": "data.txt"},
        db=object(),
    )
    assert result == {"ok": True}
    assert captured["save_to_dropzone"] is True


async def test_download_file_does_not_force_dropzone(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def fake_download(
        _integration: Any,
        arguments: dict[str, Any],
        *,
        db: Any = None,
        request_base_url: str | None = None,
    ) -> dict[str, Any]:
        captured.update(arguments)
        return {"ok": True}

    monkeypatch.setattr("app.services.colab._download_file", fake_download)
    await call_colab_tool(_integration(), "colab_download_file", {"path": "data.txt"})
    assert "save_to_dropzone" not in captured


def test_advanced_tools_are_supported_and_advertised() -> None:
    for name in ADVANCED_TOOLS:
        assert name in SUPPORTED_TOOLS
    colab = next(item for item in BUILTIN_INTEGRATIONS if item["key"] == "colab_gpu")
    names = {str(tool["name"]) for tool in colab["tools"]}
    for name in ADVANCED_TOOLS:
        assert name in names
    for name in ADVANCED_TOOLS:
        schema = input_schema("colab_gpu", name)
        assert schema["type"] == "object"
        assert isinstance(schema.get("properties"), dict) and schema["properties"]
        for key in ("$ref", "$defs", "definitions", "anyOf", "oneOf", "allOf"):
            assert key not in schema


async def test_save_downloaded_file_stores_temp_file() -> None:
    import os
    import tempfile
    from pathlib import Path

    from sqlalchemy import select

    from app.database import AsyncSessionLocal
    from app.models import AgentFile

    fd, name = tempfile.mkstemp(prefix="colab-dl-", suffix=".bin")
    os.close(fd)
    Path(name).write_bytes(b"hello")
    try:
        async with AsyncSessionLocal() as db:
            result = await _save_downloaded_file(
                db, Path(name), "content/data.txt", request_base_url="http://test"
            )
            assert result["ok"] is True
            assert result["bytes"] == 5
            assert result["stored_as"] == "data.txt"
            assert result["encoding"] == "dropzone"
            assert result["token"]
            assert result["download_url"].endswith(f"/api/v1/agent/download/{result['token']}")
            record = await db.scalar(
                select(AgentFile).where(AgentFile.token == result["token"])
            )
            assert record is not None
            assert record.size_bytes == 5
    finally:
        import pathlib

        pathlib.Path(name).unlink(missing_ok=True)


async def test_execute_code_timeout_is_passed_to_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any], Any]] = []

    async def fake_call(
        _integration: Any,
        name: str,
        args: dict[str, Any] | None = None,
        *,
        timeout: Any = None,
    ) -> dict[str, Any]:
        calls.append((name, dict(args or {}), timeout))
        return {"ok": True}

    monkeypatch.setattr("app.services.colab.call_colab_mcp", fake_call)
    result = await call_colab_tool(
        _integration(),
        "colab_execute_code",
        {"code": "print(1)", "timeout": 30},
    )
    assert result == {"ok": True}
    assert calls[0][0] == "execute_code"
    assert calls[0][1] == {"code": "print(1)"}
    assert calls[0][2] == 30.0


async def test_execute_script_with_url_source(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_fetch(url: str) -> str:
        assert url == "https://example.com/s.py"
        return "print(1)"

    monkeypatch.setattr("app.services.colab._fetch_url_text", fake_fetch)

    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_call(_integration: Any, name: str, args: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        calls.append((name, dict(args or {})))
        return {"ok": True}

    monkeypatch.setattr("app.services.colab.call_colab_mcp", fake_call)
    result = await call_colab_tool(
        _integration(),
        "colab_execute_script",
        {"url": "https://example.com/s.py"},
    )
    assert result["ok"] is True
    assert result["source"] == "url"
    assert result["bytes"] == len("print(1)")
    assert calls[0][1]["code"] == "print(1)"
