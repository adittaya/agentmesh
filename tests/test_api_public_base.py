"""Client-facing API base URL uses a BIC-free origin distinct from the UI."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from app.ai import catalog
from app.config import settings
from app.database import AsyncSessionLocal
from app.templating import get_api_base_url, get_base_url
from tests.test_ai_gateway_passthrough import _add_key, _add_model, _signin

RENDER_ORIGIN = "https://agentmesh-y4mf.onrender.com"
PAGES_ORIGIN = "https://agentmesh-aoq.pages.dev"


def _csrf(client: TestClient, path: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).text)
    assert match
    return match.group(1)


def test_api_base_url_uses_configured_origin_and_falls_back(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "public_base_url", PAGES_ORIGIN)
    monkeypatch.setattr(settings, "api_public_base_url", RENDER_ORIGIN + "/")
    request = client.get("/ai").request
    assert get_base_url(request) == PAGES_ORIGIN
    assert get_api_base_url(request) == RENDER_ORIGIN

    monkeypatch.setattr(settings, "api_public_base_url", "")
    monkeypatch.delenv("RENDER_EXTERNAL_HOSTNAME", raising=False)
    assert get_api_base_url(request) == PAGES_ORIGIN

    # Without API_PUBLIC_BASE_URL, Render's external hostname is preferred so
    # the pages.dev UI still prints the BIC-free direct origin.
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "agentmesh-y4mf.onrender.com")
    assert get_api_base_url(request) == RENDER_ORIGIN


def test_profile_and_gateway_ui_show_bic_free_api_urls(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "public_base_url", PAGES_ORIGIN)
    monkeypatch.setattr(settings, "api_public_base_url", RENDER_ORIGIN)
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    model_id = client.portal.call(lambda: _add_model("gemini", "models/gemini-4-helium"))

    async def _profile() -> tuple[str, str]:
        async with AsyncSessionLocal() as db:
            profile = await catalog.create_profile(
                db, provider_key="gemini", name="BIC Free", model_id=model_id
            )
            return profile.id, profile.slug

    profile_id, slug = client.portal.call(_profile)
    assert profile_id

    detail = client.get(f"/ai/profiles/detail/{profile_id}")
    assert detail.status_code == 200
    assert f"{RENDER_ORIGIN}/p/default/{slug}/v1" in detail.text
    assert f"{PAGES_ORIGIN}/p/default/{slug}/v1" not in detail.text
    assert "direct Render origin" in detail.text

    gateway = client.get("/ai/gateway")
    assert gateway.status_code == 200
    assert f"{RENDER_ORIGIN}/v1" in gateway.text
    assert f"{RENDER_ORIGIN}/v1/bridge/&lt;provider&gt;" in gateway.text

    # Profile list embeds the BIC-free URL too.
    assert f"{RENDER_ORIGIN}/p/default/{slug}/v1" in client.get("/ai/profiles").text
