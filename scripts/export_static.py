#!/usr/bin/env python3
"""Export a static, interactive demo of the dashboard for Firebase Hosting.

Firebase Hosting's free (Spark) tier can only serve static assets. This script
renders the real Jinja templates with seeded demo data and adds a small client
side shim so the UI remains interactive without the FastAPI backend.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
BRIDGE_PORT = 8798
PROJECT_URL = "https://sandbox-commander-9f3a.web.app"

SAMPLES = [
    ("release-2026.11.10.zip", b"PK\x03\x04 demo artifact\n" * 64, "application/zip"),
    ("eval-results.csv", b"suite,score\nunit,0.98\nintegration,0.94\n", "text/csv"),
    ("build-manifest.json", b'{"entry":"app.js","hash":"9f3a"}\n', "application/json"),
]


def sample_token(index: int) -> str:
    return f"demo-token-{index:02d}-" + "x" * 24


TMP = Path(tempfile.mkdtemp(prefix="sc-static-"))
os.environ.update(
    {
        "DATABASE_URL": f"sqlite+aiosqlite:///{TMP / 'demo.db'}",
        "STORAGE_DIR": str(TMP / "drops"),
        "CLEANUP_ENABLED": "false",
        "BRIDGE_URL": f"http://127.0.0.1:{BRIDGE_PORT}",
        "BRIDGE_SHARED_SECRET": "static-export-secret-0123456789",
        "SECRET_KEY": "static-export-secret-key-0123456789abcdef",
        "PUBLIC_BASE_URL": PROJECT_URL,
        "ENVIRONMENT": "staging",
        "CONTROL_API_TOKEN": "",
        "DASHBOARD_USERNAME": "",
        "DASHBOARD_PASSWORD": "",
    }
)

sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app.database import AsyncSessionLocal, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AgentFile, SandboxProfile, TaskRun, utcnow  # noqa: E402
from app.security import encrypt_secret  # noqa: E402
from app.services.files import new_expiry, storage_path  # noqa: E402


def start_bridge() -> subprocess.Popen[bytes]:
    env = {
        **os.environ,
        "MOCK_CODESANDBOX": "true",
        "BRIDGE_PORT": str(BRIDGE_PORT),
        "BRIDGE_HOST": "127.0.0.1",
        "BRIDGE_SHARED_SECRET": "static-export-secret-0123456789",
    }
    proc = subprocess.Popen(
        ["node", "src/server.js"],
        cwd=ROOT / "bridge",
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(60):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{BRIDGE_PORT}/health", timeout=1):
                return proc
        except Exception:
            time.sleep(0.1)
    proc.terminate()
    raise RuntimeError("Mock bridge did not start.")


async def seed() -> None:
    await init_db()
    now = utcnow()
    profiles = [
        SandboxProfile(
            name="build-runner-01",
            csb_sandbox_id="csb-build-9f3a01",
            csb_api_key=encrypt_secret("demo-token-not-real"),
            status="active",
            last_seen_at=now - timedelta(minutes=2),
        ),
        SandboxProfile(
            name="nightly-tests",
            csb_sandbox_id="csb-test-4b71c2",
            csb_api_key=encrypt_secret("demo-token-not-real"),
            status="sleeping",
            last_seen_at=now - timedelta(hours=6),
        ),
        SandboxProfile(
            name="render-worker-03",
            csb_sandbox_id="csb-render-77ab10",
            csb_api_key=encrypt_secret("demo-token-not-real"),
            status="error",
            last_error="CodeSandbox rejected the API token. Re-enter it from the dashboard.",
        ),
    ]
    async with AsyncSessionLocal() as db:
        db.add_all(profiles)
        await db.flush()

        tasks = [
            TaskRun(
                sandbox_id=profiles[0].id,
                sandbox_name=profiles[0].name,
                kind="run",
                summary="npm run build --workspace=web",
                status="running",
                started_at=now - timedelta(seconds=42),
            ),
            TaskRun(
                sandbox_id=profiles[0].id,
                sandbox_name=profiles[0].name,
                kind="fs_write",
                summary="/project/web/.env.production",
                status="running",
                started_at=now - timedelta(seconds=12),
                orchestration_id="demo-orchestration",
            ),
            TaskRun(
                sandbox_id=profiles[1].id,
                sandbox_name=profiles[1].name,
                kind="run",
                summary="pytest -q tests/unit",
                status="success",
                started_at=now - timedelta(minutes=18),
                finished_at=now - timedelta(minutes=17),
                exit_code=0,
                duration_ms=48_210,
                output_preview="128 passed in 48.21s",
            ),
            TaskRun(
                sandbox_id=profiles[2].id,
                sandbox_name=profiles[2].name,
                kind="specs",
                summary="Collect CPU, memory and disk specs",
                status="error",
                started_at=now - timedelta(minutes=31),
                finished_at=now - timedelta(minutes=30),
                error_message="CodeSandbox rejected the API token.",
            ),
            TaskRun(
                sandbox_id=profiles[0].id,
                sandbox_name=profiles[0].name,
                kind="fs_read",
                summary="/project/web/build/manifest.json",
                status="success",
                started_at=now - timedelta(minutes=44),
                finished_at=now - timedelta(minutes=44),
                duration_ms=1_902,
            ),
        ]
        db.add_all(tasks)

        for index, (name, payload, content_type) in enumerate(SAMPLES):
            token = sample_token(index)
            stored = f"{token}{Path(name).suffix}"
            path = storage_path(stored)
            path.write_bytes(payload)
            db.add(
                AgentFile(
                    token=token,
                    original_name=name,
                    stored_name=stored,
                    content_type=content_type,
                    size_bytes=len(payload),
                    sha256="0" * 64,
                    created_at=now - timedelta(hours=index * 3),
                    expires_at=new_expiry(),
                    download_count=index * 2,
                )
            )

        await db.commit()


def rewrite_links(html: str) -> str:
    replacements = {
        'href="/static/': 'href="static/',
        'src="/static/': 'src="static/',
        'href="/agent-guide#': 'href="agent-guide.html#',
        'href="/agent-guide"': 'href="agent-guide.html"',
        'href="/agent.md"': 'href="agent.md"',
        'href="/docs"': 'href="docs.html"',
        'href="/healthz"': 'href="healthz.html"',
        'href="/#sandboxes"': 'href="index.html#sandboxes"',
        'href="/"': 'href="index.html"',
    }
    for old, new in replacements.items():
        html = html.replace(old, new)
    return html


def rewrite_downloads(html: str) -> str:
    for index, (name, _payload, _content_type) in enumerate(SAMPLES):
        token = sample_token(index)
        url = f"{PROJECT_URL}/api/v1/agent/download/{token}"
        html = html.replace(url, f"files/{quote(name)}")
    return html


def strip_htmx(html: str) -> str:
    return re.sub(r'\s+hx-[a-z-]+="[^"]*"', "", html)


def inject_demo(html: str, *, page: str) -> str:
    banner = """
<div class="border-b border-white/10 bg-black" data-demo-banner>
  <div class="mx-auto flex max-w-7xl flex-col gap-1 px-4 py-2.5 text-[11px] text-neutral-400 sm:flex-row sm:items-center sm:justify-between sm:px-6 lg:px-8">
    <p><span class="mr-1.5 inline-block rounded border border-white/30 px-1.5 py-0.5 font-mono text-[9px] uppercase tracking-wider text-white">demo</span> Static UI preview on Firebase Hosting. Actions are simulated in your browser.</p>
    <p class="font-mono text-[10px] text-neutral-500">Run the real API locally with <code class="text-neutral-300">make dev</code></p>
  </div>
</div>
"""
    html = re.sub(r"(<body[^>]*>)", r"\1" + banner, html, count=1)
    html = html.replace(
        "</body>",
        '<script>window.SC_DEMO = true; window.SC_PAGE = %s;</script>'
        '<script src="static/js/demo.js" defer></script></body>' % json.dumps(page),
    )
    return html


def inject_status(html: str, status_html: str) -> str:
    pattern = re.compile(
        r'<div class="flex items-center justify-between gap-2 rounded-xl border border-white/\[0\.06\] bg-white/\[0\.02\] px-3 py-2\.5">\s*'
        r'<span class="text-\[11px\] text-slate-500">Checking bridge…</span>\s*</div>',
        re.S,
    )
    if pattern.search(html):
        return pattern.sub(status_html, html, count=1)
    # Fallback: insert after the hx-swap container opening.
    return re.sub(
        r'(hx-swap="innerHTML"\s*>)',
        r"\1" + status_html,
        html,
        count=1,
    )


def build_docs() -> str:
    return """<!doctype html>
<html lang="en" class="scroll-smooth">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="dark">
  <meta name="theme-color" content="#050505">
  <title>API reference · Sandbox Commander</title>
  <link rel="icon" type="image/svg+xml" href="static/favicon.svg">
  <link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5.18.2/swagger-ui.css">
  <link rel="stylesheet" href="static/css/app.css">
  <style>
    body { background:#050505; color:#e5e5e5; }
    .swagger-ui { color:#e5e5e5; }
    .swagger-ui .topbar { display:none; }
    .swagger-ui .info .title, .swagger-ui .opblock-tag { color:#fff; }
    .swagger-ui .opblock { border-color:#262626; background:#0c0c0c; }
    .swagger-ui .opblock-summary { border-color:#262626; }
    .swagger-ui .opblock .opblock-summary-method { background:#fff; color:#000; }
  </style>
</head>
<body class="font-sans antialiased">
  <header class="border-b border-white/10">
    <div class="mx-auto flex max-w-7xl items-center justify-between px-4 py-4 sm:px-6 lg:px-8">
      <a href="index.html" class="flex items-center gap-3">
        <span class="grid h-9 w-9 place-items-center rounded-lg border border-white/25 bg-white/[0.06] text-white">
          <svg class="h-[18px] w-[18px]" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m5 7 5 5-5 5"/><path d="M12 17h7"/></svg>
        </span>
        <span class="text-sm font-semibold text-white">Sandbox Commander</span>
      </a>
      <nav class="flex items-center gap-3 text-xs text-neutral-400">
        <a class="hover:text-white" href="index.html">Dashboard</a>
        <a class="hover:text-white" href="agent-guide.html">Agent guide</a>
        <a class="hover:text-white" href="agent.md">agent.md</a>
      </nav>
    </div>
  </header>
  <main class="mx-auto max-w-7xl px-4 py-6 sm:px-6 lg:px-8">
    <p class="mb-4 rounded-lg border border-white/15 bg-white/[0.03] px-4 py-3 text-xs text-neutral-400">Static OpenAPI snapshot. Start the local API to try requests.</p>
    <div id="swagger-ui"></div>
  </main>
  <script src="https://unpkg.com/swagger-ui-dist@5.18.2/swagger-ui-bundle.js"></script>
  <script>
    window.ui = SwaggerUIBundle({ url: "openapi.json", dom_id: "#swagger-ui", deepLinking: true, defaultModelsExpandDepth: -1 });
  </script>
</body>
</html>
"""


def build_health(payload: dict) -> str:
    body = json.dumps(payload, indent=2)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark"><meta name="theme-color" content="#050505">
<title>Health · Sandbox Commander</title><link rel="icon" type="image/svg+xml" href="static/favicon.svg">
<link rel="stylesheet" href="static/css/app.css"></head>
<body class="font-sans antialiased text-neutral-200">
<main class="mx-auto max-w-3xl px-4 py-10 sm:px-6">
  <a href="index.html" class="text-xs text-neutral-400 hover:text-white">← Back to dashboard</a>
  <h1 class="mt-4 text-2xl font-semibold text-white">Health snapshot</h1>
  <p class="mt-2 text-sm text-neutral-400">Captured when this static demo was built. The live endpoint is <code class="font-mono text-neutral-200">GET /healthz</code> on the API.</p>
  <pre class="mt-6 overflow-x-auto rounded-lg border border-white/15 bg-black p-4 font-mono text-xs leading-6 text-neutral-300">{body}</pre>
</main></body></html>
"""


def main() -> None:
    bridge = start_bridge()
    try:
        with TestClient(app) as client:
            client.portal.call(seed)
            dashboard = client.get("/").text
            guide = client.get("/agent-guide").text
            agent_md = client.get("/agent.md").text
            status_partial = client.get("/dashboard/partials/system-status").text
            openapi = client.get("/openapi.json").json()
            health = client.get("/healthz").json()
    finally:
        bridge.terminate()
        bridge.wait(timeout=5)

    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir(parents=True)

    dashboard = inject_status(dashboard, status_partial)
    dashboard = strip_htmx(rewrite_downloads(rewrite_links(dashboard)))
    dashboard = inject_demo(dashboard, page="dashboard")

    guide = strip_htmx(rewrite_downloads(rewrite_links(guide)))
    guide = inject_demo(guide, page="guide")

    (DIST / "index.html").write_text(dashboard, encoding="utf-8")
    (DIST / "agent-guide.html").write_text(guide, encoding="utf-8")
    (DIST / "agent.md").write_text(agent_md, encoding="utf-8")
    (DIST / "docs.html").write_text(build_docs(), encoding="utf-8")
    (DIST / "healthz.html").write_text(build_health(health), encoding="utf-8")
    (DIST / "openapi.json").write_text(json.dumps(openapi, indent=2), encoding="utf-8")

    shutil.copytree(ROOT / "app" / "static", DIST / "static")
    demo_js = ROOT / "deploy" / "hosting" / "demo.js"
    shutil.copy2(demo_js, DIST / "static" / "js" / "demo.js")

    files_dir = DIST / "files"
    files_dir.mkdir()
    for index, (name, _payload, _content_type) in enumerate(SAMPLES):
        source = storage_path(f"{sample_token(index)}{Path(name).suffix}")
        shutil.copy2(source, files_dir / name)

    (DIST / ".nojekyll").write_text("", encoding="utf-8")
    shutil.rmtree(TMP, ignore_errors=True)
    print(f"Static demo exported to {DIST}")


if __name__ == "__main__":
    main()
