"""Tests for the modular Universal Package Downloader feature."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.database import AsyncSessionLocal
from app.features.packages.bundle import Artifact, build_manifest, verify_bundle, write_bundle
from app.features.packages.commands import (
    assemble_bundle_command,
    offline_install_command,
    parse_status,
    q,
    status_command,
)
from app.features.packages.detect import (
    assert_manager_compatible,
    normalize_arch,
    parse_os_release,
    select_manager,
)
from app.features.packages.download import call_download_service
from app.features.packages.errors import PackageManagerMismatch
from app.services.api_keys import create_api_key
from app.services.integrations import get_integration, update_integration_config
from tests.conftest import FakeBridge, create_profile

OS_RELEASE = (
    'NAME="Ubuntu"\nID=ubuntu\nID_LIKE=debian\nVERSION_CODENAME=jammy\n'
    'PRETTY_NAME="Ubuntu 22.04 LTS"\n'
)


def _run_result(stdout: str, exit_code: int = 0) -> dict[str, Any]:
    return {
        "stdout": stdout,
        "stderr": "",
        "exit_code": exit_code,
        "timed_out": False,
        "duration_ms": 1,
        "woke": False,
    }


def _patch_bridge_runs(bridge: FakeBridge, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the fake bridge answer package-specific commands realistically."""

    async def fake_run(_api_key: str, sandbox_id: str, **kwargs: Any) -> dict[str, Any]:
        bridge.record("run", sandbox_id=sandbox_id, **kwargs)
        command = str(kwargs.get("command") or "")
        if "os-release" in command:
            return _run_result(OS_RELEASE + "\n__AGENTMESH_ARCH__\nx86_64\n")
        if "apt-get -s" in command:
            return _run_result("Inst nginx (1.24.0) Ubuntu/jammy\n")
        if "dpkg-query" in command:
            return _run_result("install ok installed 1.24.0\n")
        return _run_result("installed ok\n")

    monkeypatch.setattr(bridge, "run", fake_run)


async def _fake_artifacts(
    _integration: Any,
    _config: dict[str, Any],
    _target: Any,
    packages: list[dict[str, Any]],
    *,
    offline: bool = True,
    service_tool: str | None = None,
) -> list[Artifact]:
    return [
        Artifact(
            filename=f"{item['name']}-1.0.deb",
            content=b"fake package bytes",
            package=str(item["name"]),
            version="1.0",
        )
        for item in packages
    ]


async def _configure(require_approval: bool = True) -> None:
    async with AsyncSessionLocal() as db:
        await get_integration(db, "package_downloader")
        await update_integration_config(
            db, "package_downloader", {"require_approval": require_approval}
        )


# --- pure helpers -----------------------------------------------------------


def test_os_detection_and_manager_selection() -> None:
    info = parse_os_release(OS_RELEASE)
    assert info["ID"] == "ubuntu"
    assert select_manager(info["ID"], info["ID_LIKE"]) == "apt"
    assert select_manager("fedora") == "rpm"
    assert select_manager("alpine") == "apk"
    assert normalize_arch("aarch64") == "arm64"
    assert normalize_arch("x86_64") == "amd64"


def test_incompatible_manager_is_rejected() -> None:
    from app.features.packages.detect import target_from_override

    target = target_from_override({"os": "alpine", "arch": "x86_64"})
    with pytest.raises(PackageManagerMismatch) as exc:
        assert_manager_compatible("apt", target)
    assert exc.value.code == "incompatible_package_manager"


def test_dynamic_values_are_shell_quoted() -> None:
    assert q("pkg; rm -rf /") == "'pkg; rm -rf /'"
    command = offline_install_command("pip", ["bad;name.whl"], "/tmp/x")
    assert "--no-index" in command and "--no-deps" in command
    assert "'/tmp/x/artifacts/bad;name.whl'" in command  # quoted, never raw shell text
    assert "--offline" in offline_install_command("uv", ["pkg.whl"], "/tmp/x")
    assert "--no-network" in offline_install_command("apk", ["pkg.apk"], "/tmp/x")
    assert "sudo" in offline_install_command("apt", ["pkg.deb"], "/tmp/x")


def test_status_parsing() -> None:
    assert parse_status("apt", "nginx", "install ok installed 1.2")["installed"] is True
    assert parse_status("apt", "nginx", "")["installed"] is False
    assert "dpkg-query" in status_command("apt", "ng'in'x")
    assert "ng'in'x" not in status_command("apt", "ng'in'x")


def test_bundle_round_trip_and_tamper_detection(tmp_path: Any) -> None:
    from app.features.packages.detect import target_from_override

    target = target_from_override({"os": "ubuntu", "arch": "amd64", "distro": "Ubuntu"})
    artifact = Artifact("nginx_1.0_amd64.deb", b"payload", "nginx", "1.0")
    manifest = build_manifest(target, [{"name": "nginx"}], [artifact], include_dependencies=True)
    path = tmp_path / "bundle.tar.gz"
    meta = write_bundle(path, manifest, [artifact])
    assert verify_bundle(path, meta["sha256"])["artifacts"][0]["sha256"] == artifact.sha256
    path.write_bytes(b"corrupted")
    from app.features.packages.errors import PackageBundleError

    with pytest.raises(PackageBundleError):
        verify_bundle(path, meta["sha256"])


def test_assemble_command_verifies_checksum() -> None:
    command = assemble_bundle_command("/tmp/plan", "a" * 64)
    assert "sha256sum -c" in command and "base64 -d" in command
    assert "a" * 64 in command
    with pytest.raises(ValueError):
        assemble_bundle_command("/tmp/plan", "not-a-checksum")


def test_download_service_endpoint_overrides_integration_endpoint(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`service_endpoint` must win over the integration's local REST endpoint."""

    config = {
        "service_endpoint": "https://download.example.test/mcp",
        "access_token": "svc-token",
    }
    captured: dict[str, Any] = {}

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self) -> dict[str, Any]:
            return {"jsonrpc": "2.0", "id": "agentmesh-package_downloader", "result": {}}

    class FakeClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "FakeClient":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def post(self, url: str, **kwargs: Any) -> FakeResponse:
            captured["url"] = url
            captured["headers"] = kwargs["headers"]
            captured["payload"] = kwargs["json"]
            return FakeResponse()

    async def _safe_url(url: str) -> str:
        return url

    async def _run() -> dict[str, Any]:
        async with AsyncSessionLocal() as db:
            await update_integration_config(db, "package_downloader", config)
            integration = await get_integration(db, "package_downloader")
        assert integration is not None
        assert integration.endpoint == "/api/v1/packages"
        assert "endpoint" not in config
        return await call_download_service(
            integration,
            config,
            "download_package",
            {"packages": [{"name": "curl"}]},
        )

    async def _reset() -> None:
        async with AsyncSessionLocal() as db:
            record = await get_integration(db, "package_downloader")
            assert record is not None
            record.config_encrypted = None
            await db.commit()

    monkeypatch.setattr("app.services.mcp_gateway.assert_safe_upstream_url", _safe_url)
    monkeypatch.setattr("app.services.mcp_gateway.httpx.AsyncClient", FakeClient)

    try:
        result = client.portal.call(_run)
        assert result["endpoint"] == "https://download.example.test/mcp"
        assert captured["url"] == "https://download.example.test/mcp"
        assert captured["headers"]["Authorization"] == "Bearer svc-token"
        assert captured["payload"]["params"]["name"] == "download_package"
    finally:
        client.portal.call(_reset)


# --- API workflow -----------------------------------------------------------


def test_download_install_status_and_cleanup_workflow(
    client: TestClient,
    bridge: FakeBridge,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client.portal.call(_configure)
    _patch_bridge_runs(bridge, monkeypatch)
    monkeypatch.setattr(
        "app.features.packages.service.fetch_artifacts", _fake_artifacts
    )
    profile = create_profile(client)

    response = client.post(
        "/api/v1/packages/download",
        json={
            "sandbox_id": profile["id"],
            "packages": [{"name": "nginx", "version": "1.24.0"}],
            "offline": True,
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["plan_id"]
    assert data["approval_token"]
    assert data["target"]["manager"] == "apt"
    assert data["target"]["distro"] == "Ubuntu 22.04 LTS"
    assert data["bundle"]["transferred"] is True
    assert data["bundle"]["sha256"]
    assert any(call[0] == "write_file" for call in bridge.calls)

    plan_id = data["plan_id"]
    token = data["approval_token"]

    denied = client.post(
        "/api/v1/packages/install",
        json={"sandbox_id": profile["id"], "plan_id": plan_id},
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "package_approval_required"

    installed = client.post(
        "/api/v1/packages/install",
        json={
            "sandbox_id": profile["id"],
            "plan_id": plan_id,
            "approval_token": token,
        },
    )
    assert installed.status_code == 200, installed.text
    assert installed.json()["status"] == "installed"
    commands = [str(call[1].get("command") or "") for call in bridge.calls if call[0] == "run"]
    assert any("sha256sum -c" in command for command in commands)
    assert any("apt-get install" in command and "--no-download" in command for command in commands)
    assert any("rm -rf" in command for command in commands)

    status = client.post(
        "/api/v1/packages/status",
        json={"sandbox_id": profile["id"], "package": "nginx", "manager": "apt", "plan_id": plan_id},
    )
    assert status.status_code == 200
    assert status.json()["installed"] is True
    assert status.json()["plan"]["status"] == "installed"

    plans = client.get("/api/v1/packages/plans")
    assert plans.status_code == 200
    assert any(item["plan_id"] == plan_id for item in plans.json()["plans"])

    deleted = client.delete(f"/api/v1/packages/plans/{plan_id}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    assert client.get(f"/api/v1/packages/plans/{plan_id}").status_code == 404


def test_explicit_target_works_without_sandbox(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.portal.call(_configure)
    monkeypatch.setattr("app.features.packages.service.fetch_artifacts", _fake_artifacts)

    resolved = client.post(
        "/api/v1/packages/resolve-dependencies",
        json={"target": {"os": "alpine", "arch": "x86_64"}, "packages": [{"name": "curl"}]},
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["manager"] == "apk"
    assert resolved.json()["source"] == "requested_only"

    bad = client.post(
        "/api/v1/packages/download",
        json={
            "target": {"os": "alpine", "arch": "x86_64"},
            "manager": "apt",
            "packages": [{"name": "curl"}],
        },
    )
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "incompatible_package_manager"

    good = client.post(
        "/api/v1/packages/download",
        json={
            "target": {"os": "alpine", "arch": "aarch64"},
            "packages": [{"name": "curl"}],
            "offline": False,
        },
    )
    assert good.status_code == 200, good.text
    assert good.json()["target"]["arch"] == "arm64"
    assert good.json()["bundle"]["transferred"] is False
    assert good.json()["artifacts"]


def test_invalid_package_names_are_rejected(client: TestClient) -> None:
    response = client.post(
        "/api/v1/packages/resolve-dependencies",
        json={"target": {"os": "ubuntu", "arch": "amd64"}, "packages": [{"name": "pkg; rm -rf /"}]},
    )
    assert response.status_code == 422


def test_packages_scope_is_required(client: TestClient) -> None:
    async def make_key() -> str:
        async with AsyncSessionLocal() as db:
            _record, raw = await create_api_key(
                db, name="sandbox-only", expires_in=None, scopes=["sandbox"]
            )
            return raw

    token = client.portal.call(make_key)
    response = client.post(
        "/api/v1/packages/status",
        headers={"Authorization": f"Bearer {token}"},
        json={"sandbox_id": "csb-test-1", "package": "nginx"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["details"] == {"required_scope": "packages"}


def test_tool_registry_exposes_four_tools(client: TestClient) -> None:
    response = client.get("/api/v1/integrations/tools")
    assert response.status_code == 200
    names = {item["name"] for item in response.json()["tools"]}
    assert {
        "download_package",
        "install_package",
        "resolve_dependencies",
        "get_package_status",
    } <= names
