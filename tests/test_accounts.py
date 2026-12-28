"""Tests for website owner accounts, provider connections and tool access."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.exceptions import AppError
from app.models import OAuthClientConfig, ProviderConnection, User
from app.project_context import DEFAULT_PROJECT_ID
from app.security import decrypt_secret, encrypt_secret
from app.services.accounts import exchange_google_code, save_oauth_config
from app.services.integrations import set_integration_enabled
from app.services.mcp_gateway import load_config as integration_load_config


def _csrf(client: TestClient, path: str) -> str:
    page = client.get(path)
    assert page.status_code == 200, page.text
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert match, f"CSRF token not rendered on {path}"
    return match.group(1)


def _rpc(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}},
        "id": 1,
    }


class _FakeResponse:
    status_code = 200

    def json(self) -> dict[str, Any]:
        return {"login": "octocat"}


class _FakeAsyncClient:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> "_FakeAsyncClient":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def get(self, *args: Any, **kwargs: Any) -> _FakeResponse:
        return _FakeResponse()


def test_owner_table_is_namespaced() -> None:
    assert User.__tablename__ == "agentmesh_users"


def test_owner_signup_login_logout_and_password_change(client: TestClient) -> None:
    client.cookies.clear()

    token = _csrf(client, "/signup")
    created = client.post(
        "/signup",
        data={
            "csrf_token": token,
            "email": "Owner@Example.com",
            "password": "correct-horse-battery",
            "confirm_password": "correct-horse-battery",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    assert created.headers["location"] == "/connections"

    closed = client.get("/signup", follow_redirects=False)
    assert closed.status_code == 303
    assert closed.headers["location"] == "/login"

    account = client.get("/account")
    assert account.status_code == 200
    assert "owner@example.com" in account.text

    token = _csrf(client, "/account")
    changed = client.post(
        "/account/password",
        data={
            "csrf_token": token,
            "new_password": "another-strong-password",
            "confirm_password": "another-strong-password",
        },
        follow_redirects=False,
    )
    assert changed.status_code == 303

    token = _csrf(client, "/account")
    logged_out = client.post(
        "/logout", data={"csrf_token": token}, follow_redirects=False
    )
    assert logged_out.status_code == 303
    assert logged_out.headers["location"] == "/login"
    assert client.get("/account").status_code == 401

    token = _csrf(client, "/login")
    logged_in = client.post(
        "/login",
        data={
            "csrf_token": token,
            "email": "owner@example.com",
            "password": "another-strong-password",
        },
        follow_redirects=False,
    )
    assert logged_in.status_code == 303
    assert logged_in.headers["location"] == "/account"


def test_browser_requests_redirect_to_login_page_instead_of_basic_popup(
    client: TestClient,
) -> None:
    """Unified login: unauthenticated browser hits go to the proper login
    page with return-to — never a WWW-Authenticate Basic popup challenge.
    After login they land back on the originally requested page."""
    client.cookies.clear()
    token = _csrf(client, "/signup")
    created = client.post(
        "/signup",
        data={
            "csrf_token": token,
            "email": "owner@example.com",
            "password": "correct-horse-battery",
            "confirm_password": "correct-horse-battery",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    client.post("/logout", data={"csrf_token": _csrf(client, "/account")}, follow_redirects=False)

    # Browser request: redirect to /login?next=... and NO Basic challenge.
    browser = client.get(
        "/ai/gateway", headers={"Accept": "text/html"}, follow_redirects=False
    )
    assert browser.status_code == 303
    assert browser.headers["location"].startswith("/login?next=")
    assert "next=%2Fai%2Fgateway" in browser.headers["location"]
    assert "WWW-Authenticate" not in browser.headers

    # Non-browser request: plain 401 without a Basic challenge header.
    api = client.get("/ai/gateway", headers={"Accept": "application/json"}, follow_redirects=False)
    assert api.status_code == 401
    assert "WWW-Authenticate" not in api.headers

    # Login page carries next through; POST returns there after sign-in.
    login_page = client.get("/login?next=%2Fai%2Fgateway")
    assert login_page.status_code == 200
    assert 'name="next" value="/ai/gateway"' in login_page.text
    signed_in = client.post(
        "/login",
        data={
            "csrf_token": _csrf(client, "/login"),
            "email": "owner@example.com",
            "password": "correct-horse-battery",
            "next": "/ai/gateway",
        },
        follow_redirects=False,
    )
    assert signed_in.status_code == 303
    assert signed_in.headers["location"] == "/ai/gateway"


def test_google_oauth_config_callback_stores_encrypted_tokens(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.cookies.clear()

    token = _csrf(client, "/connections")
    saved = client.post(
        "/dashboard/oauth/config",
        data={
            "csrf_token": token,
            "client_id": "client-123.apps.googleusercontent.com",
            "client_secret": "secret-abc",
            "redirect_uri": "https://agentmesh-aoq.pages.dev/auth/google/callback",
            "scopes": "openid https://www.googleapis.com/auth/colaboratory",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303

    async def _fake_exchange(db: Any, code: str, redirect_uri: str) -> dict[str, Any]:
        return {
            "access_token": "google-access-token",
            "refresh_token": "google-refresh-token",
            "expires_in": 3600,
            "scope": "openid https://www.googleapis.com/auth/colaboratory",
        }

    async def _fake_profile(access_token: str) -> str:
        return "owner@gmail.com"

    monkeypatch.setattr("app.routers.connections.exchange_google_code", _fake_exchange)
    monkeypatch.setattr("app.services.accounts.fetch_google_profile", _fake_profile)

    start = client.get("/auth/google/start", follow_redirects=False)
    assert start.status_code == 303
    assert start.headers["location"].startswith("https://accounts.google.com/")
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]

    callback = client.get(
        "/auth/google/callback",
        params={"code": "auth-code", "state": state},
        follow_redirects=False,
    )
    assert callback.status_code == 303
    assert callback.headers["location"] == "/connections"

    async def _read() -> dict[str, Any]:
        async with AsyncSessionLocal() as db:
            oauth = await db.scalar(
                select(OAuthClientConfig).where(
                    OAuthClientConfig.project_id == DEFAULT_PROJECT_ID
                )
            )
            assert oauth is not None
            assert oauth.client_id == "client-123.apps.googleusercontent.com"
            assert oauth.client_secret_encrypted
            assert "secret-abc" not in oauth.client_secret_encrypted
            assert decrypt_secret(oauth.client_secret_encrypted) == "secret-abc"

            connection = (
                await db.execute(select(ProviderConnection).where(ProviderConnection.provider == "colab"))
            ).scalar_one()
            assert connection.account == "owner@gmail.com"
            assert "google-access-token" not in connection.credential_encrypted
            stored = json.loads(decrypt_secret(connection.credential_encrypted))
            assert stored["access_token"] == "google-access-token"
            assert stored["refresh_token"] == "google-refresh-token"
            return {"active": bool(connection.is_active)}

    assert client.portal.call(_read)["active"] is True
    assert "owner@gmail.com" in client.get("/connections").text


def test_github_connection_form_encrypts_token_and_selects_active(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.cookies.clear()
    monkeypatch.setattr("app.services.accounts.httpx.AsyncClient", _FakeAsyncClient)

    token = _csrf(client, "/connections")
    response = client.post(
        "/dashboard/connections/github",
        data={
            "csrf_token": token,
            "label": "My PAT",
            "token": "ghp_super_secret",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    async def _read() -> str:
        async with AsyncSessionLocal() as db:
            connection = (
                await db.execute(select(ProviderConnection).where(ProviderConnection.provider == "github"))
            ).scalar_one()
            assert connection.account == "octocat"
            assert "ghp_super_secret" not in connection.credential_encrypted
            stored = json.loads(decrypt_secret(connection.credential_encrypted))
            return str(stored["access_token"])

    assert client.portal.call(_read) == "ghp_super_secret"
    assert "octocat" in client.get("/connections").text


async def _github_connection(token: str, label: str) -> str:
    from app.security import encrypt_secret

    async with AsyncSessionLocal() as db:
        connection = ProviderConnection(
            provider="github",
            label=label,
            account=label,
            credential_encrypted=encrypt_secret(json.dumps({"access_token": token})),
            is_active=False,
            is_enabled=True,
            status="connected",
        )
        db.add(connection)
        await db.commit()
        await db.refresh(connection)
        return str(connection.id)


def test_active_github_connection_overrides_legacy_config_and_tool_toggle_blocks(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.accounts import set_connection_active, set_tool_permission

    async def _enable_github() -> None:
        async with AsyncSessionLocal() as db:
            await set_integration_enabled(db, "github_mcp", True)

    async def _activate(connection_id: str) -> None:
        async with AsyncSessionLocal() as db:
            await set_connection_active(db, connection_id)

    client.portal.call(_enable_github)
    first_id = client.portal.call(_github_connection, "first-token", "first")
    second_id = client.portal.call(_github_connection, "second-token", "second")
    client.portal.call(_activate, first_id)
    client.portal.call(_activate, second_id)

    seen: list[str] = []

    async def _fake_call(integration: Any, tool_name: str, arguments: dict[str, Any]) -> Any:
        config = integration_load_config(integration)
        seen.append(str(config.get("access_token")))
        return {"tool": tool_name, "token": config.get("access_token")}

    monkeypatch.setattr("app.routers.mcp_public.call_github_mcp", _fake_call)

    response = client.post("/GitHub/MCP", json=_rpc("github_repo_read"))
    assert response.status_code == 200, response.text
    assert response.json()["result"]["structuredContent"]["token"] == "second-token"
    assert seen == ["second-token"]

    async def _deny() -> None:
        async with AsyncSessionLocal() as db:
            await set_tool_permission(db, "github_mcp", "github_repo_read", False)

    client.portal.call(_deny)

    listed = client.post(
        "/GitHub/MCP", json={"jsonrpc": "2.0", "method": "tools/list", "id": 2}
    ).json()["result"]["tools"]
    assert "github_repo_read" not in {item["name"] for item in listed}

    denied = client.post("/GitHub/MCP", json=_rpc("github_repo_read")).json()
    assert denied["error"]["code"] == -32003
    assert denied["error"]["data"]["tool"] == "github_repo_read"


def test_alias_uses_canonical_tool_permission(client: TestClient) -> None:
    from app.services.accounts import set_tool_permission

    async def _deny() -> None:
        async with AsyncSessionLocal() as db:
            await set_tool_permission(db, "codesandbox_compute", "sandbox_list", False)

    client.portal.call(_deny)

    denied = client.post("/Sandbox/MCP", json=_rpc("list_sandboxes")).json()
    assert denied["error"]["code"] == -32003
    assert denied["error"]["data"]["tool"] == "sandbox_list"


def test_github_catalog_exposes_full_controls() -> None:
    from app.services.github_catalog import github_catalog_tools

    names = {str(item["name"]) for item in github_catalog_tools()}
    assert len(names) >= 110
    for name in (
        "github_repo_read",
        "get_file_contents",
        "list_releases",
        "get_latest_release",
        "get_release_by_tag",
        "actions_get",
        "github_release_asset_download",
        "github_actions_artifact_download",
        "github_package_list",
        "github_package_restore",
    ):
        assert name in names


def test_active_connection_preserves_github_toolset_headers(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.accounts import set_connection_active
    from app.services.integrations import update_integration_config

    async def _prepare() -> str:
        async with AsyncSessionLocal() as db:
            await set_integration_enabled(db, "github_mcp", True)
            await update_integration_config(
                db,
                "github_mcp",
                {
                    "headers": {
                        "X-MCP-Toolsets": "repos,issues",
                        "X-MCP-Readonly": "true",
                    }
                },
            )
        async with AsyncSessionLocal() as db:
            connection = ProviderConnection(
                provider="github",
                label="website-token",
                account="octocat",
                credential_encrypted=encrypt_secret(
                    json.dumps({"access_token": "website-token"})
                ),
                is_active=True,
                is_enabled=True,
                status="connected",
            )
            db.add(connection)
            await db.commit()
            await db.refresh(connection)
            await set_connection_active(db, str(connection.id))
            return str(connection.id)

    client.portal.call(_prepare)
    captured: list[dict[str, Any]] = []

    async def _fake_call(integration: Any, tool_name: str, arguments: dict[str, Any]) -> Any:
        config = integration_load_config(integration)
        captured.append(config)
        return {"tool": tool_name}

    monkeypatch.setattr("app.routers.mcp_public.call_github_mcp", _fake_call)
    response = client.post("/GitHub/MCP", json=_rpc("get_file_contents", {"path": "README.md"}))
    assert response.status_code == 200, response.text
    assert captured
    assert captured[0]["access_token"] == "website-token"
    assert captured[0]["headers"] == {
        "X-MCP-Toolsets": "repos,issues",
        "X-MCP-Readonly": "true",
    }


def test_github_release_rest_tool_uses_active_token(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _prepare() -> None:
        async with AsyncSessionLocal() as db:
            await set_integration_enabled(db, "github_mcp", True)
            db.add(
                ProviderConnection(
                    provider="github",
                    label="rest-token",
                    credential_encrypted=encrypt_secret(json.dumps({"access_token": "rest-token"})),
                    is_active=True,
                    is_enabled=True,
                    status="connected",
                )
            )
            await db.commit()

    client.portal.call(_prepare)
    calls: list[tuple[str, str, dict[str, Any]]] = []

    class FakeResponse:
        status_code = 200
        content = b'{"tag_name":"v1.0.0"}'
        text = '{"tag_name":"v1.0.0"}'

        def json(self) -> dict[str, Any]:
            return {"tag_name": "v1.0.0"}

    class FakeClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "FakeClient":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
            calls.append((method, url, kwargs))
            return FakeResponse()

    monkeypatch.setattr("app.services.github_rest.httpx.AsyncClient", FakeClient)
    response = client.post(
        "/GitHub/MCP",
        json=_rpc("github_release_latest", {"owner": "octocat", "repo": "hello"}),
    )
    assert response.status_code == 200, response.text
    assert response.json()["result"]["structuredContent"]["tag_name"] == "v1.0.0"
    assert calls
    method, url, kwargs = calls[0]
    assert method == "GET"
    assert url == "https://api.github.com/repos/octocat/hello/releases/latest"
    assert kwargs["headers"]["Authorization"] == "Bearer rest-token"


def test_github_controls_form_saves_toolset_headers(client: TestClient) -> None:
    from app.services.integrations import get_integration

    csrf = _csrf(client, "/integrations")
    response = client.post(
        "/dashboard/integrations/github_mcp/controls",
        data={
            "csrf_token": csrf,
            "toolsets": "repos,issues",
            "tools": "get_file_contents",
            "readonly": "true",
            "rest_endpoint": "https://api.github.com",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    async def _check() -> None:
        async with AsyncSessionLocal() as db:
            record = await get_integration(db, "github_mcp")
            assert record is not None
            config = integration_load_config(record)
            assert config["headers"] == {
                "X-MCP-Toolsets": "repos,issues",
                "X-MCP-Tools": "get_file_contents",
                "X-MCP-Readonly": "true",
            }
            assert config["rest_endpoint"] == "https://api.github.com"

    client.portal.call(_check)


def test_github_controls_are_visible_on_website(client: TestClient) -> None:
    connections = client.get("/connections")
    assert connections.status_code == 200
    assert "github_release_asset_download" in connections.text
    assert "Token permissions" in connections.text

    integrations = client.get("/integrations")
    assert integrations.status_code == 200
    assert 'name="toolsets"' in integrations.text
    assert "GitHub controls" in integrations.text


def test_connections_page_shows_full_credentials_and_clear_status(client: TestClient) -> None:
    page = client.get("/connections")
    assert page.status_code == 200
    assert 'class="connections-page"' in page.text
    assert "Not configured" in page.text
    assert "Not connected" in page.text
    assert 'id="google-form"' in page.text
    assert "One Google client per project" in page.text
    assert "Editing: Default" in page.text
    assert "Edit Google configuration" not in page.text
    assert "topbar-actions" in page.text
    assert 'data-copy-source="#client_id"' in page.text
    assert '<textarea id="client_id" name="client_id"' in page.text
    assert '<textarea id="redirect_uri" name="redirect_uri"' in page.text

    token = _csrf(client, "/connections")
    saved = client.post(
        "/dashboard/oauth/config",
        data={
            "csrf_token": token,
            "client_id": "client-1234567890.apps.googleusercontent.com",
            "client_secret": "super-secret-value",
            "redirect_uri": "https://agentmesh-aoq.pages.dev/auth/google/callback",
            "scopes": "openid https://www.googleapis.com/auth/colaboratory",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303

    page = client.get("/connections").text
    assert "Credentials saved" in page
    assert '<textarea id="client_id" name="client_id" class="input mono" rows="2" spellcheck="false" autocomplete="off">client-1234567890.apps.googleusercontent.com</textarea>' in page
    assert 'data-copy-source="#client_id"' in page
    assert "https://agentmesh-aoq.pages.dev/auth/google/callback" in page
    assert "super-secret-value" not in page
    assert "Saved" in page


def test_connections_page_edits_credentials_per_project(client: TestClient) -> None:
    """Each project gets its own client ID and redirect address, and the form edits the active one."""

    token = _csrf(client, "/signup")
    signed_up = client.post(
        "/signup",
        data={
            "csrf_token": token,
            "email": "per-project@example.com",
            "password": "correct-horse-battery",
            "confirm_password": "correct-horse-battery",
        },
        follow_redirects=False,
    )
    assert signed_up.status_code == 303

    for name in ("alpha", "beta"):
        token = _csrf(client, "/projects")
        created = client.post(
            "/projects",
            data={"csrf_token": token, "name": name, "project_id": name},
            follow_redirects=False,
        )
        assert created.status_code == 303

    for name in ("alpha", "beta"):
        token = _csrf(client, "/projects")
        selected = client.post(
            f"/projects/{name}/select",
            data={"csrf_token": token},
            follow_redirects=False,
        )
        assert selected.status_code == 303

        client_id = f"{name}-client.apps.googleusercontent.com"
        token = _csrf(client, "/connections")
        saved = client.post(
            "/dashboard/oauth/config",
            data={
                "csrf_token": token,
                "client_id": client_id,
                "client_secret": f"{name}-secret",
                "redirect_uri": f"https://agentmesh-aoq.pages.dev/{name}/auth/google/callback",
                "scopes": "openid email profile",
            },
            follow_redirects=False,
        )
        assert saved.status_code == 303

        page = client.get("/connections").text
        assert f"Editing: {name}" in page
        assert f"Project ID: <code>{name}</code>" in page
        assert client_id in page
        assert f"https://agentmesh-aoq.pages.dev/{name}/auth/google/callback" in page
        other = "beta" if name == "alpha" else "alpha"
        assert f"{other}-client.apps.googleusercontent.com" not in page
        assert f"{name}-secret" not in page


def test_connections_page_reports_connected_account_identity(client: TestClient) -> None:
    async def _seed() -> None:
        async with AsyncSessionLocal() as db:
            db.add(
                ProviderConnection(
                    id="conn-google-status",
                    provider="colab",
                    label="Work account",
                    account="owner@example.com",
                    credential_encrypted=encrypt_secret('{"scope": "openid"}'),
                    is_active=True,
                    is_enabled=True,
                    status="connected",
                )
            )
            await db.commit()

    client.portal.call(_seed)
    page = client.get("/connections").text
    assert "Connected as" in page
    assert "owner@example.com" in page
    assert "Connected" in page
    assert "No Google accounts yet" not in page


def test_auth_pages_use_focused_login_layout(client: TestClient) -> None:
    client.cookies.clear()

    signup = client.get("/signup")
    assert signup.status_code == 200
    assert 'class="auth-main"' in signup.text
    assert "data-password-toggle" in signup.text
    assert 'class="desktop-nav"' not in signup.text
    assert 'class="bottom-nav"' not in signup.text
    assert "Create your account" in signup.text

    token = _csrf(client, "/signup")
    created = client.post(
        "/signup",
        data={
            "csrf_token": token,
            "email": "owner@example.com",
            "password": "correct-horse-battery",
            "confirm_password": "correct-horse-battery",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303

    token = _csrf(client, "/account")
    client.post("/logout", data={"csrf_token": token}, follow_redirects=False)

    login = client.get("/login")
    assert login.status_code == 200
    assert 'class="auth-main"' in login.text
    assert "data-password-toggle" in login.text
    assert 'class="desktop-nav"' not in login.text
    assert 'class="bottom-nav"' not in login.text
    assert "Welcome back" in login.text


def test_home_bottom_nav_matches_its_five_destinations(client: TestClient) -> None:
    """The mobile tab bar has five real destinations and no empty sixth slot."""

    token = _csrf(client, "/signup")
    created = client.post(
        "/signup",
        data={
            "csrf_token": token,
            "email": "nav@example.com",
            "password": "correct-horse-battery",
            "confirm_password": "correct-horse-battery",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303

    home = client.get("/").text
    for marker in ("Day-one setup", "Get started quickly", "API docs", "agent.md"):
        assert marker in home, f"Home page is missing {marker}"
    nav = re.search(r'<nav class="bottom-nav".*?</nav>', home, re.S)
    assert nav, "Home page has no mobile bottom navigation"
    tabs, _, sheet = nav.group(0).partition('<details class="more-sheet"')
    assert tabs.count("<a ") == 4
    assert "</details>" in sheet
    for label in ("Overview", "Connect", "Colab", "AI", "More"):
        assert f"<span>{label}</span>" in nav.group(0)

    css = (Path(__file__).resolve().parents[1] / "app/static/css/app.css").read_text()
    assert "repeat(6, minmax(0, 1fr))" not in css
    assert "--bottom-bar-space:" in css
    assert "scroll-padding-bottom: var(--bottom-bar-space)" in css
    assert ".page:has(.connections-page)" not in css
    assert ".footer a {" in css


@pytest.mark.parametrize(
    ("google_error", "expected_code", "expected_text"),
    [
        ("invalid_client", "google_invalid_client", "Re-enter the current"),
        ("redirect_uri_mismatch", "google_redirect_uri_mismatch", "Authorized redirect URIs"),
        ("invalid_grant", "google_invalid_grant", "Try connecting the account again"),
        ("temporarily_unavailable", "google_token_exchange_failed", "temporarily_unavailable"),
    ],
)
def test_google_exchange_errors_are_explained(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    google_error: str,
    expected_code: str,
    expected_text: str,
) -> None:
    class _Response:
        status_code = 400

        def json(self) -> dict[str, str]:
            return {"error": google_error}

    class _Client:
        def __init__(self, *_: Any, **__: Any) -> None:
            return None

        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

        async def post(self, *_: Any, **__: Any) -> _Response:
            return _Response()

    monkeypatch.setattr("app.services.accounts.httpx.AsyncClient", _Client)

    async def run() -> None:
        async with AsyncSessionLocal() as db:
            await save_oauth_config(
                db,
                "client.apps.googleusercontent.com",
                "client-secret",
                "https://example.test/auth/google/callback",
            )
            with pytest.raises(AppError) as caught:
                await exchange_google_code(db, "code", "https://example.test/auth/google/callback")
            assert caught.value.code == expected_code
            assert expected_text in caught.value.message

    client.portal.call(run)
