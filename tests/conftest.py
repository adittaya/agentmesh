"""Shared pytest fixtures: temp database/storage and a fake bridge."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest

TMP_ROOT = Path(tempfile.mkdtemp(prefix="sc-pytest-"))

# Configuration must be set before the app package is imported.
os.environ.update(
    {
        "ENVIRONMENT": "test",
        "SECRET_KEY": "pytest-secret-key-0123456789abcdefghij",
        "CONTROL_API_TOKEN": "",
        "DASHBOARD_USERNAME": "",
        "DASHBOARD_PASSWORD": "",
        "PUBLIC_BASE_URL": "",
        "COOKIE_SECURE": "false",
        "DATABASE_URL": f"sqlite+aiosqlite:///{TMP_ROOT / 'test.db'}",
        "STORAGE_DIR": str(TMP_ROOT / "drops"),
        "CLEANUP_ENABLED": "false",
    }
)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app.ai.models import (  # noqa: E402
    AIConversation,
    AIConversationTurn,
    AICredentialModelQuota,
    AICustomProvider,
    AIErrorLog,
    AIGeneration,
    AIModel,
    AIModelProfile,
    AIProfileToken,
    AIProviderConfig,
    AIProviderCredential,
    AIRoutingEvent,
    AIToolExecutionLedger,
    AIUsageRecord,
    MCPInstance,
    MCPInstanceModel,
    MCPInstanceProfile,
    UniversalAlias,
    UniversalAliasImplementation,
)
from app.database import AsyncSessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    AgentFile,
    ApiKey,
    Integration,
    OAuthClientConfig,
    PackagePlan,
    Project,
    ProviderConnection,
    SandboxProfile,
    TaskRun,
    ToolPermission,
    User,
    utcnow,
)
from app.project_context import DEFAULT_PROJECT_ID  # noqa: E402


class FakeBridge:
    """In-memory stand-in for the Node bridge."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.run_exit_code = 0
        self.status_value = "active"
        self.health_error: Exception | None = None

    def record(self, name: str, **payload: Any) -> None:
        self.calls.append((name, payload))

    async def close(self) -> None:
        return None

    async def health(self, timeout_seconds: float = 3.0) -> dict[str, Any]:
        if self.health_error:
            raise self.health_error
        return {"status": "ok", "mock": True, "version": "1.0.0"}

    async def run(self, api_key: str, sandbox_id: str, **kwargs: Any) -> dict[str, Any]:
        self.record("run", sandbox_id=sandbox_id, **kwargs)
        return {
            "stdout": "42\n",
            "stderr": "",
            "exit_code": self.run_exit_code,
            "timed_out": False,
            "duration_ms": 4,
            "woke": False,
        }

    async def write_file(
        self, api_key: str, sandbox_id: str, **kwargs: Any
    ) -> dict[str, Any]:
        self.record("write_file", sandbox_id=sandbox_id, **kwargs)
        content = str(kwargs.get("content", ""))
        return {
            "path": kwargs.get("path"),
            "bytes_written": len(content.encode()),
            "duration_ms": 1,
            "woke": False,
        }

    async def read_file(
        self, api_key: str, sandbox_id: str, **kwargs: Any
    ) -> dict[str, Any]:
        self.record("read_file", sandbox_id=sandbox_id, **kwargs)
        return {
            "path": kwargs.get("path"),
            "content": "hello",
            "encoding": kwargs.get("encoding", "text"),
            "size_bytes": 5,
            "truncated": False,
            "duration_ms": 1,
            "woke": False,
        }

    async def specs(self, api_key: str, sandbox_id: str) -> dict[str, Any]:
        self.record("specs", sandbox_id=sandbox_id)
        return {
            "cpu": {"cores": 4, "raw": "4"},
            "memory": {"raw": "Mem: 8Gi"},
            "disk": {"raw": "40G"},
            "raw": "###CPU###\n4",
            "duration_ms": 2,
            "woke": False,
        }

    async def status(self, api_key: str, sandbox_id: str) -> dict[str, Any]:
        self.record("status", sandbox_id=sandbox_id)
        return {"status": self.status_value, "detail": None}

    async def resume(self, api_key: str, sandbox_id: str) -> dict[str, Any]:
        self.record("resume", sandbox_id=sandbox_id)
        return {"bootup_type": "RESUME", "resumed": True}

    async def hibernate(self, api_key: str, sandbox_id: str) -> dict[str, Any]:
        self.record("hibernate", sandbox_id=sandbox_id)
        return {"status": "sleeping"}

    async def create_sandbox(self, api_key: str, **kwargs: Any) -> dict[str, Any]:
        self.record("create_sandbox", api_key=api_key, **kwargs)
        return {"sandbox_id": "csb-test-1", "bootup_type": "RUNNING", "status": "active"}


async def _truncate() -> None:
    async with AsyncSessionLocal() as db:
        # AI tables first: implementation/assignment/profile children before
        # the parents they reference.
        await db.execute(delete(AICredentialModelQuota))
        await db.execute(delete(MCPInstanceProfile))
        await db.execute(delete(UniversalAliasImplementation))
        await db.execute(delete(MCPInstanceModel))
        await db.execute(delete(UniversalAlias))
        await db.execute(delete(MCPInstance))
        await db.execute(delete(AIProfileToken))
        await db.execute(delete(AIModelProfile))
        await db.execute(delete(AIModel))
        await db.execute(delete(AIProviderCredential))
        await db.execute(delete(AIProviderConfig))
        await db.execute(delete(AICustomProvider))
        await db.execute(delete(AIUsageRecord))
        await db.execute(delete(AIErrorLog))
        await db.execute(delete(AIToolExecutionLedger))
        await db.execute(delete(AIGeneration))
        await db.execute(delete(AIConversationTurn))
        await db.execute(delete(AIConversation))
        await db.execute(delete(AIRoutingEvent))
        await db.execute(delete(TaskRun))
        await db.execute(delete(PackagePlan))
        await db.execute(delete(AgentFile))
        await db.execute(delete(ApiKey))
        await db.execute(delete(SandboxProfile))
        await db.execute(delete(ToolPermission))
        await db.execute(delete(ProviderConnection))
        await db.execute(delete(Integration))
        await db.execute(delete(OAuthClientConfig))
        await db.execute(delete(Project))
        await db.execute(delete(User))
        db.add(
            Project(
                id=DEFAULT_PROJECT_ID,
                name="Default",
                description="The original AgentMesh workspace.",
                is_default=True,
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        await db.commit()


@pytest.fixture(scope="session")
def client() -> TestClient:
    with TestClient(app) as test_client:
        test_client.app.state.bridge = FakeBridge()
        yield test_client


@pytest.fixture()
def bridge(client: TestClient) -> FakeBridge:
    fake = client.app.state.bridge
    assert isinstance(fake, FakeBridge)
    fake.calls.clear()
    fake.run_exit_code = 0
    fake.status_value = "active"
    fake.health_error = None
    return fake


@pytest.fixture(autouse=True)
def clean_state(client: TestClient) -> None:
    client.cookies.clear()
    client.portal.call(_truncate)
    drops = TMP_ROOT / "drops"
    for item in drops.iterdir() if drops.exists() else []:
        if item.is_file():
            item.unlink()
    yield
    client.cookies.clear()
    client.portal.call(_truncate)


@pytest.fixture(scope="session", autouse=True)
def cleanup_tmp() -> None:
    yield
    shutil.rmtree(TMP_ROOT, ignore_errors=True)


def csrf_token(client: TestClient) -> str:
    import re

    page = client.get("/")
    assert page.status_code == 200
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert match, "CSRF token not rendered"
    return match.group(1)


def create_profile(
    client: TestClient,
    *,
    name: str = "test-box",
    sandbox_id: str | None = "csb-test-1",
    api_key: str = "fake-key",
) -> dict[str, Any]:
    data = {
        "name": name,
        "csb_api_key": api_key,
        "csrf_token": csrf_token(client),
    }
    if sandbox_id is not None:
        data["csb_sandbox_id"] = sandbox_id
    response = client.post(
        "/dashboard/sandbox",
        data=data,
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    profiles = client.get("/api/v1/sandboxes").json()["sandboxes"]
    return next(item for item in profiles if item["name"] == name)


async def expire_file(token: str) -> None:
    async with AsyncSessionLocal() as db:
        record = await db.scalar(select(AgentFile).where(AgentFile.token == token))
        assert record is not None
        record.expires_at = utcnow()
        await db.commit()


def set_expired(client: TestClient, token: str) -> None:
    client.portal.call(expire_file, token)
