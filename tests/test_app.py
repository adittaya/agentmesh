"""HTTP contract tests for the AgentMesh control plane."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from app.config import Settings, settings
from app.database import AsyncSessionLocal
from app.models import ApiKey, utcnow
from app.services.api_keys import create_api_key
from app.services.files import safe_original_name, storage_path
from app.services.seed import seed_default_profile
from tests.conftest import create_profile, csrf_token, set_expired


def test_public_pages_render(client: TestClient) -> None:
    for path in ("/", "/agent-guide", "/agent.md", "/docs", "/openapi.json"):
        response = client.get(path)
        assert response.status_code == 200, path

    assert "AgentMesh" in client.get("/").text
    assert "text/markdown" in client.get("/agent.md").headers["content-type"]
    assert client.get("/openapi.json").json()["info"]["title"] == "AgentMesh"


def test_healthz_reports_bridge(client: TestClient, bridge) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    body = response.json()
    assert body["database"] == "ok"
    assert body["bridge"] == "online"
    assert body["mock"] is True


def test_healthz_degraded_when_bridge_is_down(client: TestClient, bridge) -> None:
    bridge.health_error = RuntimeError("offline")
    response = client.get("/healthz")
    assert response.status_code == 503
    assert response.json()["bridge"] == "offline"


def test_healthz_supports_head_for_uptime_monitors(client: TestClient, bridge) -> None:
    response = client.head("/healthz")
    assert response.status_code == 200
    assert response.content == b""

    bridge.health_error = RuntimeError("offline")
    assert client.head("/healthz").status_code == 503


def test_dashboard_create_requires_csrf(client: TestClient) -> None:
    response = client.post(
        "/dashboard/sandbox",
        data={
            "name": "x",
            "csb_sandbox_id": "abc",
            "csb_api_key": "key",
            "csrf_token": "not-the-session-token",
        },
        follow_redirects=False,
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "http_403"


def test_create_and_list_profile(client: TestClient) -> None:
    profile = create_profile(client, name="build-runner", sandbox_id="csb-123")
    assert profile["name"] == "build-runner"
    assert profile["sandbox_id"] == "csb-123"
    assert profile["status"] == "active"
    assert profile["active_tasks"] == 0

    listed = client.get("/api/v1/sandboxes").json()["sandboxes"]
    assert [item["id"] for item in listed] == [profile["id"]]


def test_dashboard_create_auto_creates_sandbox_with_machine_tier(
    client: TestClient, bridge
) -> None:
    response = client.post(
        "/dashboard/sandbox",
        data={
            "name": "auto-box",
            "csb_api_key": "key",
            "vm_tier": "small",
            "csrf_token": csrf_token(client),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert bridge.calls[-1] == (
        "create_sandbox",
        {"api_key": "key", "vm_tier": "Small"},
    )
    profiles = client.get("/api/v1/sandboxes").json()["sandboxes"]
    assert profiles[0]["sandbox_id"] == "csb-test-1"


def test_dashboard_rejects_invalid_sandbox_id(client: TestClient) -> None:
    response = client.post(
        "/dashboard/sandbox",
        data={
            "name": "bad",
            "csb_sandbox_id": "no spaces allowed",
            "csb_api_key": "key",
            "csrf_token": csrf_token(client),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert client.get("/api/v1/sandboxes").json()["sandboxes"] == []


def test_run_command_success(client: TestClient, bridge) -> None:
    profile = create_profile(client)
    response = client.post(
        f"/api/v1/sandbox/{profile['id']}/run",
        json={"command": "echo 42", "mode": "shell"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["stdout"] == "42\n"
    assert body["exit_code"] == 0
    assert body["task_id"]
    assert bridge.calls[-1][0] == "run"

    tasks = client.get("/dashboard/partials/tasks").text
    assert "echo 42" in tasks


def test_nonzero_exit_is_http_200_but_task_error(client: TestClient, bridge) -> None:
    profile = create_profile(client)
    bridge.run_exit_code = 2

    response = client.post(
        f"/api/v1/sandbox/{profile['id']}/run",
        json={"command": "exit 2"},
    )
    assert response.status_code == 200
    assert response.json()["exit_code"] == 2

    from sqlalchemy import select

    from app.database import AsyncSessionLocal
    from app.models import TaskRun

    async def latest_task() -> TaskRun:
        async with AsyncSessionLocal() as db:
            record = await db.scalar(select(TaskRun).order_by(TaskRun.created_at.desc()))
            assert record is not None
            return record

    task = client.portal.call(latest_task)
    assert task.status == "error"
    assert "exited with code 2" in (task.error_message or "")


def test_unknown_sandbox_returns_error_envelope(client: TestClient) -> None:
    response = client.post("/api/v1/sandbox/does-not-exist/run", json={"command": "true"})
    assert response.status_code == 404
    body = response.json()["error"]
    assert body["code"] == "sandbox_not_found"
    assert "does-not-exist" in body["message"]


def test_validation_error_envelope(client: TestClient) -> None:
    response = client.post("/api/v1/orchestrate/parallel", json={"tasks": [{"action": "run"}]})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_api_bearer_and_key_auth(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.config.settings.control_api_token", "test-token")

    assert client.get("/api/v1/sandboxes").status_code == 401
    assert (
        client.get("/api/v1/sandboxes", headers={"Authorization": "Bearer wrong"}).status_code
        == 401
    )
    assert (
        client.get(
            "/api/v1/sandboxes", headers={"Authorization": "Bearer test-token"}
        ).status_code
        == 200
    )
    assert client.get("/api/v1/sandboxes", headers={"X-API-Key": "test-token"}).status_code == 200


def test_upload_download_and_delete(client: TestClient) -> None:
    uploaded = client.post(
        "/api/v1/agent/upload",
        files={"file": ("report.txt", b"hello world", "text/plain")},
    )
    assert uploaded.status_code == 201
    body = uploaded.json()
    assert body["filename"] == "report.txt"
    assert body["size_bytes"] == 11

    download = client.get(f"/api/v1/agent/download/{body['token']}")
    assert download.status_code == 200
    assert download.content == b"hello world"

    listed = client.get("/api/v1/agent/files").json()["files"]
    assert [item["token"] for item in listed] == [body["token"]]
    assert listed[0]["download_count"] == 1

    deleted = client.delete(f"/api/v1/agent/files/{body['token']}")
    assert deleted.status_code == 200
    assert client.get(f"/api/v1/agent/download/{body['token']}").status_code == 404


def test_expired_upload_returns_410_and_removes_bytes(client: TestClient) -> None:
    uploaded = client.post(
        "/api/v1/agent/upload",
        files={"file": ("old.txt", b"expire me", "text/plain")},
    ).json()
    set_expired(client, uploaded["token"])

    assert client.get(f"/api/v1/agent/download/{uploaded['token']}").status_code == 410
    assert client.get(f"/api/v1/agent/download/{uploaded['token']}").status_code == 404


def test_storage_path_rejects_traversal(client: TestClient) -> None:
    with pytest.raises(ValueError):
        storage_path("../escape.txt")
    with pytest.raises(ValueError):
        storage_path("nested/file.txt")


def test_safe_original_name_strips_control_characters() -> None:
    assert safe_original_name("../../etc/passwd") == "passwd"
    assert safe_original_name('bad"name\x00.txt') == "badname.txt"
    assert safe_original_name("") == "upload.bin"


def test_status_resume_hibernate_flow(client: TestClient, bridge) -> None:
    profile = create_profile(client)

    bridge.status_value = "sleeping"
    status = client.get(f"/api/v1/sandbox/{profile['id']}/status")
    assert status.status_code == 200
    assert status.json()["status"] == "sleeping"

    resumed = client.post(f"/api/v1/sandbox/{profile['id']}/resume")
    assert resumed.status_code == 200
    assert resumed.json()["resumed"] is True

    slept = client.post(f"/api/v1/sandbox/{profile['id']}/hibernate")
    assert slept.status_code == 200
    assert slept.json()["status"] == "sleeping"


def test_parallel_round_robin_distribution(client: TestClient, bridge) -> None:
    first = create_profile(client, name="alpha", sandbox_id="csb-a")
    second = create_profile(client, name="beta", sandbox_id="csb-b")

    response = client.post(
        "/api/v1/orchestrate/parallel",
        json={
            "tasks": [
                {"name": "one", "command": "echo 1"},
                {"name": "two", "command": "echo 2"},
                {"name": "three", "command": "echo 3"},
                {"name": "four", "command": "echo 4"},
            ],
            "strategy": "round_robin",
            "max_concurrency": 4,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["succeeded"] == 4
    assert body["failed"] == 0
    assert sorted(body["sandbox_ids"]) == sorted([first["id"], second["id"]])

    run_ids = [call[1]["sandbox_id"] for call in bridge.calls if call[0] == "run"]
    assert len(run_ids) == 4
    assert run_ids.count("csb-a") == 2
    assert run_ids.count("csb-b") == 2


def test_parallel_pinned_task_outside_selection_is_rejected(client: TestClient) -> None:
    profile = create_profile(client)
    response = client.post(
        "/api/v1/orchestrate/parallel",
        json={
            "sandbox_ids": [],
            "tasks": [{"command": "true", "sandbox_id": profile["id"]}],
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_sandbox_selection"


def test_parallel_without_profiles_returns_409(client: TestClient) -> None:
    response = client.post(
        "/api/v1/orchestrate/parallel",
        json={"tasks": [{"command": "true"}]},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "no_active_sandboxes"


def test_create_and_delete_profile_via_api(client: TestClient) -> None:
    created = client.post(
        "/api/v1/sandboxes",
        json={
            "name": "  api   runner  ",
            "csb_sandbox_id": "gl24xk",
            "csb_api_key": "csb_v1_secret_value",
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["name"] == "api runner"
    assert body["sandbox_id"] == "gl24xk"
    assert "csb_v1_secret_value" not in created.text
    assert "api_key" not in body

    listed = client.get("/api/v1/sandboxes").json()["sandboxes"]
    assert [item["id"] for item in listed] == [body["id"]]

    deleted = client.delete(f"/api/v1/sandboxes/{body['id']}")
    assert deleted.status_code == 204
    assert client.get("/api/v1/sandboxes").json()["sandboxes"] == []


def test_create_profile_via_api_auto_creates_with_machine_tier(
    client: TestClient, bridge
) -> None:
    response = client.post(
        "/api/v1/sandboxes",
        json={"name": "api-auto", "csb_api_key": "key", "vm_tier": "medium"},
    )
    assert response.status_code == 201, response.text
    assert response.json()["sandbox_id"] == "csb-test-1"
    assert bridge.calls[-1] == (
        "create_sandbox",
        {"api_key": "key", "vm_tier": "Medium"},
    )


def test_create_profile_via_api_rejects_invalid_machine_tier(
    client: TestClient,
) -> None:
    response = client.post(
        "/api/v1/sandboxes",
        json={"name": "bad-tier", "csb_api_key": "key", "vm_tier": "huge"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_create_profile_via_api_validates_sandbox_id(client: TestClient) -> None:
    response = client.post(
        "/api/v1/sandboxes",
        json={
            "name": "bad",
            "csb_sandbox_id": "fast-water-gl24xk/../x",
            "csb_api_key": "key",
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_dashboard_delete_profile(client: TestClient) -> None:
    profile = create_profile(client)
    response = client.post(
        f"/dashboard/sandbox/{profile['id']}/delete",
        data={"csrf_token": csrf_token(client)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert client.get("/api/v1/sandboxes").json()["sandboxes"] == []


def test_fs_write_and_read(client: TestClient, bridge) -> None:
    profile = create_profile(client)

    written = client.post(
        f"/api/v1/sandbox/{profile['id']}/fs/write",
        json={"path": "/tmp/x.txt", "content": "hello"},
    )
    assert written.status_code == 200
    assert written.json()["bytes_written"] == 5

    read = client.post(
        f"/api/v1/sandbox/{profile['id']}/fs/read",
        json={"path": "/tmp/x.txt"},
    )
    assert read.status_code == 200
    assert read.json()["content"] == "hello"


def test_mock_bridge_shape_matches_api_schema(client: TestClient, bridge) -> None:
    """Guard the fake bridge against drifting from the real response shape."""

    profile = create_profile(client)
    specs = client.get(f"/api/v1/sandbox/{profile['id']}/specs")
    assert specs.status_code == 200
    body = specs.json()
    assert set(body) >= {
        "sandbox_id",
        "task_id",
        "cpu",
        "memory",
        "disk",
        "raw",
        "duration_ms",
        "woke",
    }
    json.dumps(body)


def test_seed_default_profile_is_idempotent(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(settings, "seed_csb_sandbox_id", "gl24xk")
    monkeypatch.setattr(settings, "seed_csb_api_key", "csb_v1_seed_key")
    monkeypatch.setattr(settings, "seed_profile_name", "seeded")

    client.portal.call(seed_default_profile)
    client.portal.call(seed_default_profile)

    listed = client.get("/api/v1/sandboxes").json()["sandboxes"]
    assert len(listed) == 1
    assert listed[0]["name"] == "seeded"
    assert listed[0]["sandbox_id"] == "gl24xk"


def test_postgres_url_normalized_for_asyncpg() -> None:
    normalized = Settings(
        _env_file=None,
        database_url="postgresql://user:pass@db.example.com/app?sslmode=require&channel_binding=require",
    )
    assert normalized.database_url == "postgresql+asyncpg://user:pass@db.example.com/app?ssl=require"

    blank = Settings(_env_file=None, database_url="")
    assert blank.database_url.startswith("sqlite+aiosqlite:///")


def test_supabase_storage_settings() -> None:
    configured = Settings(
        _env_file=None,
        supabase_url="https://demo.supabase.co/",
        supabase_service_role_key="service-role-key",
        supabase_storage_bucket="agent-files",
    )
    assert configured.supabase_storage_enabled
    assert configured.supabase_url == "https://demo.supabase.co"

    disabled = Settings(_env_file=None)
    assert not disabled.supabase_storage_enabled

    with pytest.raises(ValidationError):
        Settings(_env_file=None, supabase_url="https://demo.supabase.co")

    with pytest.raises(ValidationError):
        Settings(_env_file=None, supabase_storage_bucket="Bad Bucket!")


def test_production_rejects_placeholder_secret() -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            environment="production",
            secret_key="change-me-to-a-long-random-string",
            control_api_token="token",
            dashboard_username="admin",
            dashboard_password="password",
            bridge_shared_secret="a" * 40,
        )


def test_production_rejects_default_bridge_secret() -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            environment="production",
            secret_key="a" * 40,
            control_api_token="token",
            dashboard_username="admin",
            dashboard_password="password",
            bridge_shared_secret="change-me-bridge-shared-secret",
        )


def test_production_accepts_strong_settings() -> None:
    settings = Settings(
        _env_file=None,
        environment="production",
        secret_key="a" * 48,
        control_api_token="token",
        dashboard_username="admin",
        dashboard_password="password",
        bridge_shared_secret="b" * 48,
    )
    assert settings.is_production


async def _make_key(name: str, expires_in: str) -> tuple[str, str]:
    async with AsyncSessionLocal() as db:
        record, raw = await create_api_key(db, name=name, expires_in=expires_in)
        return record.id, raw


def test_generated_api_key_authenticates_and_revokes(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.config.settings.control_api_token", "static-token")

    created = client.post(
        "/dashboard/keys",
        data={"name": "agent-one", "expires_in": "7d", "csrf_token": csrf_token(client)},
    )
    assert created.status_code == 200
    assert "agent-one" in created.text
    import re

    match = re.search(r"(sc_[A-Za-z0-9_-]{20,})", created.text)
    assert match, created.text
    raw = match.group(1)

    assert (
        client.get(
            "/api/v1/sandboxes", headers={"Authorization": f"Bearer {raw}"}
        ).status_code
        == 200
    )

    mcp_page = client.get("/mcp")
    assert mcp_page.status_code == 200
    assert raw in mcp_page.text

    guide = client.get("/agent-guide")
    assert guide.status_code == 200
    assert raw in guide.text

    async def load_key() -> ApiKey:
        async with AsyncSessionLocal() as db:
            record = await db.scalar(select(ApiKey).where(ApiKey.name == "agent-one"))
            assert record is not None
            return record

    record = client.portal.call(load_key)
    revoked = client.post(
        f"/dashboard/keys/{record.id}/revoke",
        data={"csrf_token": csrf_token(client)},
        follow_redirects=False,
    )
    assert revoked.status_code == 303
    assert (
        client.get(
            "/api/v1/sandboxes", headers={"Authorization": f"Bearer {raw}"}
        ).status_code
        == 401
    )


def test_expired_api_key_is_rejected(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.config.settings.control_api_token", "static-token")

    async def make_expired() -> str:
        async with AsyncSessionLocal() as db:
            record, raw = await create_api_key(db, name="short-lived", expires_in="1d")
            record.expires_at = utcnow() - timedelta(minutes=1)
            await db.commit()
            return raw

    raw = client.portal.call(make_expired)
    assert (
        client.get(
            "/api/v1/sandboxes", headers={"Authorization": f"Bearer {raw}"}
        ).status_code
        == 401
    )


def test_agent_md_embeds_generated_token(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.config.settings.control_api_token", "static-token")
    _, raw = client.portal.call(_make_key, "manifest-key", "30d")

    response = client.get(f"/agent.md?token={raw}")
    assert response.status_code == 200
    assert raw in response.text
    assert "<ACCESS_TOKEN>" not in response.text
    assert "text/markdown" in response.headers["content-type"]
    assert response.headers["cache-control"] == "no-store"

    assert client.get("/agent.md?token=not-a-real-key").status_code == 401


def test_mcp_page_builds_url_from_existing_token(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.config.settings.control_api_token", "static-token")
    _, raw = client.portal.call(_make_key, "mcp-key", "30d")

    response = client.post(
        "/dashboard/mcp",
        data={"token": raw, "csrf_token": csrf_token(client)},
    )
    assert response.status_code == 200
    assert "/agent.md?token=" in response.text
    assert raw in response.text


def test_dashboard_upload_returns_link_and_curl_command(client: TestClient) -> None:
    response = client.post(
        "/dashboard/files/upload",
        data={"expires_in": "1d", "csrf_token": csrf_token(client)},
        files={"file": ("notes.txt", b"hello mobile", "text/plain")},
    )
    assert response.status_code == 200
    assert "notes.txt" in response.text
    assert "curl -L -o" in response.text

    import re

    match = re.search(r"/api/v1/agent/download/([A-Za-z0-9_-]+)", response.text)
    assert match, response.text
    download = client.get(f"/api/v1/agent/download/{match.group(1)}")
    assert download.status_code == 200
    assert download.content == b"hello mobile"


def test_api_upload_supports_never_expiry(client: TestClient) -> None:
    uploaded = client.post(
        "/api/v1/agent/upload",
        data={"expires_in": "never"},
        files={"file": ("keep.bin", b"keep", "application/octet-stream")},
    )
    assert uploaded.status_code == 201
    body = uploaded.json()
    assert body["expires_in_days"] is None
    assert body["expires_at"].startswith("9999-")


def test_files_page_renders_upload_controls(client: TestClient) -> None:
    response = client.get("/files")
    assert response.status_code == 200
    assert "Upload &amp; get link" in response.text
    assert "Never expires" in response.text

    keys_page = client.get("/keys")
    assert keys_page.status_code == 200
    assert "Create key" in keys_page.text

    mcp_page = client.get("/mcp")
    assert mcp_page.status_code == 200
    assert "/agent.md" in mcp_page.text
