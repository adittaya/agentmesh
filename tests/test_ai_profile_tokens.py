"""Profile-level bearer token generation, deletion and gateway scoping."""

from __future__ import annotations

import inspect
import json
import re
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.ai import catalog
from app.ai.models import AIProfileToken
from app.database import AsyncSessionLocal
from app.security import hash_api_key

_RealClient = httpx.AsyncClient


def _csrf(client: TestClient, path: str) -> str:
    page = client.get(path)
    assert page.status_code == 200, page.text
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert match
    return match.group(1)


def _signin(client: TestClient) -> None:
    client.cookies.clear()
    response = client.post(
        "/signup",
        data={
            "csrf_token": _csrf(client, "/signup"),
            "email": "profile-token-owner@example.com",
            "password": "correct-horse-battery",
            "confirm_password": "correct-horse-battery",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303


async def _add_key(provider: str, secret: str) -> str:
    async with AsyncSessionLocal() as db:
        row = await catalog.add_credential(db, provider, "Key", secret, 100)
        return row.id


async def _add_model(provider: str, model_id: str) -> str:
    async with AsyncSessionLocal() as db:
        row = await catalog.add_manual_model(
            db, provider, model_id, model_id, ["text.chat"], context_window=8192
        )
        return row.id


async def _add_profile(provider: str, model_id: str, name: str = "Profile") -> str:
    async with AsyncSessionLocal() as db:
        row = await catalog.create_profile(db, provider_key=provider, name=name, model_id=model_id)
        return row.id


def _mock_provider(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[httpx.Request]:
    calls: list[httpx.Request] = []

    async def _wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        result = handler(request)
        if inspect.isawaitable(result):
            result = await result
        return result

    monkeypatch.setattr(
        "app.ai.adapters.httpx.AsyncClient",
        lambda **kwargs: _RealClient(transport=httpx.MockTransport(_wrapped), **kwargs),
    )
    return calls


def _as_stream(response: httpx.Response) -> httpx.Response:
    return httpx.Response(
        response.status_code,
        headers=response.headers,
        stream=httpx.ByteStream(response.content),
    )


def _mock_bridge(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[httpx.Request]:
    calls: list[httpx.Request] = []

    async def _wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        result = handler(request)
        if inspect.isawaitable(result):
            result = await result
        return _as_stream(result)

    monkeypatch.setattr(
        "app.ai.bridge.httpx.AsyncClient",
        lambda **kwargs: _RealClient(transport=httpx.MockTransport(_wrapped), **kwargs),
    )
    return calls


def test_profile_token_generated_once_listed_and_deleted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.config.settings.control_api_token", "static-token")
    _signin(client)
    client.portal.call(lambda: _add_key("openai", "sk-openai"))
    model_id = client.portal.call(lambda: _add_model("openai", "pt-gpt"))
    profile_id = client.portal.call(lambda: _add_profile("openai", model_id, "Support"))
    detail_path = f"/ai/profiles/detail/{profile_id}"

    created = client.post(
        f"/ai/profiles/{profile_id}/tokens",
        data={"csrf_token": _csrf(client, detail_path), "name": "support-agent"},
        follow_redirects=False,
    )
    assert created.status_code == 303
    assert created.headers["location"] == detail_path

    page = client.get(detail_path)
    assert page.status_code == 200
    assert "support-agent" in page.text
    raw_match = re.search(r"(am_pt_[A-Za-z0-9_\-]+)", page.text)
    assert raw_match, page.text
    raw = raw_match.group(1)

    # Only the hash and prefix are stored — never the plaintext token.
    rows = client.portal.call(lambda: _list_tokens(profile_id))
    assert len(rows) == 1
    token_id, key_hash, prefix = rows[0]
    assert key_hash == hash_api_key(raw)
    assert prefix == raw[:12]

    # The plaintext is shown exactly once.
    reload = client.get(detail_path)
    assert "support-agent" in reload.text
    assert prefix in reload.text
    assert raw not in reload.text

    # The bearer token authenticates against /v1 and sees only its profile's model.
    models_resp = client.get("/v1/models", headers={"Authorization": f"Bearer {raw}"})
    assert models_resp.status_code == 200
    assert [item["id"] for item in models_resp.json()["data"]] == ["pt-gpt"]

    deleted = client.post(
        f"/ai/profiles/{profile_id}/tokens/{token_id}/delete",
        data={"csrf_token": _csrf(client, detail_path)},
        follow_redirects=False,
    )
    assert deleted.status_code == 303
    assert client.get("/v1/models", headers={"Authorization": f"Bearer {raw}"}).status_code == 401
    assert "No bearer tokens yet" in client.get(detail_path).text


async def _list_tokens(profile_id: str) -> list[tuple[str, str, str]]:
    async with AsyncSessionLocal() as db:
        rows = (
            await db.scalars(
                select(AIProfileToken).where(AIProfileToken.profile_id == profile_id)
            )
        ).all()
        return [(row.id, row.key_hash, row.prefix) for row in rows]


def test_profile_token_scopes_gateway_chat_to_its_model(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.config.settings.control_api_token", "static-token")
    _signin(client)
    client.portal.call(lambda: _add_key("openai", "sk-openai"))
    allowed_id = client.portal.call(lambda: _add_model("openai", "pt-allowed"))
    other_id = client.portal.call(lambda: _add_model("openai", "pt-other"))
    profile_id = client.portal.call(lambda: _add_profile("openai", allowed_id, "Allowed"))
    detail_path = f"/ai/profiles/detail/{profile_id}"
    assert other_id

    client.post(
        f"/ai/profiles/{profile_id}/tokens",
        data={"csrf_token": _csrf(client, detail_path), "name": "app"},
        follow_redirects=False,
    )
    raw = re.search(r"am_pt_[A-Za-z0-9_\-]+", client.get(detail_path).text).group(0)
    calls = _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            json={
                "id": "cmpl-1",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
        ),
    )
    headers = {"Authorization": f"Bearer {raw}"}
    body = {"messages": [{"role": "user", "content": "hi"}], "temperature": 0.3}

    allowed = client.post("/v1/chat/completions", json={**body, "model": "pt-allowed"}, headers=headers)
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["model"] == "pt-allowed"
    assert json.loads(calls[-1].content)["model"] == "pt-allowed"

    # Requesting another model — even on the same provider — is rejected.
    denied = client.post("/v1/chat/completions", json={**body, "model": "pt-other"}, headers=headers)
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "model_not_allowed"
    assert len(calls) == 1

    # The model field may be omitted: the token identifies its profile's model.
    defaulted = client.post("/v1/chat/completions", json=body, headers=headers)
    assert defaulted.status_code == 200
    assert defaulted.json()["model"] == "pt-allowed"
    assert len(calls) == 2

    # Platform tokens keep full gateway access.
    static = client.post(
        "/v1/chat/completions",
        json={**body, "model": "pt-other"},
        headers={"Authorization": "Bearer static-token"},
    )
    assert static.status_code == 200
    assert json.loads(calls[-1].content)["model"] == "pt-other"


def test_profile_token_accepts_bare_gemini_model_id(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clients sending gemini-4-helium instead of models/gemini-4-helium still work."""

    monkeypatch.setattr("app.config.settings.control_api_token", "static-token")
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    allowed_id = client.portal.call(lambda: _add_model("gemini", "models/pt-helium"))
    other_id = client.portal.call(lambda: _add_model("gemini", "models/pt-other"))
    profile_id = client.portal.call(lambda: _add_profile("gemini", allowed_id, "Helium"))
    detail_path = f"/ai/profiles/detail/{profile_id}"
    assert other_id

    client.post(
        f"/ai/profiles/{profile_id}/tokens",
        data={"csrf_token": _csrf(client, detail_path), "name": "opencode"},
        follow_redirects=False,
    )
    raw = re.search(r"am_pt_[A-Za-z0-9_\-]+", client.get(detail_path).text).group(0)
    calls = _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "ok"}]}}], "usageMetadata": {}},
        ),
    )
    headers = {"Authorization": f"Bearer {raw}"}
    body = {"messages": [{"role": "user", "content": "hi"}]}

    for model_id in ("models/pt-helium", "pt-helium"):
        ok = client.post("/v1/chat/completions", json={**body, "model": model_id}, headers=headers)
        assert ok.status_code == 200, ok.text
    assert len(calls) == 2
    assert all(json.loads(call.content)["contents"] for call in calls)

    denied = client.post(
        "/v1/chat/completions",
        json={**body, "model": "pt-other"},
        headers=headers,
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "model_not_allowed"
    assert len(calls) == 2

    # A profile-qualified URL pins the model itself; clients may send their own
    # provider-qualified label there.
    profile_route = client.post(
        "/p/default/helium/v1/chat/completions",
        json={**body, "model": "agentmesh/gemini-4-helium#default"},
        headers=headers,
    )
    assert profile_route.status_code == 200, profile_route.text
    assert profile_route.json()["model"] == "models/pt-helium"
    assert len(calls) == 3


def test_profile_token_bridge_allows_only_its_provider(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.config.settings.control_api_token", "static-token")
    _signin(client)
    client.portal.call(lambda: _add_key("openai", "sk-openai"))
    client.portal.call(lambda: _add_key("gemini", "gemini-key"))
    model_id = client.portal.call(lambda: _add_model("openai", "pt-bridge-model"))
    profile_id = client.portal.call(lambda: _add_profile("openai", model_id, "Bridge"))
    detail_path = f"/ai/profiles/detail/{profile_id}"
    client.post(
        f"/ai/profiles/{profile_id}/tokens",
        data={"csrf_token": _csrf(client, detail_path), "name": "bridge-app"},
        follow_redirects=False,
    )
    raw = re.search(r"am_pt_[A-Za-z0-9_\-]+", client.get(detail_path).text).group(0)
    calls = _mock_bridge(monkeypatch, lambda req: httpx.Response(200, json={"ok": True}))
    headers = {"Authorization": f"Bearer {raw}"}

    allowed = client.get("/v1/bridge/openai/models?limit=2", headers=headers)
    assert allowed.status_code == 200
    assert allowed.json() == {"ok": True}
    assert "limit=2" in str(calls[-1].url)

    denied = client.get("/v1/bridge/gemini/models", headers=headers)
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "provider_not_allowed"
    assert len(calls) == 1


def test_profile_token_has_no_other_scopes_and_follows_profile_lifecycle(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.config.settings.control_api_token", "static-token")
    _signin(client)
    client.portal.call(lambda: _add_key("openai", "sk-openai"))
    model_id = client.portal.call(lambda: _add_model("openai", "pt-lifecycle"))
    profile_id = client.portal.call(lambda: _add_profile("openai", model_id, "Lifecycle"))
    detail_path = f"/ai/profiles/detail/{profile_id}"

    # CSRF is required on both generation and deletion.
    assert (
        client.post(
            f"/ai/profiles/{profile_id}/tokens", data={"csrf_token": "bad", "name": "x"}
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"/ai/profiles/{profile_id}/tokens",
            data={"csrf_token": _csrf(client, detail_path), "name": "client"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    raw = re.search(r"am_pt_[A-Za-z0-9_\-]+", client.get(detail_path).text).group(0)
    headers = {"Authorization": f"Bearer {raw}"}

    # Least privilege: only ai_gateway, no sandbox/files/admin access.
    assert client.get("/api/v1/sandboxes", headers=headers).status_code == 403

    # Disabling the profile disables its tokens.
    assert (
        client.post(
            f"/ai/profiles/{profile_id}/toggle",
            data={"csrf_token": _csrf(client, detail_path)},
            follow_redirects=False,
        ).status_code
        == 303
    )
    disabled = client.get("/v1/models", headers=headers)
    assert disabled.status_code == 403
    assert disabled.json()["error"]["code"] == "profile_unavailable"

    # Re-enable, then delete the profile: its tokens are removed with it.
    client.post(
        f"/ai/profiles/{profile_id}/toggle",
        data={"csrf_token": _csrf(client, detail_path), "enabled": "on"},
        follow_redirects=False,
    )
    assert client.get("/v1/models", headers=headers).status_code == 200
    assert (
        client.post(
            f"/ai/profiles/{profile_id}/delete",
            data={"csrf_token": _csrf(client, detail_path)},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert client.get("/v1/models", headers=headers).status_code == 401


def test_unconfigured_profile_rejects_token_generation(
    client: TestClient,
) -> None:
    _signin(client)
    async def _default_profile() -> str:
        async with AsyncSessionLocal() as db:
            row = await catalog.ensure_default_profile(db)
            assert row is not None
            return row.id

    profile_id = client.portal.call(_default_profile)
    detail_path = f"/ai/profiles/detail/{profile_id}"
    response = client.post(
        f"/ai/profiles/{profile_id}/tokens",
        data={"csrf_token": _csrf(client, detail_path), "name": "client"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "Configure and enable a model" in client.get(detail_path).text
    assert client.portal.call(lambda: _list_tokens(profile_id)) == []


def test_profile_coexists_with_general_gateway_api_keys(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.config.settings.control_api_token", "static-token")
    _signin(client)
    client.portal.call(lambda: _add_key("openai", "sk-openai"))
    model_id = client.portal.call(lambda: _add_model("openai", "pt-general-key"))
    profile_id = client.portal.call(lambda: _add_profile("openai", model_id, "General"))
    detail_path = f"/ai/profiles/detail/{profile_id}"
    client.post(
        f"/ai/profiles/{profile_id}/tokens",
        data={"csrf_token": _csrf(client, detail_path), "name": "scoped"},
        follow_redirects=False,
    )
    raw = re.search(r"am_pt_[A-Za-z0-9_\-]+", client.get(detail_path).text).group(0)

    async def _control_key() -> str:
        from app.services.api_keys import create_api_key

        async with AsyncSessionLocal() as db:
            _record, secret = await create_api_key(
                db, name="gateway-client", expires_in="7d", scopes="ai_gateway"
            )
            return secret

    control_key = client.portal.call(_control_key)
    assert control_key != raw
    # A general ai_gateway-scoped key still reaches every catalog model.
    assert client.get("/v1/models", headers={"Authorization": f"Bearer {control_key}"}).status_code == 200
    assert [m["id"] for m in client.get("/v1/models", headers={"Authorization": f"Bearer {raw}"}).json()["data"]] == ["pt-general-key"]
    assert client.get("/api/v1/sandboxes", headers={"Authorization": f"Bearer {control_key}"}).status_code == 403

    # Token usage is recorded without exposing the plaintext.
    async def _last_used() -> Any:
        async with AsyncSessionLocal() as db:
            row = await db.scalar(select(AIProfileToken).where(AIProfileToken.key_hash == hash_api_key(raw)))
            return row.last_used_at if row else None

    assert client.portal.call(_last_used) is not None


def test_auth_verify_endpoint_resolves_principals(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The edge auth-verification endpoint mirrors real gateway auth."""
    monkeypatch.setattr("app.config.settings.control_api_token", "static-token")
    _signin(client)
    client.portal.call(lambda: _add_key("openai", "sk-openai"))
    model_id = client.portal.call(lambda: _add_model("openai", "pt-verify"))
    profile_id = client.portal.call(lambda: _add_profile("openai", model_id, "Verify"))

    async def _make_token() -> str:
        from app.ai.profile_tokens import create_profile_token

        async with AsyncSessionLocal() as db:
            _record, raw = await create_profile_token(db, profile_id, name="verify-agent")
            return raw

    raw = client.portal.call(_make_token)

    for path in ("/auth/verify", "/api/v1/auth/verify"):
        resp = client.post(path, headers={"Authorization": f"Bearer {raw}"})
        assert resp.status_code == 200, (path, resp.text)
        body = resp.json()
        assert body["valid"] is True
        assert body["kind"] == "profile_token"
        assert body["profile_id"] == profile_id
        assert body["scopes"] == ["ai_gateway"]

    static = client.post("/auth/verify", headers={"Authorization": "Bearer static-token"})
    assert static.status_code == 200
    assert static.json()["kind"] == "static"
    assert static.json()["scopes"] == ["*"]

    invalid = client.post("/auth/verify", headers={"Authorization": "Bearer am_pt_nope"})
    assert invalid.status_code == 401
    assert invalid.json()["valid"] is False

    missing = client.post("/auth/verify")
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "missing_token"
