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


def _marker_reply(payload: dict[str, Any]) -> dict[str, Any]:
    stdout = "AGENTMESH_RESULT=" + json.dumps(payload) + "\n"
    return {"result": {"structuredContent": {"stdout": stdout}}}


async def test_snippet_marker_from_progress_notification(monkeypatch: pytest.MonkeyPatch) -> None:
    # Large print output arrives as progress notifications; the final result
    # object carries an empty stdout. The marker must still be found.
    marker = "AGENTMESH_RESULT=" + json.dumps({"path": "/content", "entries": [], "total": 0}) + "\n"
    progress = {
        "jsonrpc": "2.0",
        "method": "notifications/progress",
        "params": {"message": marker},
    }
    # Final result carries only a truncated copy of stdout: the parser must
    # fall back to the complete progress-stream marker.
    final = {
        "id": "agentmesh-colab_gpu",
        "result": {"structuredContent": {"stdout": marker[:40]}},
    }
    raw = json.dumps(progress) + json.dumps(final)

    async def fake_call(_integration: Any, name: str, args: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        return {"result": {"raw": raw}}

    monkeypatch.setattr("app.services.colab.call_colab_mcp", fake_call)
    result = await call_colab_tool(_integration(), "colab_list_files", {"path": "content"})
    assert result["total"] == 0 and result["path"] == "/content"


async def test_snippet_result_fetched_via_files_api(monkeypatch: pytest.MonkeyPatch) -> None:
    # Large results bypass streamed stdout: the snippet writes _out to a
    # result file in Colab and prints only its path; the handler fetches it.
    async def fake_call(_integration: Any, name: str, args: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        code = str((args or {}).get("code") or "")
        assert ".agentmesh-result-" in code and "json.dump(_out, _rf)" in code
        return _marker_reply({"path": "/content/.agentmesh-result-deadbeef.json"})

    async def fake_runtime_request(_integration: Any, _args: Any, method: str, path_suffix: str, **_: Any) -> Any:
        assert method == "GET"
        assert path_suffix == "/files/content/.agentmesh-result-deadbeef.json"
        payload = {"path": "/content", "entries": [{"name": "a.txt"}], "total": 1}
        return SimpleNamespace(status_code=200, content=json.dumps(payload).encode())

    monkeypatch.setattr("app.services.colab.call_colab_mcp", fake_call)
    monkeypatch.setattr("app.services.colab._runtime_request", fake_runtime_request)
    result = await call_colab_tool(
        _integration(), "colab_list_files", {"session": "runtimes/r/sessions/s"}
    )
    assert result["total"] == 1 and result["entries"][0]["name"] == "a.txt"


async def test_list_files_executes_snippet_and_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_call(_integration: Any, name: str, args: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        calls.append((name, dict(args or {})))
        return _marker_reply(
            {"path": "/content", "entries": [{"name": "a.txt", "size": 3, "type": "file"}], "total": 1}
        )

    monkeypatch.setattr("app.services.colab.call_colab_mcp", fake_call)
    result = await call_colab_tool(
        _integration(),
        "colab_list_files",
        {"session": "runtimes/r/sessions/s", "path": "content"},
    )
    assert result["total"] == 1 and result["entries"][0]["name"] == "a.txt"
    assert calls[0][0] == "execute_code"
    assert calls[0][1]["session"] == "runtimes/r/sessions/s"
    assert "os.scandir" in calls[0][1]["code"]


async def test_read_range_rejects_oversize_before_call() -> None:
    with pytest.raises(Exception) as excinfo:
        await call_colab_tool(
            _integration(),
            "colab_read_range",
            {"path": "content/a.txt", "max_bytes": 2_000_000},
        )
    assert getattr(excinfo.value, "code", "") == "colab_range_too_large"


async def test_write_chunk_append_and_oversize_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    async def fake_call(_integration: Any, name: str, args: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        calls.append(dict(args or {}))
        return _marker_reply({"path": "/content/a.bin", "size": 5, "written": 5, "mode": "append"})

    monkeypatch.setattr("app.services.colab.call_colab_mcp", fake_call)
    result = await call_colab_tool(
        _integration(), "colab_write_chunk", {"path": "content/a.bin", "content": "hello"}
    )
    assert result["written"] == 5
    assert "'ab'" in calls[0]["code"]

    with pytest.raises(Exception) as excinfo:
        await call_colab_tool(
            _integration(),
            "colab_write_chunk",
            {"path": "content/a.bin", "content_base64": base64.b64encode(b"x" * (5 * 1024 * 1024)).decode()},
        )
    assert getattr(excinfo.value, "code", "") == "colab_chunk_too_large"


async def test_grep_zip_system_info_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_call(_integration: Any, name: str, args: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        code = str((args or {}).get("code") or "")
        if "ZipFile" in code and "namelist" not in code:
            return _marker_reply({"dest": "/content/a.zip", "size": 10, "sha256": "c" * 64, "entries": ["a.txt"]})
        if "namelist" in code:
            return _marker_reply({"dest_dir": "/content/extracted", "entries": ["a.txt"], "total": 1})
        if "importlib.metadata" in code:
            return _marker_reply({"python": "3.12.0", "packages": ["emoji"], "package_count": 1})
        return _marker_reply({"matches": [{"file": "/content/a.txt", "line": 1, "text": "x"}], "files_scanned": 1})

    monkeypatch.setattr("app.services.colab.call_colab_mcp", fake_call)
    grep = await call_colab_tool(_integration(), "colab_grep_files", {"pattern": "x", "path": "content"})
    assert grep["matches"][0]["text"] == "x"
    zipped = await call_colab_tool(_integration(), "colab_zip_files", {"sources": ["content/a.txt"]})
    assert zipped["entries"] == ["a.txt"] and zipped["sha256"] == "c" * 64
    info = await call_colab_tool(_integration(), "colab_system_info", {})
    assert info["python"] == "3.12.0"


async def test_run_file_executes_existing_file(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    async def fake_call(_integration: Any, name: str, args: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        calls.append(dict(args or {}))
        return {"result": {"structuredContent": {"stdout": "ran\n"}}}

    monkeypatch.setattr("app.services.colab.call_colab_mcp", fake_call)
    result = await call_colab_tool(
        _integration(), "colab_run_file", {"path": "content/job.py", "args": ["--fast"]}
    )
    assert result["path"] == "/content/job.py"
    assert "exec(compile(open('/content/job.py')" in calls[0]["code"]


class _FakeDB:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, record: Any) -> None:
        self.added.append(record)

    async def commit(self) -> None:
        return None

    async def refresh(self, _record: Any) -> None:
        return None

    async def delete(self, _record: Any) -> None:
        return None


async def test_upload_file_to_dropzone_direct_put(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.services.colab.create_presigned_upload",
        lambda stored, ct=None: {"url": "https://storage.example/put"},
    )
    calls: list[dict[str, Any]] = []

    async def fake_call(_integration: Any, name: str, args: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        calls.append(dict(args or {}))
        return _marker_reply({"sha256": "a" * 64, "size": 123, "status": 200})

    monkeypatch.setattr("app.services.colab.call_colab_mcp", fake_call)
    db = _FakeDB()
    integration = _integration()
    integration.project_id = "default"
    result = await call_colab_tool(
        integration,
        "colab_upload_file_to_dropzone",
        {"session": "runtimes/r/sessions/s", "path": "content/big.bin"},
        db=db,
        request_base_url="https://example.test",
    )
    assert result["size_bytes"] == 123 and result["sha256"] == "a" * 64
    assert result["download_url"].endswith("/api/v1/agent/download/" + result["token"])
    assert "https://storage.example/put" in calls[0]["code"]
    assert db.added and db.added[0].stored_name.endswith(".bin")


async def test_fetch_url_to_dropzone_direct(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.services.colab.create_presigned_upload",
        lambda stored, ct=None: {"url": "https://storage.example/put2"},
    )

    async def fake_call(_integration: Any, name: str, args: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        assert "https://example.com/data.csv" in str((args or {}).get("code") or "")
        return _marker_reply({"sha256": "d" * 64, "size": 42, "status": 200, "path": "/content/data.csv"})

    monkeypatch.setattr("app.services.colab.call_colab_mcp", fake_call)
    integration = _integration()
    integration.project_id = "default"
    result = await call_colab_tool(
        integration,
        "colab_fetch_url_to_dropzone",
        {"url": "https://example.com/data.csv"},
        db=_FakeDB(),
        request_base_url="https://example.test",
    )
    assert result["path"] == "/content/data.csv"
    assert result["size_bytes"] == 42


async def test_upload_to_dropzone_edge_fallback_when_no_local_presign(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("S3-compatible storage is not configured.")

    monkeypatch.setattr("app.services.colab.create_presigned_upload", _raise)
    completed: list[tuple[str, int, str]] = []

    async def fake_init(filename: str, content_type: str, expires_in: str) -> tuple[str, str, str]:
        assert filename == "big.bin"
        return "edge-token-1", "https://edge.example/put", "https://example.test/dl/edge-token-1"

    async def fake_complete(token: str, size: int, sha256: str) -> None:
        completed.append((token, size, sha256))

    monkeypatch.setattr("app.services.colab._edge_artifact_init", fake_init)
    monkeypatch.setattr("app.services.colab._edge_artifact_complete", fake_complete)

    async def fake_call(_integration: Any, name: str, args: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        assert "https://edge.example/put" in str((args or {}).get("code") or "")
        return _marker_reply({"sha256": "e" * 64, "size": 77, "status": 200})

    monkeypatch.setattr("app.services.colab.call_colab_mcp", fake_call)
    integration = _integration()
    integration.project_id = "default"
    result = await call_colab_tool(
        integration,
        "colab_upload_file_to_dropzone",
        {"session": "runtimes/r/sessions/s", "path": "content/big.bin"},
        db=_FakeDB(),
        request_base_url="https://example.test",
    )
    assert result["token"] == "edge-token-1"
    assert result["download_url"] == "https://example.test/dl/edge-token-1"
    assert completed == [("edge-token-1", 77, "e" * 64)]
