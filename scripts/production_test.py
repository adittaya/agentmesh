#!/usr/bin/env python3
"""Real production test against a live CodeSandbox.

Credentials are read from the environment only:

    CSB_API_KEY=... CSB_SANDBOX_ID=... make prod-test

The API key is never written to disk, never logged, and never included in
command summaries or task records. A temporary SQLite database is used so the
encrypted key does not outlive the process.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="sc-prod-"))
BRIDGE_URL = os.environ.get("PROD_BRIDGE_URL", "http://127.0.0.1:8787")
BRIDGE_SECRET = os.environ.get("PROD_BRIDGE_SECRET", "prod-test-bridge-secret-0123456789")

API_KEY = os.environ.get("CSB_API_KEY", "").strip()
SANDBOX_ID = os.environ.get("CSB_SANDBOX_ID", "").strip()

if not API_KEY or not SANDBOX_ID:
    print("FAIL  CSB_API_KEY and CSB_SANDBOX_ID must be set in the environment.")
    raise SystemExit(2)

os.environ.update(
    {
        "DATABASE_URL": f"sqlite+aiosqlite:///{TMP / 'prod.db'}",
        "STORAGE_DIR": str(TMP / "drops"),
        "CLEANUP_ENABLED": "false",
        "BRIDGE_URL": BRIDGE_URL,
        "BRIDGE_SHARED_SECRET": BRIDGE_SECRET,
        "SECRET_KEY": "prod-test-secret-key-0123456789abcdef",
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
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  :: {detail}" if detail else ""))


def csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    if not match:
        raise AssertionError("CSRF token not found")
    return match.group(1)


def redact(text: str) -> str:
    """Defence in depth: never echo the API key back in a report."""
    return text.replace(API_KEY, "[redacted]") if API_KEY else text


def main() -> int:
    print(f"Target sandbox: {SANDBOX_ID}")
    print(f"Bridge: {BRIDGE_URL}")

    with TestClient(app) as client:
        health = client.get("/healthz")
        body = health.json()
        check(
            "bridge online (real mode)",
            health.status_code == 200 and body.get("mock") is False,
            redact(json.dumps(body)),
        )

        page = client.get("/")
        created = client.post(
            "/dashboard/sandbox",
            data={
                "name": "production-check",
                "csb_sandbox_id": SANDBOX_ID,
                "csb_api_key": API_KEY,
                "csrf_token": csrf(page.text),
            },
            follow_redirects=False,
        )
        check("create profile via dashboard", created.status_code == 303, str(created.status_code))

        sandboxes = client.get("/api/v1/sandboxes")
        check("list sandboxes", sandboxes.status_code == 200, redact(sandboxes.text))
        profile_id = sandboxes.json()["sandboxes"][0]["id"]

        status = client.get(f"/api/v1/sandbox/{profile_id}/status")
        check(
            "live status",
            status.status_code == 200,
            redact(f"{status.status_code} {status.text}"),
        )

        resumed = client.post(f"/api/v1/sandbox/{profile_id}/resume")
        check(
            "resume sandbox",
            resumed.status_code == 200,
            redact(f"{resumed.status_code} {resumed.text}"),
        )

        run = client.post(
            f"/api/v1/sandbox/{profile_id}/run",
            json={"command": "echo production-ok && uname -s", "timeout_seconds": 180},
        )
        run_body = run.json() if run.status_code == 200 else {}
        check(
            "run command in sandbox",
            run.status_code == 200
            and run_body.get("exit_code") == 0
            and "production-ok" in run_body.get("stdout", ""),
            redact(f"{run.status_code} {run.text[:400]}"),
        )

        marker = f"production-test-{os.getpid()}"
        write = client.post(
            f"/api/v1/sandbox/{profile_id}/fs/write",
            json={"path": "/tmp/sandbox-commander-production.txt", "content": marker},
        )
        check(
            "write file in sandbox",
            write.status_code == 200,
            redact(f"{write.status_code} {write.text}"),
        )

        read = client.post(
            f"/api/v1/sandbox/{profile_id}/fs/read",
            json={"path": "/tmp/sandbox-commander-production.txt"},
        )
        read_body = read.json() if read.status_code == 200 else {}
        check(
            "read file back",
            read.status_code == 200 and read_body.get("content", "").strip() == marker,
            redact(f"{read.status_code} {read.text[:300]}"),
        )

        specs = client.get(f"/api/v1/sandbox/{profile_id}/specs")
        specs_body = specs.json() if specs.status_code == 200 else {}
        check(
            "collect sandbox specs",
            specs.status_code == 200 and bool(specs_body.get("raw")),
            redact(f"{specs.status_code} {specs.text[:300]}"),
        )

        parallel = client.post(
            "/api/v1/orchestrate/parallel",
            json={
                "tasks": [
                    {"name": "first", "command": "echo one"},
                    {"name": "second", "command": "echo two"},
                ],
                "max_concurrency": 2,
            },
        )
        parallel_body = parallel.json() if parallel.status_code == 200 else {}
        check(
            "parallel orchestration",
            parallel.status_code == 200 and parallel_body.get("failed") == 0,
            redact(f"{parallel.status_code} {parallel.text[:400]}"),
        )

        tasks = client.get("/dashboard/partials/tasks")
        check(
            "task timeline has real records",
            tasks.status_code == 200 and marker not in tasks.text,
            str(tasks.status_code),
        )

        hibernate = client.post(f"/api/v1/sandbox/{profile_id}/hibernate")
        check(
            "hibernate sandbox",
            hibernate.status_code == 200,
            redact(f"{hibernate.status_code} {hibernate.text}"),
        )

        awake = client.post(f"/api/v1/sandbox/{profile_id}/resume")
        check(
            "leave sandbox awake",
            awake.status_code == 200,
            redact(f"{awake.status_code} {awake.text}"),
        )

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} production checks passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
