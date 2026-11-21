#!/usr/bin/env python3
"""Export a static, interactive preview of AgentMesh for Firebase Hosting.

Firebase Hosting's free (Spark) tier can only serve static assets. This script
renders the real Jinja templates with seeded demo data and adds a small client
side shim so the preview remains interactive without the FastAPI backend.

Firebase is the public frontend URL. This snapshot contains no backend hostname;
API calls and generated keys require a connected application backend.
"""

from __future__ import annotations

import html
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
PROJECT_URL = "https://agentmesh-aoq.pages.dev"

# Demo credentials are visible in the published static files on purpose. They
# are not valid against a production API; they only make the tokenized MCP preview
# look and behave like the real dashboard.
DEMO_KEY = "sc_static_preview_" + "A" * 43
EXPIRED_KEY = "sc_static_expired_" + "B" * 43

SAMPLES = [
    ("release-2026.11.10.zip", b"PK\x03\x04 demo artifact\n" * 64, "application/zip", "7d"),
    ("eval-results.csv", b"suite,score\nunit,0.98\nintegration,0.94\n", "text/csv", "30d"),
    ("build-manifest.json", b'{"entry":"app.js","hash":"9f3a"}\n', "application/json", "1d"),
    ("design-review.pdf", b"%PDF-1.4\n% static demo file\n", "application/pdf", "never"),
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
from app.models import AgentFile, ApiKey, SandboxProfile, TaskRun, utcnow  # noqa: E402
from app.security import encrypt_secret, hash_api_key  # noqa: E402
from app.services.files import (  # noqa: E402
    NEVER_EXPIRY,
    new_expiry,
    storage_path,
)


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


def expiry_for(choice: str):
    if choice == "never":
        return NEVER_EXPIRY
    days = {"1d": 1, "7d": 7, "30d": 30}[choice]
    return new_expiry(days)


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

        for index, (name, payload, content_type, retention) in enumerate(SAMPLES):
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
                    expires_at=expiry_for(retention),
                    download_count=index * 2,
                )
            )

        db.add_all(
            [
                ApiKey(
                    name="firebase-preview",
                    prefix=DEMO_KEY[:12],
                    key_hash=hash_api_key(DEMO_KEY),
                    key_encrypted=encrypt_secret(DEMO_KEY),
                    created_at=now - timedelta(days=3),
                    last_used_at=now - timedelta(minutes=4),
                ),
                ApiKey(
                    name="old-ci-key",
                    prefix=EXPIRED_KEY[:12],
                    key_hash=hash_api_key(EXPIRED_KEY),
                    key_encrypted=encrypt_secret(EXPIRED_KEY),
                    created_at=now - timedelta(days=40),
                    expires_at=now - timedelta(days=2),
                ),
            ]
        )

        await db.commit()


def rewrite_links(document: str) -> str:
    replacements = [
        ('href="/static/', 'href="static/'),
        ('src="/static/', 'src="static/'),
        ('href="/agent-guide#', 'href="agent-guide.html#'),
        ('href="/agent-guide"', 'href="agent-guide.html"'),
        ('href="/connections"', 'href="connections.html"'),
        ('href="/auth/google/start"', 'href="connections.html"'),
        ('href="/account/password"', 'href="account.html"'),
        ('href="/account"', 'href="account.html"'),
        ('href="/signup"', 'href="account.html"'),
        ('href="/login"', 'href="account.html"'),
        ('href="/integrations"', 'href="integrations.html"'),
        ('href="/projects"', 'href="projects.html"'),
        ('href="/sandboxes#add-sandbox"', 'href="sandboxes.html#add-sandbox"'),
        ('href="/sandboxes"', 'href="sandboxes.html"'),
        ('href="/orchestration"', 'href="orchestration.html"'),
        ('href="/github"', 'href="github.html"'),
        ('href="/universal-api"', 'href="universal-api.html"'),
        ('href="/packages"', 'href="packages.html"'),
        ('href="/colab"', 'href="colab.html"'),
        ('href="/developer"', 'href="developer.html"'),
        ('href="/security"', 'href="security.html"'),
        ('href="/keys"', 'href="keys.html"'),
        ('href="/mcp"', 'href="mcp.html"'),
        ('href="/files"', 'href="files.html"'),
        ('href="/docs"', 'href="docs.html"'),
        ('href="/healthz"', 'href="healthz.html"'),
        ('href="/agent.md"', 'href="agent.md"'),
        ('href="/#sandboxes"', 'href="index.html#sandboxes"'),
        ('href="/"', 'href="index.html"'),
    ]
    for old, new in replacements:
        document = document.replace(old, new)
    # Project switcher options point at per-project backend routes; the static
    # preview keeps them inside the exported workspace instead.
    document = re.sub(r'href="/projects/[^"]+/select"', 'href="projects.html"', document)
    document = re.sub(r'data-project-option="[^"]*"', 'data-project-option="projects.html"', document)
    return document


def rewrite_downloads(document: str) -> str:
    for index, (name, _payload, _content_type, _retention) in enumerate(SAMPLES):
        url = f"{PROJECT_URL}/api/v1/agent/download/{sample_token(index)}"
        document = document.replace(url, f"{PROJECT_URL}/files/{quote(name)}")
    return document


def strip_polling(document: str) -> str:
    return re.sub(r'\s+data-poll-(?:url|interval)="[^"]*"', "", document)


def demo_notice() -> str:
    return """
<section class="card" data-demo-banner>
  <div class="card-body">
    <div class="status-row">
      <span class="status-dot status-sleeping" aria-hidden="true"></span>
      <div>
        <strong>Demo workspace</strong>
        <small>Sample data and simulated actions. Explore the dashboard, keys, MCP, and file flows from this Firebase frontend.</small>
      </div>
    </div>
  </div>
</section>
"""


def inject_demo(document: str, *, page: str) -> str:
    dashboard_marker = '<main id="main" class="page">'
    auth_marker = '<main id="auth-main" class="auth-main">'
    if dashboard_marker in document:
        document = document.replace(dashboard_marker, dashboard_marker + demo_notice(), 1)
    elif auth_marker in document:
        document = document.replace(auth_marker, auth_marker + demo_notice(), 1)
    return document.replace(
        "</body>",
        "<script>window.SC_DEMO = true; window.SC_PAGE = %s;</script>"
        '<script src="static/js/demo.js" defer></script></body>' % json.dumps(page),
        1,
    )


def shell(title: str, body: str, page: str) -> str:
    def active(key: str) -> str:
        return ' class="active" aria-current="page"' if page == key else ""

    secondary = page not in {"dashboard", "projects", "integrations", "files"}
    more_links = """
      <div class="more-group"><p class="more-label">Workspace</p>
        <a href="connections.html">Connected accounts</a>
        <a href="sandboxes.html">Sandboxes / developer tools</a>
        <a href="orchestration.html">Parallel orchestration</a>
        <a href="colab.html">Colab</a>
        <a href="integrations.html">Integrations</a>
      </div>
      <div class="more-group"><p class="more-label">Agent &amp; API</p>
        <a href="github.html">GitHub controls</a>
        <a href="universal-api.html">Universal API</a>
        <a href="packages.html">Packages</a>
        <a href="mcp.html">MCP connections</a>
        <a href="keys.html">API keys</a>
        <a href="agent-guide.html">Agent guide</a>
      </div>
      <div class="more-group"><p class="more-label">Settings</p>
        <a href="security.html">Security</a>
        <a href="account.html">Account</a>
      </div>
    """
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <meta name="color-scheme" content="light dark">
  <meta name="theme-color" content="#f4f6fa" media="(prefers-color-scheme: light)">
  <meta name="theme-color" content="#0d1117" media="(prefers-color-scheme: dark)">
  <meta name="description" content="AgentMesh demo dashboard — interactive static preview.">
  <meta name="csrf-token" content="static-demo">
  <title>{html.escape(title)}</title>
  <link rel="icon" type="image/svg+xml" href="static/favicon.svg">
  <link rel="stylesheet" href="static/css/app.css">
  <script src="static/js/app.js" defer></script>
</head>
<body>
  <input type="hidden" name="csrf_token" value="static-demo" aria-hidden="true">
  <a class="skip-link" href="#main">Skip to content</a>
  <header class="topbar">
    <a class="brand" href="index.html" aria-label="AgentMesh home">
      <span class="brand-mark" aria-hidden="true">
        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="6" cy="12" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="18" cy="18" r="2.5"/><path d="M8.3 11 15.7 7"/><path d="M8.3 13l7.4 4"/><path d="M18 8.5v7"/></svg>
      </span>
      <span class="brand-copy"><strong>AgentMesh</strong></span>
    </a>
    <div class="project-selector" data-project-selector>
      <button type="button" class="project-chip" data-project-toggle aria-haspopup="listbox" aria-expanded="false" aria-controls="project-menu"><span class="project-name">Demo project</span></button>
      <div class="project-menu" id="project-menu" data-project-menu role="listbox" aria-label="Switch project" hidden>
        <p>Active project</p><a href="projects.html" class="project-option" data-project-option="projects.html" role="option" aria-selected="true">Demo project</a>
        <a href="projects.html" class="project-manage">Manage projects</a>
      </div>
    </div>
    <button type="button" class="icon-btn theme-toggle" data-theme-toggle aria-label="Switch theme" aria-pressed="false" title="Switch theme">
      <svg class="icon" data-icon="moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5Z"/></svg>
      <svg class="icon" data-icon="sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" hidden><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4-1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>
    </button>
    <a href="account.html" class="icon-btn account-link" aria-label="Account settings"><svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="8" r="3.5"/><path d="M4.5 20a7.5 7.5 0 0 1 15 0"/></svg></a>
    <nav class="desktop-nav" aria-label="Main">
      <a href="index.html"{active('dashboard')}>Overview</a>
      <a href="projects.html"{active('projects')}>Projects</a>
      <a href="integrations.html"{active('integrations')}>Integrations</a>
      <a href="files.html"{active('files')}>Files</a>
      <details class="more-menu" data-menu>
        <summary class="more-trigger">More <svg class="icon icon-sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg></summary>
        <div class="more-panel">{more_links}</div>
      </details>
    </nav>
  </header>

  <main id="main" class="page">
    {demo_notice()}
    {body}
  </main>

  <footer class="footer"><a href="docs.html">API docs</a><a href="agent.md">agent.md</a></footer>

  <nav class="bottom-nav" aria-label="Main">
    <a href="index.html"{active('dashboard')}><svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m3 10 9-7 9 7v10a1 1 0 0 1-1 1h-5v-7H9v7H4a1 1 0 0 1-1-1Z"/></svg><span>Overview</span></a>
    <a href="projects.html"{active('projects')}><svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 7h6l2 2h10v9a2 2 0 0 1-2 2H3Z"/><path d="M3 7V5a2 2 0 0 1 2-2h4l2 2"/></svg><span>Projects</span></a>
    <a href="integrations.html"{active('integrations')}><svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="7" height="7" rx="2"/><rect x="14" y="14" width="7" height="7" rx="2"/><path d="M10 6.5h4a3.5 3.5 0 0 1 3.5 3.5v4M6.5 10v4a3.5 3.5 0 0 0 3.5 3.5h4"/></svg><span>Integrations</span></a>
    <a href="files.html"{active('files')}><svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8Z"/><path d="M14 2v6h6M8 13h8M8 17h5"/></svg><span>Files</span></a>
    <details class="more-sheet" data-menu>
      <summary class="more-trigger {'active' if secondary else ''}" aria-label="More pages"><svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="5" cy="12" r="1.6"/><circle cx="12" cy="12" r="1.6"/><circle cx="19" cy="12" r="1.6"/></svg><span>More</span></summary>
      <div class="more-panel" role="dialog" aria-label="More pages"><div class="sheet-handle" aria-hidden="true"></div><button type="button" class="icon-btn sheet-close" data-menu-close aria-label="Close more pages">✕</button>{more_links}</div>
    </details>
  </nav>

  <div id="toast-root" class="toast-root" aria-live="polite" aria-atomic="true"></div>
  <script>window.SC_DEMO = true; window.SC_PAGE = {json.dumps(page)};</script>
  <script src="static/js/demo.js" defer></script>
</body>
</html>
"""

def build_docs(openapi: dict) -> str:
    rows: list[str] = []
    count = 0
    for path, methods in sorted(openapi.get("paths", {}).items()):
        for method, spec in sorted(methods.items()):
            if method.lower() not in {"get", "post", "put", "patch", "delete"}:
                continue
            count += 1
            summary = html.escape(
                str(spec.get("summary") or spec.get("operationId") or "Operation")
            )
            rows.append(
                '<article class="list-item">'
                '<div class="list-main">'
                f'<span class="badge">{method.upper()}</span>'
                "<div>"
                f'<strong class="mono">{html.escape(path)}</strong>'
                f'<div class="list-meta"><span>{summary}</span></div>'
                "</div>"
                "</div>"
                "</article>"
            )
    body = f"""
<div class="page-head">
  <p class="eyebrow">Reference</p>
  <h1>API reference</h1>
  <p class="sub">Static OpenAPI snapshot of the control-plane contract.</p>
</div>
<section class="card">
  <div class="card-head">
    <div><h2>Endpoints</h2><p>{count} operations</p></div>
    <span class="badge">{count}</span>
  </div>
  <div class="list">{''.join(rows)}</div>
</section>
<section class="card">
  <div class="card-head">
    <div><h2>Machine-readable docs</h2><p>OpenAPI and agent manifest</p></div>
  </div>
  <div class="card-body">
    <div class="list-actions">
      <a class="btn btn-sm" href="openapi.json">openapi.json</a>
      <a class="btn btn-sm btn-ghost" href="agent.md">agent.md</a>
    </div>
  </div>
</section>
"""
    return shell("API reference · AgentMesh", body, "docs")


def build_health(payload: dict) -> str:
    body_text = html.escape(json.dumps(payload, indent=2))
    body = f"""
<div class="page-head">
  <p class="eyebrow">Runtime</p>
  <h1>Health snapshot</h1>
  <p class="sub">Captured when this demo was built. The production endpoint is <code class="mono">GET /healthz</code>.</p>
</div>
<section class="card">
  <div class="card-head">
    <div><h2>Bridge and database</h2><p>Build-time status</p></div>
    <span class="badge badge-active">{html.escape(str(payload.get('status', 'unknown')))}</span>
  </div>
  <div class="card-body">
    <pre class="code-block">{body_text}</pre>
    <div class="list-actions mt-2">
      <a class="btn btn-sm" href="index.html">Back to dashboard</a>
    </div>
  </div>
</section>
"""
    return shell("Status · AgentMesh", body, "status")


def inject_manifest_note(manifest: str) -> str:
    note = (
        "\n> **Firebase demo.** This manifest was generated with sample data. "
        "The embedded token is a demo value, not a production credential.\n"
    )
    marker = "# AgentMesh — Agent & MCP Guide\n"
    if marker in manifest:
        return manifest.replace(marker, marker + note, 1)
    return note + manifest


def main() -> None:
    bridge = start_bridge()
    try:
        with TestClient(app) as client:
            client.portal.call(seed)
            pages = {
                "index.html": ("/", "dashboard"),
                "projects.html": ("/projects", "projects"),
                "connections.html": ("/connections", "connections"),
                "account.html": ("/signup", "account"),
                "integrations.html": ("/integrations", "integrations"),
                "sandboxes.html": ("/sandboxes", "sandboxes"),
                "orchestration.html": ("/orchestration", "orchestration"),
                "github.html": ("/github", "github"),
                "universal-api.html": ("/universal-api", "universal-api"),
                "packages.html": ("/packages", "packages"),
                "colab.html": ("/colab", "colab"),
                "developer.html": ("/developer", "developer"),
                "security.html": ("/security", "security"),
                "keys.html": ("/keys", "keys"),
                "mcp.html": ("/mcp", "mcp"),
                "files.html": ("/files", "files"),
                "agent-guide.html": ("/agent-guide", "guide"),
            }
            rendered = {
                filename: (client.get(path).text, page)
                for filename, (path, page) in pages.items()
            }
            agent_md = client.get(
                f"/agent.md?token={quote(DEMO_KEY, safe='')}"
            ).text
            openapi = client.get("/openapi.json").json()
            health = client.get("/healthz").json()
    finally:
        bridge.terminate()
        bridge.wait(timeout=5)

    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir(parents=True)

    for filename, (document, page) in rendered.items():
        document = strip_polling(rewrite_downloads(rewrite_links(document)))
        if page == "guide":
            document = document.replace(
                "This prompt embeds a live access token. Treat the copied text as a secret.",
                "This preview embeds a demo token. It is not a real credential.",
            )
        (DIST / filename).write_text(
            inject_demo(document, page=page), encoding="utf-8"
        )

    (DIST / "agent.md").write_text(
        inject_manifest_note(agent_md), encoding="utf-8"
    )
    (DIST / "docs.html").write_text(build_docs(openapi), encoding="utf-8")
    (DIST / "status.html").write_text(build_health(health), encoding="utf-8")
    (DIST / "openapi.json").write_text(
        json.dumps(openapi, indent=2), encoding="utf-8"
    )

    shutil.copytree(ROOT / "app" / "static", DIST / "static")
    demo_js = ROOT / "deploy" / "hosting" / "demo.js"
    shutil.copy2(demo_js, DIST / "static" / "js" / "demo.js")

    files_dir = DIST / "files"
    files_dir.mkdir()
    for index, (name, _payload, _content_type, _retention) in enumerate(SAMPLES):
        source = storage_path(f"{sample_token(index)}{Path(name).suffix}")
        shutil.copy2(source, files_dir / name)

    (DIST / ".nojekyll").write_text("", encoding="utf-8")
    shutil.rmtree(TMP, ignore_errors=True)
    print(f"Static demo exported to {DIST}")


if __name__ == "__main__":
    main()
