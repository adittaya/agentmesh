#!/usr/bin/env python3
"""End-to-end smoke test: FastAPI + the real Node bridge in mock mode.

Run with:  make e2e
It boots the bridge on a spare local port, seeds a profile through the
dashboard (including CSRF), then exercises every agent-facing endpoint.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = 8797
SECRET = "e2e-bridge-secret-0123456789abcdef"
TMP = Path(tempfile.mkdtemp(prefix="sc-e2e-"))

os.environ.update(
    {
        "DATABASE_URL": f"sqlite+aiosqlite:///{TMP / 'e2e.db'}",
        "STORAGE_DIR": str(TMP / "drops"),
        "CLEANUP_ENABLED": "false",
        "BRIDGE_URL": f"http://127.0.0.1:{PORT}",
        "BRIDGE_SHARED_SECRET": SECRET,
        "SECRET_KEY": "e2e-secret-key-0123456789abcdefghij",
        "ENVIRONMENT": "test",
        "CONTROL_API_TOKEN": "",
        "DASHBOARD_USERNAME": "",
        "DASHBOARD_PASSWORD": "",
    }
)

sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition: object, detail: str = "") -> None:
    ok = bool(condition)
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  :: {detail}" if detail and not ok else ""))


def start_bridge() -> subprocess.Popen[bytes]:
    env = {
        **os.environ,
        "MOCK_CODESANDBOX": "true",
        "BRIDGE_PORT": str(PORT),
        "BRIDGE_HOST": "127.0.0.1",
        "BRIDGE_SHARED_SECRET": SECRET,
    }
    process = subprocess.Popen(
        ["node", "src/server.js"],
        cwd=ROOT / "bridge",
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(80):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=1):
                return process
        except Exception:
            time.sleep(0.1)
    process.terminate()
    raise RuntimeError("Mock bridge failed to start. Run `npm install` in bridge/.")


def csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    if not match:
        raise AssertionError("CSRF token not found in dashboard HTML")
    return match.group(1)


def main() -> int:
    bridge = start_bridge()
    try:
        with TestClient(app) as client:
            health = client.get("/healthz")
            check("healthz 200", health.status_code == 200, health.text)
            check("bridge online", health.json().get("bridge") == "online", health.text)

            page = client.get("/")
            created = client.post(
                "/dashboard/sandbox",
                data={
                    "name": "E2E Box",
                    "csb_sandbox_id": "sb-e2e-1",
                    "csb_api_key": "fake-key",
                    "csrf_token": csrf(page.text),
                },
                follow_redirects=False,
            )
            check("dashboard create profile", created.status_code == 303, str(created.status_code))

            listed = client.get("/api/v1/sandboxes")
            check("list sandboxes", listed.status_code == 200, listed.text)
            profile_id = listed.json()["sandboxes"][0]["id"]

            run = client.post(
                f"/api/v1/sandbox/{profile_id}/run",
                json={"command": "echo hi", "mode": "shell"},
            )
            check("run command", run.status_code == 200 and run.json()["exit_code"] == 0, run.text)

            write = client.post(
                f"/api/v1/sandbox/{profile_id}/fs/write",
                json={"path": "/tmp/e2e.txt", "content": "hello"},
            )
            check("fs write", write.status_code == 200, write.text)

            read = client.post(
                f"/api/v1/sandbox/{profile_id}/fs/read",
                json={"path": "/tmp/e2e.txt"},
            )
            check(
                "fs read",
                read.status_code == 200 and read.json()["content"] == "hello",
                read.text,
            )

            specs = client.get(f"/api/v1/sandbox/{profile_id}/specs")
            check("specs", specs.status_code == 200 and specs.json()["cpu"], specs.text)

            status = client.get(f"/api/v1/sandbox/{profile_id}/status")
            check("status", status.status_code == 200, status.text)

            hibernate = client.post(f"/api/v1/sandbox/{profile_id}/hibernate")
            check("hibernate", hibernate.status_code == 200, hibernate.text)

            resume = client.post(f"/api/v1/sandbox/{profile_id}/resume")
            check("resume", resume.status_code == 200, resume.text)

            upload = client.post(
                "/api/v1/agent/upload",
                files={"file": ("hello.txt", b"hello world", "text/plain")},
            )
            check("upload artifact", upload.status_code == 201, upload.text)
            token = upload.json()["token"]

            download = client.get(f"/api/v1/agent/download/{token}")
            check(
                "public download",
                download.status_code == 200 and download.content == b"hello world",
                str(download.status_code),
            )

            files = client.get("/api/v1/agent/files")
            check("list artifacts", files.status_code == 200, files.text)

            deleted = client.delete(f"/api/v1/agent/files/{token}")
            check("delete artifact", deleted.status_code == 200, deleted.text)

            parallel = client.post(
                "/api/v1/orchestrate/parallel",
                json={
                    "tasks": [
                        {"command": "echo a"},
                        {"command": "echo b"},
                        {"action": "specs"},
                    ],
                    "max_concurrency": 3,
                },
            )
            check(
                "parallel orchestration",
                parallel.status_code == 200 and parallel.json()["failed"] == 0,
                parallel.text,
            )

            invalid = client.post("/api/v1/orchestrate/parallel", json={"tasks": [{"action": "run"}]})
            check(
                "validation envelope",
                invalid.status_code == 422
                and invalid.json()["error"]["code"] == "validation_error",
                invalid.text,
            )

            missing = client.post("/api/v1/sandbox/nope/run", json={"command": "true"})
            check(
                "not-found envelope",
                missing.status_code == 404
                and missing.json()["error"]["code"] == "sandbox_not_found",
                missing.text,
            )

            tasks = client.get("/dashboard/partials/tasks")
            check("tasks partial", tasks.status_code == 200, str(tasks.status_code))

            system = client.get("/dashboard/partials/system-status")
            check("system status partial", system.status_code == 200, str(system.status_code))
    finally:
        bridge.terminate()
        try:
            bridge.wait(timeout=5)
        except subprocess.TimeoutExpired:
            bridge.kill()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} checks passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
